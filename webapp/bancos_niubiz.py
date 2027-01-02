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
from webapp import bancos_bcp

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
    for col, campos, opciones in ((avisos_col, [("clave", 1)], {"unique": True}), (avisos_col, [("fecha", 1)], {}),
                                  (avisos_col, [("correo_id", 1)], {}), (db.bancos_niubiz_ops, [("clave", 1)], {"unique": True}),
                                  (db.bancos_niubiz_ops, [("codigo_comercio", 1), ("fecha_deposito", 1)], {})):
        try:
            col.create_index(campos, **opciones)
        except Exception as e:
            logger.warning("%s índice %s: %s", col.name, campos, e)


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

def _avisos_cerca(monto: float, d: date, lote=None) -> list[dict]:
    """Avisos vigentes con ese monto abonado, de 3 días antes a 3 después (del lote de la pantalla, si lo hay)."""
    monto, desde, hasta = round(monto, 2), (d - timedelta(days=3)).isoformat(), (d + timedelta(days=3)).isoformat()
    if lote:
        return [a for a in lote.todos("bancos_avisos") if a.get("abonado") == monto and "reemplazado_por" not in a
                and desde <= (a.get("fecha") or "") <= hasta]
    return list(avisos_col.find({"abonado": monto, "reemplazado_por": {"$exists": False}, "fecha": {"$gte": desde, "$lte": hasta}}))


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
    for a in _avisos_cerca(mov["monto"], d, (cache or {}).get("lote")):
        if a.get("movimiento_id") and a["movimiento_id"] != mid:
            continue
        # El reporte del portal (con cada venta) gana al correo; luego, el más cercano en fecha
        orden = (0 if a.get("fuente") == FUENTE_PORTAL else 1, abs((date.fromisoformat(a["fecha"]) - d).days))
        if not hallado or orden < hallado[0]:
            hallado = (orden, a)
    res = hallado[1] if hallado else None
    if res:
        res = {**res, "_id": str(res["_id"]), "descuentos": descuentos(res), "texto": texto(res),
               "desglose": res.get("desglose") or [{"concepto": n, "monto": res[k]} for k, n in CONCEPTOS if res.get(k)]}
    if cache is not None:
        cache[clave] = res
    return res


def reservar(aviso_id: str, mov_id: str) -> None:
    from bson import ObjectId
    if ObjectId.is_valid(aviso_id):
        avisos_col.update_one({"_id": ObjectId(aviso_id)}, {"$set": {"movimiento_id": mov_id}})


def liberar(mov_id: str) -> None:
    avisos_col.update_many({"movimiento_id": mov_id}, {"$unset": {"movimiento_id": ""}})


def ultimo_anio() -> str:
    d = avisos_col.find_one({"fuente": {"$in": [FUENTE, FUENTE_PORTAL]}, "fecha": {"$gt": ""}}, {"fecha": 1}, sort=[("fecha", -1)])
    return d["fecha"][:4] if d else ""


def lista(anio: str = "") -> dict:
    """Avisos para la pantalla de Bancos: filas (con su movimiento del banco si ya se concilió) y totales."""
    q = {"fuente": {"$in": [FUENTE, FUENTE_PORTAL]}, "reemplazado_por": {"$exists": False}, "abonado": {"$gt": 0}}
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
    anios = sorted({f["fecha"][:4] for f in avisos_col.find({"fuente": {"$in": [FUENTE, FUENTE_PORTAL]}}, {"fecha": 1})}, reverse=True)
    ult = avisos_col.find_one({"fuente": FUENTE_PORTAL}, {"fecha": 1}, sort=[("fecha", -1)])
    return {"filas": filas, "totales": tot, "anios": anios, "ultimo_reporte": (ult or {}).get("fecha", ""),
            "n_ventas": sum(len(f.get("detalle") or []) for f in filas)}


# ── Reporte «Mis depósitos — detalle» de Niubiz en Línea ─────────────────────
# Decisión del usuario (2026-12-07): el correo no avisa todos los depósitos; la fuente completa es el reporte que
# se descarga del portal (Reportes → Mis depósitos → fechas de hasta ~2 meses → Descargar reportes → Descargar
# detalle → EXCEL). Una fila por operación: ventas (con hora, tarjeta, comisión e IGV) y cargos (costo por
# transacción, mantenimiento mensual, «Saldo deudor al …»). Se puede subir cualquier tramo, también repetido.

