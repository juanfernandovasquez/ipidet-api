"""Avisos de abono de Niubiz: el correo «Tus ventas ya fueron abonadas» que llega a administración.

Decisión del usuario (2026-12-07): Niubiz deposita las ventas con tarjeta menos su comisión, el IGV de la comisión y
«cargos anteriores» (mensualidad, anulaciones, contracargos…). Cada depósito trae un correo con ese desglose. La
plataforma lo lee —sin la API de Claude: el formato es fijo— y lo usa para conciliar el banco al céntimo: el depósito
del banco es `abonado`, y las compras con tarjeta que hay que encontrar suman exactamente `ventas`.

Un solo camino, sin duplicar esfuerzos con la cola de correos:
- **El agente de correos** (`agente_correo.procesar_mensaje`) reconoce el aviso al llegar, lo registra aquí y lo deja
  en la cola como atendido («Abono de Niubiz registrado en Bancos»), sin borrador ni Telegram.
- **Lo que no pasó por la cola** (avisos anteriores, el agente apagado) lo trae `revisar_correo`: una búsqueda en los
  buzones, una vez al día desde el ciclo del agente, al cargar un estado de cuenta y con «Revisar el correo» en Bancos.
  Si el correo está en la cola, se une a su ficha.
- Un aviso es único por fecha y monto abonado (`clave`): llegue por donde llegue, se registra una vez.

Colección `bancos_avisos`: fuente, clave, fecha (día del abono, hora de Lima), ventas_de («día anterior» | «fin de
semana»), ventas, comision, igv, cargo_anterior, abonado, codigo_comercio, correo_id, message_id, cuenta,
movimiento_id (el movimiento del banco que lo usó al conciliar), created_at.
"""
import logging
import re
from datetime import date, datetime, timedelta, timezone

from config.mongo_client import db

logger = logging.getLogger("bancos_niubiz")
avisos_col = db.bancos_avisos

FUENTE = "niubiz"
_LIMA = timezone(timedelta(hours=-5))
REMITENTE = re.compile(r"@(?:[\w.-]+\.)?(?:contactoniubiz\.pe|niubiz\.com\.pe)$", re.I)
CONSULTA_GMAIL = "from:(contactoniubiz.pe OR niubiz.com.pe) abonadas"
_IMPORTE = r"[\s|*:]*-?\s*(?:S/\.?\s*)?(\d[\d,]*\.\d{2}|\.\d{2})"
_CAMPOS = {
    "ventas": r"Importe\s+(?:de\s+)?ventas",
    "comision": r"Comisi[oó]n\s+total",
    "igv": r"IGV\s+aplicado",
    "cargo_anterior": r"Cargos?\s+anterior(?:es)?\**",
    "abonado": r"Total\s+abonado\**",
}
CONCEPTOS = (("comision", "Comisión"), ("igv", "IGV de la comisión"),
             ("cargo_anterior", "Cargo anterior (mensualidad, anulaciones u otros)"))


def asegurar_indices() -> None:
    for campos, opciones in (([("clave", 1)], {"unique": True}), ([("fecha", 1)], {}), ([("correo_id", 1)], {})):
        try:
            avisos_col.create_index(campos, **opciones)
        except Exception as e:
            logger.warning("bancos_avisos índice %s: %s", campos, e)


def _num(txt: str) -> float:
    t = txt.replace(",", "")
    return round(float("0" + t if t.startswith(".") else t), 2)


def _dia_lima(fecha) -> str:
    if isinstance(fecha, datetime):
        if fecha.tzinfo is None:   # MongoDB devuelve las fechas sin zona: son UTC
            fecha = fecha.replace(tzinfo=timezone.utc)
        return fecha.astimezone(_LIMA).date().isoformat()
    return str(fecha or "")[:10]


def leer_aviso(msg: dict) -> dict | None:
    """{fecha, ventas_de, ventas, comision, igv, cargo_anterior, abonado, codigo_comercio} si el correo es un aviso
    de abono de Niubiz que cuadra (ventas − comisión − IGV − cargo anterior = abonado); si no, None."""
    if not REMITENTE.search((msg.get("de_email") or "").strip()):
        return None
    cuerpo = msg.get("cuerpo") or ""
    if "abonad" not in ((msg.get("asunto") or "") + " " + cuerpo[:3000]).lower():
        return None
    vals = {}
    for k, patron in _CAMPOS.items():
        m = re.search(patron + _IMPORTE, cuerpo, re.I)
        if not m:
            return None
        vals[k] = _num(m.group(1))
    if round(vals["ventas"] - vals["comision"] - vals["igv"] - vals["cargo_anterior"], 2) != vals["abonado"]:
        return None   # mejor no registrar que registrar mal
    codigo = re.search(r"c[oó]digo\s*\**\s*(\d{6,12})", cuerpo, re.I)
    return {**vals, "fecha": _dia_lima(msg.get("fecha")),
            "ventas_de": "fin de semana" if re.search(r"fin\s+de\s+semana", cuerpo, re.I) else "día anterior",
            "codigo_comercio": codigo.group(1) if codigo else ""}