FUENTE_PORTAL = "niubiz_portal"
ops_col = db.bancos_niubiz_ops
_COLUMNAS = {
    "codigo_comercio": "cod comercio", "fecha_hora": "fecha y hora de operacion", "fecha_deposito": "fecha de deposito",
    "producto": "producto", "tipo": "tipo de operacion", "tarjeta": "tarjeta", "tipo_tarjeta": "tipo de tarjeta",
    "marca": "marca de tarjeta", "moneda": "moneda", "importe": "importe de operacion", "comision": "comision total",
    "comision_niubiz": "comision niubiz", "igv": "igv", "depositado": "suma depositada", "estado": "estado",
    "id_operacion": "id operacion", "autorizacion": "codigo autorizacion", "tipo_abono": "tipo de abono",
}
MARCAS = {"VI": "Visa", "MC": "Mastercard", "AX": "American Express", "DC": "Diners"}


def _normal(t) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", t).split())


def _filas_archivo(raw: bytes, nombre: str) -> list[list]:
    if raw[:2] == b"PK":   # Excel (xlsx)
        import io
        import openpyxl
        try:
            ws = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
        except Exception:
            raise ValueError("No se pudo abrir el Excel.")
        return [list(r) for r in ws.iter_rows(values_only=True)]
    import csv
    import io
    texto = raw.decode("utf-8-sig", errors="replace")
    delim = ";" if texto[:2000].count(";") > texto[:2000].count(",") else ("\t" if "\t" in texto[:2000] else ",")
    return [r for r in csv.reader(io.StringIO(texto), delimiter=delim)]


def _num_reporte(v) -> float:
    if v in (None, ""):
        return 0.0
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    t = str(v).replace("S/", "").replace(" ", "")
    if "," in t and "." in t:
        t = t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".")
    try:
        return round(float(t), 2)
    except ValueError:
        return 0.0


def _fecha_reporte(v) -> tuple[str, str]:
    """«30-12-2025 20:47:34» → ('2025-12-30', '2025-12-30T20:47:34')."""
    if isinstance(v, datetime):
        return v.date().isoformat(), v.isoformat(timespec="seconds")
    m = re.match(r"(\d{2})[-/](\d{2})[-/](\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?", str(v or "").strip())
    if not m:
        return "", ""
    dia = bancos_bcp.fecha_real(f"{m.group(3)}-{m.group(2)}-{m.group(1)}")   # Niubiz trae bien el año; por si acaso
    hora = m.group(4) or ""
    return dia, (f"{dia}T{hora}" + (":00" if len(hora) == 5 else "")) if hora else dia


def leer_reporte(raw: bytes, nombre: str = "") -> list[dict]:
    """Operaciones del reporte de depósitos (detalle). Lanza ValueError si no tiene ese formato."""
    filas = _filas_archivo(raw, nombre)
    cab = None
    for i, f in enumerate(filas[:40]):
        norm = [_normal(c) for c in f]
        if "tipo de operacion" in norm and "fecha de deposito" in norm and "suma depositada" in norm:
            cab = (i, {k: norm.index(v) for k, v in _COLUMNAS.items() if v in norm})
            break
    if not cab:
        raise ValueError("No es el reporte «Mis depósitos — detalle» de Niubiz en Línea (faltan las columnas "
                         "Tipo de Operación, Fecha de depósito y Suma Depositada).")
    inicio, col = cab
    ops, vistos = [], {}
    for f in filas[inicio + 1:]:
        val = lambda k: f[col[k]] if k in col and col[k] < len(f) else ""  # noqa: E731
        tipo = str(val("tipo") or "").strip()
        dep, _ = _fecha_reporte(val("fecha_deposito"))
        if not tipo or not dep:
            continue
        dia, fecha_hora = _fecha_reporte(val("fecha_hora"))
        tarjeta = re.sub(r"\D", "", str(val("tarjeta") or ""))
        op = {"codigo_comercio": str(val("codigo_comercio") or "").strip(), "fecha_deposito": dep,
              "fecha_operacion": dia, "fecha_hora": fecha_hora, "producto": str(val("producto") or "").strip(),
              "tipo": tipo, "es_venta": _normal(tipo) == "ventas", "importe": _num_reporte(val("importe")),
              "comision": _num_reporte(val("comision")), "comision_niubiz": _num_reporte(val("comision_niubiz")),
              "igv": _num_reporte(val("igv")), "depositado": _num_reporte(val("depositado")),
              "estado": str(val("estado") or "").strip(), "id_operacion": str(val("id_operacion") or "").strip(),
              "tarjeta_ult4": tarjeta[-4:] if tarjeta else "", "tipo_tarjeta": str(val("tipo_tarjeta") or "").strip(),
              "marca": str(val("marca") or "").strip(), "autorizacion": str(val("autorizacion") or "").strip(),
              "tipo_abono": str(val("tipo_abono") or "").strip()}
        op["es_saldo"] = _normal(tipo).startswith("saldo deudor")
        if op["es_venta"] and op["id_operacion"]:
            clave = f"venta|{op['id_operacion']}"
        elif op["es_saldo"]:
            clave = f"saldo|{op['codigo_comercio']}|{dep}"
        else:   # cargos: no tienen id; se distinguen por su contenido y, si se repiten igual, por su orden
            base = f"{_normal(tipo)}|{op['codigo_comercio']}|{fecha_hora}|{dep}|{op['importe']:.2f}|{op['depositado']:.2f}"
            vistos[base] = vistos.get(base, 0) + 1
            clave = f"{base}|{vistos[base]}"
        op["clave"] = clave
        ops.append(op)
    if not ops:
        raise ValueError("El reporte no tiene operaciones.")
    return ops


def _depositos(codigo: str) -> list[dict]:
    """Rehace los depósitos de un código de comercio con todas sus operaciones, en orden. Niubiz deposita la suma
    del día menos la deuda que arrastra (p. ej. el mantenimiento mensual, que si no hay ventas queda como deuda)."""
    ops = list(ops_col.find({"codigo_comercio": codigo}).sort([("fecha_deposito", 1), ("fecha_hora", 1)]))
    saldos = {o["fecha_deposito"]: o["depositado"] for o in ops if o.get("es_saldo")}
    grupos: dict = {}
    for o in ops:
        if not o.get("es_saldo"):
            grupos.setdefault(o["fecha_deposito"], []).append(o)
    res, deuda, deuda_det, previa = [], 0.0, [], ""
    for fecha in sorted(grupos):
        # Un «Saldo deudor al …» de un reporte manda sobre lo calculado (es lo que Niubiz arrastraba ese día)
        for f_saldo in sorted(x for x in saldos if previa < x < fecha):
            if round(saldos[f_saldo], 2) != round(deuda, 2):
                deuda, deuda_det = round(saldos[f_saldo], 2), [{"concepto": f"Saldo deudor al {f_saldo[8:]}/{f_saldo[5:7]}", "monto": -saldos[f_saldo]}]
        g = grupos[fecha]
        ventas = [o for o in g if o["es_venta"]]
        cargos = [o for o in g if not o["es_venta"]]
        neto = round(sum(o["depositado"] for o in g) + deuda, 2)
        if neto < 0 or not ventas and neto <= 0:
            deuda_det = deuda_det + [{"concepto": o["tipo"], "monto": round(-o["depositado"], 2)} for o in cargos if o["depositado"]]
            deuda, previa = neto, fecha
            continue
        por_tipo: dict = {}
        for o in cargos:
            por_tipo[o["tipo"]] = round(por_tipo.get(o["tipo"], 0) - o["importe"], 2)
        comision = round(-sum(o["comision"] for o in ventas), 2)
        igv = round(-sum(o["igv"] for o in g), 2)
        costos = round(sum(por_tipo.values()), 2)
        deuda_desc = round(-deuda, 2)
        desglose = [{"concepto": "Comisión", "monto": comision}, {"concepto": "IGV", "monto": igv}]
        desglose += [{"concepto": t, "monto": m} for t, m in por_tipo.items() if m]
        if deuda_desc:
            detalle_deuda = ", ".join(f"{d['concepto']} {d['monto']:,.2f}" for d in deuda_det) or "deuda anterior"
            desglose.append({"concepto": f"Deuda anterior descontada ({detalle_deuda})", "monto": deuda_desc})
        res.append({
            "fuente": FUENTE_PORTAL, "clave": f"{FUENTE_PORTAL}|{codigo}|{fecha}", "codigo_comercio": codigo,
            "fecha": fecha, "ventas_de": "ventas de " + ", ".join(sorted({f"{o['fecha_operacion'][8:]}/{o['fecha_operacion'][5:7]}" for o in ventas})),
            "ventas": round(sum(o["importe"] for o in ventas), 2), "comision": comision, "igv": igv,
            "cargo_anterior": round(costos + deuda_desc, 2), "abonado": neto, "costos": costos, "deuda_descontada": deuda_desc,
            "desglose": [d for d in desglose if d["monto"]],
            "detalle": [{"fecha_hora": o["fecha_hora"], "fecha": o["fecha_operacion"], "importe": o["importe"],
                         "comision": round(-o["comision"], 2), "igv": round(-o["igv"], 2), "depositado": o["depositado"],
                         "marca": MARCAS.get(o["marca"], o["marca"]), "tipo_tarjeta": o["tipo_tarjeta"], "ult4": o["tarjeta_ult4"],
                         "id_operacion": o["id_operacion"], "autorizacion": o["autorizacion"],
                         **({"wc_pedido": o["wc"]["pedido"], "wc_nombre": o["wc"].get("nombre", ""), "wc_email": o["wc"].get("email", ""),
                             "wc_productos": o["wc"].get("productos", []), "member_id": o["wc"].get("member_id", "")} if o.get("wc") else {})}
                        for o in ventas],
        })
        deuda, deuda_det, previa = 0.0, [], fecha
    return res