def clave_aviso(aviso: dict) -> str:
    return f"{FUENTE}|{aviso['fecha']}|{aviso['abonado']:.2f}"


def descuentos(aviso: dict) -> float:
    return round(aviso["comision"] + aviso["igv"] + aviso["cargo_anterior"], 2)


def texto(aviso: dict) -> str:
    """«Ventas S/ 500,00 − comisión 20,00 − IGV 2,00 − cargo anterior 1,00 = abonado S/ 477,00» (ejemplo inventado)."""
    def s(x):
        return f"{x:,.2f}".replace(",", "§").replace(".", ",").replace("§", " ")
    partes = [f"Ventas S/ {s(aviso['ventas'])}", f"comisión {s(aviso['comision'])}", f"IGV {s(aviso['igv'])}"]
    if aviso.get("cargo_anterior"):
        partes.append(f"cargo anterior {s(aviso['cargo_anterior'])}")
    return " − ".join(partes) + f" = abonado S/ {s(aviso['abonado'])}"


def registrar(aviso: dict, msg: dict | None = None, correo_id: str = "") -> tuple[dict, bool]:
    """Guarda el aviso (una vez por fecha y monto) y lo une a su correo de la cola. Devuelve (aviso, era_nuevo)."""
    asegurar_indices()
    msg = msg or {}
    clave = clave_aviso(aviso)
    nuevo = avisos_col.find_one({"clave": clave}) is None
    avisos_col.update_one({"clave": clave}, {
        "$setOnInsert": {**aviso, "fuente": FUENTE, "clave": clave, "created_at": datetime.now(timezone.utc)},
        "$set": {k: v for k, v in (("message_id", msg.get("message_id")), ("cuenta", msg.get("cuenta"))) if v},
    }, upsert=True)
    doc = avisos_col.find_one({"clave": clave})
    if correo_id or not doc.get("correo_id"):
        _unir_a_la_cola(doc, correo_id)
        doc = avisos_col.find_one({"clave": clave})
    return doc, nuevo


def _unir_a_la_cola(doc: dict, correo_id: str = "") -> None:
    """Deja el correo de la cola como atendido y apuntando al aviso (por id, Message-ID o remitente y día)."""
    from webapp import agente_db
    correo = agente_db.get_correo(correo_id) if correo_id else None
    if not correo and doc.get("message_id"):
        correo = agente_db.correos_col.find_one({"message_id": doc["message_id"]})
    if not correo:
        dia = date.fromisoformat(doc["fecha"])
        desde = datetime(dia.year, dia.month, dia.day, 5, tzinfo=timezone.utc)   # 00:00 de Lima
        correo = agente_db.correos_col.find_one({
            "de_email": {"$regex": r"(contactoniubiz\.pe|niubiz\.com\.pe)$", "$options": "i"},
            "asunto": {"$regex": "abonad", "$options": "i"},
            "fecha": {"$gte": desde.replace(tzinfo=None), "$lt": (desde + timedelta(days=1)).replace(tzinfo=None)}})
    if not correo:
        return
    cid = str(correo["_id"])
    avisos_col.update_one({"_id": doc["_id"]}, {"$set": {"correo_id": cid}})
    resumen = f"Abono de Niubiz registrado en Bancos. {texto(doc)}."
    campos = {"niubiz_aviso": {"id": str(doc["_id"]), "abonado": doc["abonado"], "ventas": doc["ventas"]}}
    if correo.get("estado") in ("procesando", "ignorado", "error", "pendiente") and not correo.get("respuesta_enviada"):
        agente_db.guardar_analisis(cid, {
            "categoria": "automatico", "prioridad": "baja", "prioridad_orden": 2, "requiere_respuesta": False,
            "accion": "ignorar", "resumen": resumen, "motivo": resumen, "filtrado_sin_ia": True, **campos,
        }, "ignorado", detalle=resumen)
    else:
        agente_db.actualizar(cid, campos)


def desde_la_cola(msg: dict, correo_id: str) -> dict | None:
    """Lo llama el agente de correos con cada correo nuevo. Si es un aviso de abono, lo registra y lo deja atendido."""
    aviso = leer_aviso(msg)
    if not aviso:
        return None
    doc, _ = registrar(aviso, msg, correo_id)
    return doc