_TRANSACTION_ID = re.compile(r"Transaction ID:\s*(\d+)", re.I)


def transaction_id_de_pedido(pedido_id) -> str:
    """El «Transaction ID» que el complemento de Niubiz escribe en la nota del pedido de WordPress: es el «ID Operación»
    del reporte de Niubiz. Solo lectura de WooCommerce."""
    from webapp import wc_client
    for n in wc_client._get(f"/orders/{pedido_id}/notes") or []:
        m = _TRANSACTION_ID.search(n.get("note") or "")
        if m:
            return m.group(1)
    return ""


def enlazar_pedidos_wc(desde: str, hasta: str) -> int:
    """Une cada venta a su pedido de WordPress por una llave exacta: el Transaction ID de la nota del pedido es el ID
    Operación de la venta (decisión del usuario, 2026-12-13: nada por hora ni monto). Un vínculo anterior que no tenga
    esa llave se quita. Del pedido sale quién pagó (correo → socio), solo para mostrarlo.
    WordPress se dejará de usar: las ventas de la página web propia se unen por `pasarela.transaccion` (bancos.py)."""
    pendientes = list(ops_col.find({"es_venta": True, "wc.por": {"$ne": "transaction_id"},
                                    "fecha_operacion": {"$gte": desde, "$lte": hasta}}))
    if not pendientes:
        return 0
    try:
        from webapp import wc_client
        d0 = (date.fromisoformat(desde) - timedelta(days=2)).isoformat()
        d1 = (date.fromisoformat(hasta) + timedelta(days=2)).isoformat()
        pedidos, pag = [], 1
        while True:
            lote, total = wc_client.get_orders(page=pag, per_page=100, after=f"{d0}T00:00:00", before=f"{d1}T23:59:59")
            pedidos += [o for o in lote if o.get("date_paid")]
            if pag >= total or pag >= 20:
                break
            pag += 1
    except Exception as e:   # sin credenciales o WordPress no responde: se intenta en la próxima carga
        logger.warning("Niubiz: no se pudieron leer los pedidos de WordPress: %s", e)
        return 0
    from webapp import db as pdb
    por_id: dict = {}
    for o in pedidos:
        if (o.get("payment_method") or "").lower() != "niubiz":
            continue
        try:
            tid = transaction_id_de_pedido(o["id"])
        except Exception as e:  # noqa: BLE001 — sin nota legible: ese pedido queda sin llave
            logger.warning("Niubiz: no se pudo leer la nota del pedido %s: %s", o.get("id"), e)
            continue
        if tid:
            por_id[tid] = o
    correos = pdb.socios_por_email([(o.get("billing") or {}).get("email") or "" for o in por_id.values()])
    unidos = 0
    for op in pendientes:
        o = por_id.get(op.get("id_operacion") or "")
        if not o:
            if op.get("wc"):   # unido antes por hora y monto: sin llave no se sostiene
                ops_col.update_one({"_id": op["_id"]}, {"$unset": {"wc": ""}})
            continue
        b = o.get("billing") or {}
        email = (b.get("email") or "").strip().lower()
        ops_col.update_one({"_id": op["_id"]}, {"$set": {"wc": {
            "pedido": o["id"], "por": "transaction_id", "email": email,
            "nombre": f"{b.get('first_name') or ''} {b.get('last_name') or ''}".strip(),
            "productos": [li.get("name") for li in o.get("line_items") or []][:5], "member_id": correos.get(email, "")}}})
        unidos += 1
    return unidos