def revisar_correo(dias: int | None = 15, clientes: dict | None = None) -> dict:
    """Busca los avisos en los buzones (los de `dias` atrás; None = todos) y registra los que falten."""
    from webapp import agente_correo
    hechos = {"leidos": 0, "nuevos": 0, "errores": []}
    consulta = CONSULTA_GMAIL + (f" newer_than:{int(dias)}d" if dias else "")
    for cuenta, clave in agente_correo.cuentas().items():
        try:
            gmail = (clientes or {}).get(cuenta) or agente_correo.GmailClient(cuenta, clave)
            mensajes = gmail.buscar(consulta, limite=400)
        except Exception as e:
            logger.exception("Avisos de Niubiz: no se pudo buscar en %s", cuenta)
            hechos["errores"].append(f"{cuenta}: {e}")
            continue
        for msg in mensajes:
            aviso = leer_aviso(msg)
            if not aviso:
                continue
            hechos["leidos"] += 1
            _, nuevo = registrar(aviso, msg)
            hechos["nuevos"] += int(nuevo)
    db.config.update_one({"_id": "bancos_avisos_revision"},
                         {"$set": {"fecha": datetime.now(timezone.utc), "resultado": {**hechos, "errores": hechos["errores"][:3]}}},
                         upsert=True)
    return hechos


def revisar_si_toca(horas: int = 24, clientes: dict | None = None) -> dict | None:
    """Desde el ciclo del agente: una revisión del correo al día (la primera trae todo el historial)."""
    marca = db.config.find_one({"_id": "bancos_avisos_revision"}) or {}
    ultima = marca.get("fecha")
    if ultima and ultima.replace(tzinfo=ultima.tzinfo or timezone.utc) > datetime.now(timezone.utc) - timedelta(hours=horas):
        return None
    return revisar_correo(None if not ultima else 15, clientes)


def ultima_revision() -> dict:
    return db.config.find_one({"_id": "bancos_avisos_revision"}) or {}


# ── Para conciliar ───────────────────────────────────────────────────────────

def aviso_de(mov: dict, cache: dict | None = None) -> dict | None:
    """El aviso que corresponde a un abono del banco: mismo monto abonado, de 3 días antes a 2 después, sin usar
    por otro movimiento; el más cercano en fecha."""
    if not mov or mov.get("monto", 0) <= 0:
        return None
    clave = ("aviso", str(mov.get("_id")))
    if cache is not None and clave in cache:
        return cache[clave]
    d = date.fromisoformat(mov["fecha"])
    mid = str(mov.get("_id") or "")
    hallado = None
    for a in avisos_col.find({"abonado": round(mov["monto"], 2),
                              "fecha": {"$gte": (d - timedelta(days=3)).isoformat(), "$lte": (d + timedelta(days=2)).isoformat()}}):
        if a.get("movimiento_id") and a["movimiento_id"] != mid:
            continue
        dist = abs((date.fromisoformat(a["fecha"]) - d).days)
        if not hallado or dist < hallado[0]:
            hallado = (dist, a)
    res = hallado[1] if hallado else None
    if res:
        res = {**res, "_id": str(res["_id"]), "descuentos": descuentos(res), "texto": texto(res)}
    if cache is not None:
        cache[clave] = res
    return res


def reservar(aviso_id: str, mov_id: str) -> None:
    from bson import ObjectId
    if ObjectId.is_valid(aviso_id):
        avisos_col.update_one({"_id": ObjectId(aviso_id)}, {"$set": {"movimiento_id": mov_id}})


def liberar(mov_id: str) -> None:
    avisos_col.update_many({"movimiento_id": mov_id}, {"$unset": {"movimiento_id": ""}})


def lista(anio: str = "") -> dict:
    """Avisos para la pantalla de Bancos: filas (con su movimiento del banco si ya se concilió) y totales."""
    q = {"fuente": FUENTE}
    if anio:
        q["fecha"] = {"$gte": f"{anio}-01-01", "$lte": f"{anio}-12-31"}
    filas = list(avisos_col.find(q).sort("fecha", -1))
    from bson import ObjectId
    movs = {str(m["_id"]): m for m in db.bancos_movimientos.find(
        {"_id": {"$in": [ObjectId(f["movimiento_id"]) for f in filas if ObjectId.is_valid(f.get("movimiento_id") or "")]}},
        {"estado_id": 1, "fecha": 1, "conciliacion.estado": 1})}
    tot = {k: 0.0 for k in ("ventas", "comision", "igv", "cargo_anterior", "abonado")}
    for f in filas:
        f["_id"] = str(f["_id"])
        f["costo"] = descuentos(f)
        f["pct"] = round(100 * f["costo"] / f["ventas"], 1) if f["ventas"] else 0
        f["pct_comision"] = round(100 * (f["comision"] + f["igv"]) / f["ventas"], 1) if f["ventas"] else 0
        f["movimiento"] = movs.get(f.get("movimiento_id") or "")
        for k in tot:
            tot[k] += f[k]
    tot = {k: round(v, 2) for k, v in tot.items()}
    tot["costo"] = round(tot["comision"] + tot["igv"] + tot["cargo_anterior"], 2)
    tot["pct"] = round(100 * tot["costo"] / tot["ventas"], 1) if tot["ventas"] else 0
    anios = sorted({f["fecha"][:4] for f in avisos_col.find({"fuente": FUENTE}, {"fecha": 1})}, reverse=True)
    return {"filas": filas, "totales": tot, "anios": anios}