def depositos_posibles(mov: dict, lote=None) -> int:
    """Cuántos depósitos de Niubiz (del reporte o del correo, sin repetir) tienen exactamente el monto de este abono
    cerca de su fecha. Niubiz no comparte con el banco ningún número: el depósito se reconoce por su propio registro
    (monto al céntimo y fecha), y solo si hay uno."""
    return len(_avisos_cerca(abs(mov["monto"]), date.fromisoformat(mov["fecha"]), lote))


def guardar_depositos(codigos) -> list[dict]:
    """Rehace los depósitos de esos códigos de comercio y los guarda; el mismo depósito avisado por correo queda
    reemplazado (y le pasa su correo y su movimiento del banco)."""
    depositos = []
    for codigo in codigos:
        for dep in _depositos(codigo):
            avisos_col.update_one({"clave": dep["clave"]}, {"$set": dep, "$setOnInsert": {"created_at": datetime.now(timezone.utc)}}, upsert=True)
            depositos.append(dep)
            d = date.fromisoformat(dep["fecha"])
            correo = avisos_col.find_one({"fuente": FUENTE, "abonado": dep["abonado"],
                                          "fecha": {"$gte": (d - timedelta(days=3)).isoformat(), "$lte": (d + timedelta(days=3)).isoformat()}})
            if correo:
                avisos_col.update_one({"_id": correo["_id"]}, {"$set": {"reemplazado_por": dep["clave"]}})
                pasar = {k: correo[k] for k in ("correo_id", "movimiento_id") if correo.get(k)}
                if pasar:
                    avisos_col.update_one({"clave": dep["clave"]}, {"$set": pasar})
    return depositos


def reenlazar(desde: str = "", hasta: str = "") -> dict:
    """Vuelve a unir las ventas a sus pedidos por su ID de operación y rehace los depósitos (p. ej. tras cambiar la
    regla de unión). Idempotente."""
    q = {"es_venta": True}
    fechas = sorted(o["fecha_operacion"] for o in ops_col.find(q, {"fecha_operacion": 1}) if o.get("fecha_operacion"))
    if not fechas:
        return {"unidos": 0, "depositos": 0}
    unidos = enlazar_pedidos_wc(desde or fechas[0], hasta or fechas[-1])
    deps = guardar_depositos(ops_col.distinct("codigo_comercio"))
    return {"unidos": unidos, "depositos": len(deps)}


def cargar_reporte(raw: bytes, nombre: str, usuario: str) -> dict:
    """Guarda las operaciones (lo repetido no se duplica), rehace los depósitos y los une a los avisos por correo."""
    ops = leer_reporte(raw, nombre)
    asegurar_indices()
    nuevas = 0
    for o in ops:
        r = ops_col.update_one({"clave": o["clave"]}, {"$setOnInsert": {**o, "cargado_por": usuario, "archivo": (nombre or "")[:120],
                                                                        "created_at": datetime.now(timezone.utc)}}, upsert=True)
        nuevas += int(bool(r.upserted_id))
    fechas_op = sorted(o["fecha_operacion"] for o in ops if o["es_venta"] and o["fecha_operacion"])
    pedidos = enlazar_pedidos_wc(fechas_op[0], fechas_op[-1]) if fechas_op else 0
    depositos = guardar_depositos({o["codigo_comercio"] for o in ops})
    fechas = sorted(o["fecha_deposito"] for o in ops)
    return {"operaciones": len(ops), "nuevas": nuevas, "ventas": sum(1 for o in ops if o["es_venta"]), "pedidos_wc": pedidos,
            "depositos": len([x for x in depositos if fechas[0] <= x["fecha"] <= fechas[-1]]),
            "desde": fechas[0], "hasta": fechas[-1]}


