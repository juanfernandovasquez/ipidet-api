"""Egresos de IPIDET (Finanzas → Egresos). Decisiones del usuario, 2026-11-28:

- Flujo: el ADMINISTRADOR registra → el TESORERO aprueba → el administrador paga (en BCP Telecrédito, fuera de la
  plataforma) y lo marca pagado con fecha, operación y cuenta de origen. El tesorero puede observar (vuelve a
  «registrado» con el motivo). Quien registra no aprueba su propio egreso.
- Quién aprueba: quien ocupe HOY el cargo de tesorero en el consejo directivo (IPIDET y consejo). El cargo cambia de
  persona cada cierto tiempo, así que se consulta en cada aprobación (`organizacion.quien_ocupa`), nunca se guarda una
  lista de personas. Aprueba con su usuario del panel, que debe ser uno de los correos de su ficha de socio. El nombre
  del cargo es configurable (`config.egresos_config.cargo_aprobador`, por defecto «Tesorero»). Si el cargo está vacante,
  aprueba un administrador (y la pantalla lo avisa). Cada aprobación guarda quién era el tesorero en ese momento.
- Archivos: en un Drive; cada egreso guarda los enlaces (`archivos`). No se suben archivos ni XML, ni se registra
  desde la cola de correos. Sin Telegram.
- Retención (recibos por honorarios): campo `retencion`; se paga `monto - retencion`.
- Moneda: lo pagado en dólares guarda `monto_original` y `tipo_cambio`; `monto` es siempre en soles.
- Reembolsos: si lo pagó una persona, `reembolsar_a` y `cci_tercero`; la vista «Por reembolsar» los junta.

Colecciones: `egresos` y `proveedores` (a quién paga IPIDET; distinto de `companies`, que son empleadoras).
"""
import re
from datetime import date, datetime, timezone
from urllib.parse import urlencode

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from config import catalogos
from config.mongo_client import db
from webapp import auth

router = APIRouter()
egresos_col = db.egresos
proveedores_col = db.proveedores

ESTADOS = {
    "registrado": ("Por aprobar", "amber"),
    "aprobado":   ("Por pagar", "blue"),
    "pagado":     ("Pagado", "green"),
    "anulado":    ("Anulado", "gray"),
}
MONEDAS = {"PEN": "Soles", "USD": "Dólares"}
_CONFIG = "egresos_config"


def asegurar_indices() -> None:
    for col, claves, opciones in ((egresos_col, [("numero", 1)], {"unique": True}),
                                  (egresos_col, [("estado", 1), ("fecha_documento", -1)], {}),
                                  (egresos_col, [("proveedor_id", 1)], {}),
                                  (egresos_col, [("origen.fila", 1)], {"unique": True, "sparse": True}),
                                  (proveedores_col, [("ruc", 1)], {})):
        try:
            col.create_index(claves, **opciones)
        except Exception as e:  # noqa: BLE001
            print(f"[egresos] Aviso: índice {col.name}.{claves}: {e}")


def ajustes() -> dict:
    return catalogos._cached(_CONFIG, lambda: db.config.find_one({"_id": _CONFIG}) or {})


def cargo_aprobador() -> str:
    return (ajustes().get("cargo_aprobador") or "Tesorero").strip()


def tesoreros() -> list[dict]:
    """Quién ocupa hoy el cargo que aprueba, con si tiene usuario en el panel para hacerlo."""
    from webapp import organizacion
    res = organizacion.quien_ocupa(cargo_aprobador())
    for t in res:
        u = db.users.find_one({"email": {"$in": t["emails"]}, "active": {"$ne": False}}, {"email": 1}) if t["emails"] else None
        t["usuario"] = u["email"] if u else ""
        # Sus permisos vigentes, incluidos los que le da su cargo (perfiles de acceso en Usuarios)
        t["con_finanzas"] = bool(u and auth.nivel(u["email"], "egresos") == "editar")
    return res


def aprobador_de(request: Request) -> dict | None:
    """El tesorero vigente que tiene esta sesión, o None. Sin tesorero vigente, un administrador hace sus veces."""
    email = (request.session.get("user_email") or "").lower()
    vigentes = tesoreros()
    t = next((t for t in vigentes if email and email in t["emails"]), None)
    if t:
        return {"email": email, "nombre": t["nombre"], "member_id": t["member_id"], "cargo": cargo_aprobador()}
    if not vigentes and request.session.get("user_role") == "admin":
        return {"email": email, "nombre": email, "member_id": "", "cargo": f"Administrador (sin {cargo_aprobador().lower()} vigente)"}
    return None


def puede_aprobar(request: Request) -> bool:
    return aprobador_de(request) is not None


def _usuario(request: Request) -> str:
    return request.session.get("user_email", "")


def _ahora():
    return datetime.now(timezone.utc)


def _oid(x: str):
    return ObjectId(x) if ObjectId.is_valid(x or "") and x == x.lower() else None


def siguiente_numero() -> int:
    ultimo = egresos_col.find_one({}, {"numero": 1}, sort=[("numero", -1)])
    return int((ultimo or {}).get("numero") or 0) + 1


def a_pagar(e: dict) -> float:
    return round(float(e.get("monto") or 0) - float(e.get("retencion") or 0), 2)


class ErroresFormulario(ValueError):
    """Todos los errores de un formulario a la vez, por campo ({nombre del campo: mensaje}), para mostrarlos junto a
    cada campo sin borrar lo que se escribió."""
    def __init__(self, errores: dict):
        self.errores = errores
        super().__init__(" ".join(errores.values()))


def _quiere_json(request: Request) -> bool:
    return "application/json" in (request.headers.get("accept") or "")


def _num(valor, nombre: str, minimo: float = 0) -> float:
    try:
        n = round(float(str(valor or "0").replace(",", "").strip() or 0), 4)
    except ValueError:
        raise ValueError(f"{nombre}: no es un número.")
    if n < minimo:
        raise ValueError(f"{nombre}: escribe un valor mayor que cero." if minimo > 0 else f"{nombre}: no puede ser negativo.")
    if n > 10_000_000:
        raise ValueError(f"{nombre}: el valor es demasiado grande.")
    return n


def _fecha(valor: str, nombre: str, obligatoria: bool = False) -> str:
    v = (valor or "").strip()
    if not v:
        if obligatoria:
            raise ValueError(f"Falta {nombre.lower()}.")
        return ""
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise ValueError(f"{nombre}: fecha no válida.")


def observaciones_de(e: dict, excluir_id=None) -> list[str]:
    """Lo que conviene revisar de un egreso (no impide guardarlo)."""
    obs = []
    tipo = e.get("tipo_doc") or ""
    if tipo in ("Factura", "Recibo por honorarios") and not e.get("proveedor_id"):
        obs.append("Falta el proveedor con su RUC.")
    if tipo in TIPOS_CON_NUMERO and not e.get("numero_doc"):
        obs.append("Falta el número del comprobante.")
    if e.get("numero_doc") and e.get("proveedor_id"):
        q = {"numero_doc": e["numero_doc"], "proveedor_id": e["proveedor_id"], "estado": {"$ne": "anulado"}}
        if excluir_id:
            q["_id"] = {"$ne": excluir_id}
        otro = egresos_col.find_one(q, {"numero": 1})
        if otro:
            obs.append(f"El mismo comprobante ya está en el egreso N.º {otro['numero']}.")
    if e.get("moneda") == "USD" and e.get("monto_original") and e.get("tipo_cambio"):
        if abs(round(e["monto_original"] * e["tipo_cambio"], 2) - float(e.get("monto") or 0)) > 0.1:
            obs.append("El monto en soles no coincide con el monto en dólares por el tipo de cambio.")
    return obs


def _limpio(f, previo: dict | None = None) -> dict:
    """Valida todo el formulario y devuelve los datos; si algo está mal, lanza ErroresFormulario con TODOS los errores
    por campo (las mismas reglas que la pantalla revisa mientras se escribe)."""
    t = lambda k, n=300: re.sub(r"\s+", " ", str(f.get(k) or "")).strip()[:n]  # noqa: E731
    errores: dict = {}

    def campo(nombre, fn):
        try:
            return fn()
        except ValueError as e:
            errores[nombre] = str(e)
            return 0
    concepto = t("concepto", 400)
    if not concepto:
        errores["concepto"] = "Escribe el concepto."
    moneda = f.get("moneda") if f.get("moneda") in MONEDAS else "PEN"
    cci = re.sub(r"\D", "", str(f.get("cci_tercero") or ""))
    if cci and len(cci) != 20:
        errores["cci_tercero"] = f"El CCI tiene 20 dígitos (hay {len(cci)})."
    datos = {
        "concepto": concepto, "categoria": t("categoria", 80), "tipo_doc": t("tipo_doc", 60),
        "numero_doc": t("numero_doc", 60).upper(),
        "fecha_documento": campo("fecha_documento", lambda: _fecha(f.get("fecha_documento"), "Fecha del documento", obligatoria=True)),
        "moneda": moneda, "retencion": campo("retencion", lambda: _num(f.get("retencion"), "Retención")),
        "evento_id": t("evento_id", 24) if _oid(t("evento_id", 24)) else "",
        "reembolsar_a": t("reembolsar_a", 120), "cci_tercero": cci,
        "notas": str(f.get("notas") or "").strip()[:2000],
    }
    if datos["categoria"] and datos["categoria"] not in catalogos.get_catalogo("categorias_egreso"):
        errores["categoria"] = "Elige una categoría de la lista (se edita en Configuración)."
    if moneda == "USD":
        datos["monto_original"] = campo("monto_original", lambda: _num(f.get("monto_original"), "Monto en dólares", 0.01))
        datos["tipo_cambio"] = campo("tipo_cambio", lambda: _num(f.get("tipo_cambio"), "Tipo de cambio", 0.01))
        datos["monto"] = round((datos["monto_original"] or 0) * (datos["tipo_cambio"] or 0), 2)
    else:
        datos["monto"] = round(campo("monto", lambda: _num(f.get("monto"), "Monto", 0.01)) or 0, 2)
        datos["monto_original"] = datos["monto"]
        datos["tipo_cambio"] = 1
    if datos["monto"] and (datos["retencion"] or 0) > datos["monto"]:
        errores["retencion"] = "La retención no puede ser mayor que el monto."
    prov = t("proveedor_id", 24)
    if prov and not (_oid(prov) and proveedores_col.find_one({"_id": _oid(prov)}, {"_id": 1})):
        errores["proveedor_id"] = "Ese proveedor ya no existe: elige otro."
    datos["proveedor_id"] = prov if "proveedor_id" not in errores else ""
    archivos = []
    for u in f.getlist("archivo") if hasattr(f, "getlist") else []:
        u = str(u).strip()
        if not u:
            continue
        if not re.match(r"https://", u):
            errores["archivo"] = "Los enlaces deben empezar con https:// (enlace del Drive)."
        archivos.append(u[:600])
    datos["archivos"] = archivos[:10]
    if errores:
        raise ErroresFormulario(errores)
    return datos


def _hist(accion: str, usuario: str, detalle: str = "") -> dict:
    return {"fecha": _ahora(), "accion": accion, "usuario": usuario, "detalle": detalle[:300]}


def _volver(ruta: str = "/egresos", **q) -> RedirectResponse:
    return RedirectResponse(ruta + ("?" + urlencode(q) if q else ""), status_code=303)


def _ctx_comun() -> dict:
    return {"estados": ESTADOS, "monedas": MONEDAS, "categorias": catalogos.get_catalogo("categorias_egreso"),
            "tipos_doc": catalogos.get_catalogo("tipos_comprobante_egreso"),
            "proveedores": [{**p, "_id": str(p["_id"])} for p in proveedores_col.find(
                {}, {"nombre": 1, "ruc": 1, "banco": 1, "cuenta": 1, "cci": 1, "email": 1, "notas": 1}).sort("nombre", 1)],
            "cuentas": [m for m in (db.config.find_one({"_id": "sitio_metodos_pago"}) or {}).get("valores") or []
                        if m.get("tipo") in ("deposito", "yape", "plin", "billetera")],
            "medios": catalogos.get_catalogo("medios_pago"),
            "bancos_catalogo": catalogos.get_catalogo("bancos"), "tipos_con_numero": list(TIPOS_CON_NUMERO)}


TIPOS_CON_NUMERO = ("Factura", "Boleta", "Recibo por honorarios", "Factura del exterior")


def _datos_form(e: dict) -> dict:
    """Lo que la pantalla del egreso necesita para llenar el formulario (solo texto y números)."""
    usd = e.get("moneda") == "USD"
    v = lambda k: "" if e.get(k) is None else e.get(k)  # noqa: E731
    return {"id": str(e.get("_id") or ""), "moneda": e.get("moneda") or "PEN",
            **{k: v(k) for k in ("concepto", "fecha_documento", "categoria", "proveedor_id", "evento_id", "tipo_doc",
                                 "numero_doc", "reembolsar_a", "cci_tercero", "notas")},
            "monto": "" if usd else v("monto"), "monto_original": v("monto_original") if usd else "",
            "tipo_cambio": v("tipo_cambio") if usd else "", "retencion": e.get("retencion") or ""}


def _personas_reembolso() -> list[str]:
    """A quiénes ya se reembolsó: para elegir el mismo nombre y que los reembolsos se junten bien."""
    return sorted({p.strip() for p in egresos_col.distinct("reembolsar_a") if p and p.strip()}, key=str.lower)


# ── Lista ─────────────────────────────────────────────────────────────────────

def _filtro(vista: str, mes: str, categoria: str, buscar: str, proveedor: str) -> dict:
    q: dict = {}
    if vista == "por_aprobar":
        q["estado"] = "registrado"
    elif vista == "por_pagar":
        q["estado"] = "aprobado"
    elif vista == "pagados":
        q["estado"] = "pagado"
    elif vista == "reembolsos":
        q.update(estado={"$in": ["registrado", "aprobado"]}, reembolsar_a={"$nin": ["", None]})
    elif vista == "revisar":
        q["observaciones.0"] = {"$exists": True}
        q["estado"] = {"$ne": "anulado"}
    else:
        q["estado"] = {"$ne": "anulado"}
    if re.fullmatch(r"\d{4}-\d{2}", mes or ""):
        q["fecha_documento"] = {"$regex": f"^{mes}"}
    if categoria:
        q["categoria"] = categoria
    if _oid(proveedor):
        q["proveedor_id"] = proveedor
    if buscar.strip():
        rx = {"$regex": re.escape(buscar.strip()[:80]), "$options": "i"}
        q["$or"] = [{"concepto": rx}, {"numero_doc": rx}, {"reembolsar_a": rx}]
    return q


@router.get("/egresos")
def lista(request: Request, vista: str = "todos", mes: str = "", categoria: str = "", buscar: str = "", proveedor: str = ""):
    from webapp.app import templates, _ctx
    q = _filtro(vista, mes, categoria, buscar, proveedor)
    filas = list(egresos_col.find(q).sort([("fecha_documento", -1), ("numero", -1)]).limit(500))
    provs = {str(p["_id"]): p for p in proveedores_col.find({}, {"nombre": 1, "ruc": 1, "banco": 1, "cci": 1})}
    for e in filas:
        e["_id"] = str(e["_id"])
        e["a_pagar"] = a_pagar(e)
        e["proveedor"] = provs.get(e.get("proveedor_id") or "", {})
    from webapp import bancos
    bancos.marcar_en_banco(filas, "egreso")   # ¿ya aparece en un estado de cuenta conciliado?
    # Contadores de las pestañas y resúmenes en UNA consulta (antes eran siete idas a la base)
    contar = lambda k: [{"$match": _filtro(k, "", "", "", "")}, {"$count": "n"}]  # noqa: E731
    facetas = next(egresos_col.aggregate([{"$facet": {
        **{k: contar(k) for k in ("por_aprobar", "por_pagar", "reembolsos", "revisar")},
        # Resumen: por mes y por categoría (pagados y por pagar), de los últimos 12 meses
        "resumen_mes": [
            {"$match": {"estado": {"$in": ["aprobado", "pagado"]}, "fecha_documento": {"$gte": f"{date.today().year - 1}-{date.today().month:02d}"}}},
            {"$group": {"_id": {"$substr": ["$fecha_documento", 0, 7]}, "total": {"$sum": "$monto"}, "n": {"$sum": 1}}},
            {"$sort": {"_id": -1}}, {"$limit": 12}],
        "resumen_cat": [
            {"$match": {"estado": {"$in": ["aprobado", "pagado"]}, **({"fecha_documento": {"$regex": f"^{mes}"}} if re.fullmatch(r"\d{4}-\d{2}", mes or "") else {})}},
            {"$group": {"_id": "$categoria", "total": {"$sum": "$monto"}}}, {"$sort": {"total": -1}}],
        "reembolsos": [
            {"$match": {"estado": {"$in": ["registrado", "aprobado"]}, "reembolsar_a": {"$nin": ["", None]}}},
            {"$group": {"_id": "$reembolsar_a", "total": {"$sum": {"$subtract": ["$monto", {"$ifNull": ["$retencion", 0]}]}}, "n": {"$sum": 1}}},
            {"$sort": {"total": -1}}],
        "reembolsos_n": contar("reembolsos"),
    }}]), {})
    conteos = {k: ((facetas.get(k if k != "reembolsos" else "reembolsos_n") or [{}])[0] or {}).get("n", 0)
               for k in ("por_aprobar", "por_pagar", "reembolsos", "revisar")}
    resumen_mes, resumen_cat, reembolsos = facetas.get("resumen_mes", []), facetas.get("resumen_cat", []), facetas.get("reembolsos", [])
    return templates.TemplateResponse(request, "egresos.html", _ctx(
        request, filas=filas, vista=vista, mes=mes, categoria=categoria, buscar=buscar, proveedor=proveedor,
        conteos=conteos, total=round(sum(e["monto"] for e in filas), 2), total_a_pagar=round(sum(e["a_pagar"] for e in filas), 2),
        resumen_mes=resumen_mes, resumen_cat=resumen_cat, reembolsos=reembolsos, puede_aprobar=puede_aprobar(request),
        tesoreros=tesoreros(), cargo_aprobador=cargo_aprobador(), cargos=list(dict.fromkeys(catalogos.get_catalogo("cargos_consejo"))),
        **_ctx_comun()))


# ── Ficha (nuevo / editar) ────────────────────────────────────────────────────

@router.get("/egresos/nuevo")
def nuevo(request: Request, monto: str = "", fecha: str = "", concepto: str = "", notas: str = ""):
    """Nuevo egreso. Desde Bancos llega con el monto, la fecha y la operación de un cargo que aún no estaba registrado."""
    from webapp.app import templates, _ctx
    e = {"moneda": "PEN", "fecha_documento": date.today().isoformat(), "archivos": []}
    try:
        if monto and float(monto) > 0:
            e["monto"] = round(float(monto), 2)
    except ValueError:
        pass
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha or ""):
        e["fecha_documento"] = fecha
    e["concepto"] = (concepto or "").strip()[:400]
    e["notas"] = (notas or "").strip()[:600]
    return templates.TemplateResponse(request, "egreso_ficha.html", _ctx(
        request, e=e, form_datos=_datos_form(e), nuevo=True, personas_reembolso=_personas_reembolso(),
        eventos=_eventos_recientes(), puede_aprobar=puede_aprobar(request), **_ctx_comun()))


def _eventos_recientes() -> list[dict]:
    return list(db.eventos_ipidet.find({"estado": {"$ne": "cancelado"}}, {"titulo": 1, "fecha": 1}).sort("fecha", -1).limit(80))


@router.get("/egresos/{egreso_id}")
def ficha(request: Request, egreso_id: str):
    from webapp.app import templates, _ctx
    e = egresos_col.find_one({"_id": _oid(egreso_id)}) if _oid(egreso_id) else None
    if not e:
        raise HTTPException(404)
    e["_id"] = str(e["_id"])
    e["a_pagar"] = a_pagar(e)
    return templates.TemplateResponse(request, "egreso_ficha.html", _ctx(
        request, e=e, form_datos=_datos_form(e), nuevo=False, eventos=_eventos_recientes(), puede_aprobar=puede_aprobar(request),
        personas_reembolso=_personas_reembolso(),
        **_ctx_comun()))


@router.post("/egresos/guardar")
async def guardar(request: Request):
    form = await request.form()
    egreso_id = str(form.get("id") or "")
    json_ = _quiere_json(request)
    try:
        datos = _limpio(form)
    except ValueError as e:
        if json_:
            return JSONResponse({"ok": False, "errores": getattr(e, "errores", {"_": str(e)})}, status_code=422)
        return _volver(f"/egresos/{egreso_id}" if egreso_id else "/egresos/nuevo", error=str(e))
    usuario = _usuario(request)
    if egreso_id:
        oid = _oid(egreso_id)
        previo = egresos_col.find_one({"_id": oid}) if oid else None
        if not previo:
            raise HTTPException(404)
        if previo["estado"] == "pagado":
            msg = "Un egreso pagado no se edita. Si hay un error, anúlalo y regístralo de nuevo."
            if json_:
                return JSONResponse({"ok": False, "errores": {"_": msg}}, status_code=409)
            return _volver(f"/egresos/{egreso_id}", error=msg)
        datos["observaciones"] = observaciones_de({**previo, **datos}, excluir_id=oid)
        cambios = {**datos, "updated_at": _ahora()}
        # Si cambia el monto de algo ya aprobado, vuelve a aprobación.
        vuelve = previo["estado"] == "aprobado" and (abs(previo.get("monto", 0) - datos["monto"]) > 0.009
                                                     or abs((previo.get("retencion") or 0) - datos["retencion"]) > 0.009)
        if vuelve:
            cambios.update(estado="registrado", aprobado_por="", aprobado_at=None)
        egresos_col.update_one({"_id": oid}, {"$set": cambios, "$push": {"historial": _hist(
            "editado" + (" (vuelve a aprobación por el cambio de monto)" if vuelve else ""), usuario)}})
        msg = "Egreso guardado." + (" Cambió el monto: vuelve a aprobación." if vuelve else "")
        if json_:
            return {"ok": True, "id": egreso_id, "numero": previo.get("numero"), "mensaje": msg,
                    "estado": cambios.get("estado", previo["estado"]), "observaciones": datos["observaciones"]}
        return _volver(f"/egresos/{egreso_id}", ok=msg)
    datos.update(numero=siguiente_numero(), estado="registrado", registrado_por=usuario, created_at=_ahora(), updated_at=_ahora(),
                 historial=[_hist("registrado", usuario)])
    datos["observaciones"] = observaciones_de(datos)
    nuevo_id = egresos_col.insert_one(datos).inserted_id
    msg = f"Egreso N.º {datos['numero']} registrado. Queda por aprobar."
    if json_:
        return {"ok": True, "id": str(nuevo_id), "numero": datos["numero"], "mensaje": msg, "nuevo": True,
                "estado": "registrado", "observaciones": datos["observaciones"]}
    return _volver(f"/egresos/{nuevo_id}", ok=msg)


@router.get("/egresos/api/comprobante-repetido")
def api_comprobante_repetido(proveedor_id: str = "", numero_doc: str = "", id: str = ""):
    """Mientras se escribe: ¿ese comprobante del mismo proveedor ya está en otro egreso?"""
    numero_doc = (numero_doc or "").strip().upper()[:60]
    if not _oid(proveedor_id) or not numero_doc:
        return {"repetido": None}
    q = {"numero_doc": numero_doc, "proveedor_id": proveedor_id, "estado": {"$ne": "anulado"}}
    if _oid(id):
        q["_id"] = {"$ne": _oid(id)}
    otro = egresos_col.find_one(q, {"numero": 1})
    return {"repetido": {"id": str(otro["_id"]), "numero": otro.get("numero")} if otro else None}


# ── Aprobar, observar, pagar, anular ──────────────────────────────────────────

async def _ids(request: Request) -> tuple[list, dict]:
    form = await request.form()
    ids = [_oid(str(x)) for x in form.getlist("id")]
    return [i for i in ids if i][:300], form


@router.post("/egresos/aprobar")
async def aprobar(request: Request):
    ap = aprobador_de(request)
    if not ap:
        raise HTTPException(403, f"Solo quien ocupa hoy el cargo de {cargo_aprobador().lower()} aprueba egresos.")
    ids, form = await _ids(request)
    usuario = _usuario(request)
    propios = egresos_col.count_documents({"_id": {"$in": ids}, "registrado_por": usuario})
    # Se guarda quién era el tesorero ese día: el cargo cambia de persona con el tiempo.
    r = egresos_col.update_many({"_id": {"$in": ids}, "estado": "registrado", "registrado_por": {"$ne": usuario}},
                                {"$set": {"estado": "aprobado", "aprobado_por": usuario, "aprobado_at": _ahora(), "observacion_tesorero": "",
                                          "aprobado_por_nombre": ap["nombre"], "aprobado_cargo": ap["cargo"],
                                          "aprobado_member_id": ap["member_id"]},
                                 "$push": {"historial": _hist("aprobado", usuario, f"{ap['nombre']} · {ap['cargo']}")}})
    msg = f"{r.modified_count} egreso(s) aprobado(s)."
    if propios:
        msg += f" {propios} no: quien registra no aprueba su propio egreso."
    return _volver_a(_destino(form), ok=msg)


@router.post("/egresos/{egreso_id}/observar")
async def observar(request: Request, egreso_id: str):
    if not puede_aprobar(request):
        raise HTTPException(403, f"Solo quien ocupa hoy el cargo de {cargo_aprobador().lower()} observa egresos.")
    form = await request.form()
    motivo = str(form.get("motivo") or "").strip()[:500]
    if not motivo:
        return _volver(f"/egresos/{egreso_id}", error="Escribe qué hay que corregir.")
    egresos_col.update_one({"_id": _oid(egreso_id), "estado": {"$in": ["registrado", "aprobado"]}},
                           {"$set": {"estado": "registrado", "observacion_tesorero": motivo, "aprobado_por": "", "aprobado_at": None},
                            "$push": {"historial": _hist("observado", _usuario(request), motivo)}})
    return _volver(f"/egresos/{egreso_id}", ok="Observación enviada: el egreso vuelve a «Por aprobar».")


@router.post("/egresos/pagar")
async def pagar(request: Request):
    ids, form = await _ids(request)
    try:
        fecha = _fecha(str(form.get("fecha_pago") or ""), "Fecha de pago", obligatoria=True)
    except ValueError as e:
        return _volver_a(_destino(form), error=str(e))
    cuenta = str(form.get("cuenta_origen") or "")[:40]
    datos = {"estado": "pagado", "fecha_pago": fecha, "operacion": str(form.get("operacion") or "").strip()[:40],
             "cuenta_origen": cuenta, "medio_pago": str(form.get("medio_pago") or "").strip()[:60],
             "pagado_por_usuario": _usuario(request), "pagado_at": _ahora()}
    r = egresos_col.update_many({"_id": {"$in": ids}, "estado": "aprobado"},
                                {"$set": datos, "$push": {"historial": _hist("pagado", _usuario(request), datos["operacion"])}})
    faltan = len(ids) - r.modified_count
    msg = f"{r.modified_count} egreso(s) marcados como pagados."
    if faltan:
        msg += f" {faltan} no: solo se paga lo aprobado por el tesorero."
    return _volver_a(_destino(form), ok=msg)


@router.post("/egresos/{egreso_id}/anular")
async def anular(request: Request, egreso_id: str):
    form = await request.form()
    motivo = str(form.get("motivo") or "").strip()[:300]
    e = egresos_col.find_one({"_id": _oid(egreso_id)}) if _oid(egreso_id) else None
    if not e:
        raise HTTPException(404)
    if e["estado"] == "pagado" and request.session.get("user_role") != "admin":
        return _volver(f"/egresos/{egreso_id}", error="Un egreso pagado solo lo anula un administrador.")
    egresos_col.update_one({"_id": e["_id"]}, {"$set": {"estado": "anulado", "motivo_anulacion": motivo},
                                               "$push": {"historial": _hist("anulado", _usuario(request), motivo)}})
    return _volver(f"/egresos/{egreso_id}", ok="Egreso anulado.")


def _destino(form) -> str:
    """Vuelve a la lista con sus filtros (campo «volver»), siempre dentro de /egresos."""
    from webapp import seguridad
    ruta = seguridad.ruta_interna(str(form.get("volver") or ""))
    return ruta if re.fullmatch(r"/egresos(/[0-9a-f]{24})?(\?[\w=&%.\-+]*)?", ruta) else "/egresos"


def _volver_a(ruta: str, **q) -> RedirectResponse:
    sep = "&" if "?" in ruta else "?"
    return RedirectResponse(ruta + (sep + urlencode(q) if q else ""), status_code=303)


# ── Proveedores ───────────────────────────────────────────────────────────────

@router.get("/egresos/proveedores/lista")
def proveedores(request: Request, buscar: str = ""):
    from webapp.app import templates, _ctx
    q = {}
    if buscar.strip():
        rx = {"$regex": re.escape(buscar.strip()[:80]), "$options": "i"}
        q = {"$or": [{"nombre": rx}, {"ruc": rx}]}
    filas = list(proveedores_col.find(q).sort("nombre", 1).limit(500))
    usos = {x["_id"]: x for x in egresos_col.aggregate([{"$match": {"estado": {"$ne": "anulado"}}},
                                                         {"$group": {"_id": "$proveedor_id", "n": {"$sum": 1}, "total": {"$sum": "$monto"}}}])}
    campos = ("nombre", "ruc", "banco", "cuenta", "cci", "email", "notas")
    filas = [{"_id": str(p["_id"]), **{k: p.get(k) or "" for k in campos},
              "uso": {k: usos.get(str(p["_id"]), {}).get(k, 0) for k in ("n", "total")}} for p in filas]
    return templates.TemplateResponse(request, "egresos_proveedores.html", _ctx(
        request, filas=filas, buscar=buscar, bancos=catalogos.get_catalogo("bancos"),
        bancos_catalogo=catalogos.get_catalogo("bancos")))


def _error_ruc(ruc: str, pid=None) -> str:
    """'' si el RUC (o DNI) sirve; si no, qué tiene. También avisa si ya es de otro proveedor."""
    if not ruc:
        return ""
    if len(ruc) not in (8, 11):
        return f"El RUC tiene 11 dígitos (o 8 si es un DNI); escribiste {len(ruc)}."
    if len(ruc) == 11:
        from webapp.sitio.ordenes import ruc_valido
        if not ruc_valido(ruc):
            return "Ese RUC no es válido: revisa los dígitos (el último no cuadra)."
    q = {"ruc": ruc}
    if pid:
        q["_id"] = {"$ne": pid}
    otro = proveedores_col.find_one(q, {"nombre": 1})
    return f"Ya está registrado como «{otro['nombre']}»." if otro else ""


def _proveedor_limpio(form, pid=None) -> dict:
    t = lambda k, n=200: re.sub(r"\s+", " ", str(form.get(k) or "")).strip()[:n]  # noqa: E731
    errores = {}
    nombre, ruc = t("nombre", 200), re.sub(r"\D", "", t("ruc", 20))
    if not nombre:
        errores["nombre"] = "Escribe el nombre o la razón social."
    error_ruc = _error_ruc(ruc, pid)
    if error_ruc:
        errores["ruc"] = error_ruc
    cuenta, cci = re.sub(r"[^\d-]", "", t("cuenta", 40)), re.sub(r"\D", "", t("cci", 40))
    if cuenta and not 6 <= len(re.sub(r"\D", "", cuenta)) <= 20:
        errores["cuenta"] = "El número de cuenta tiene entre 6 y 20 dígitos."
    if cci and len(cci) != 20:
        errores["cci"] = f"El CCI tiene 20 dígitos (hay {len(cci)})."
    email = t("email", 120)
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        errores["email"] = "Ese correo no parece válido."
    if errores:
        raise ErroresFormulario(errores)
    return {"nombre": nombre, "ruc": ruc, "banco": t("banco", 60), "cuenta": cuenta, "cci": cci, "email": email,
            "notas": t("notas", 500), "updated_at": _ahora()}


@router.get("/egresos/api/ruc")
def api_ruc(ruc: str = "", id: str = ""):
    """Mientras se escribe el RUC: si es válido y si ya es de otro proveedor."""
    return {"error": _error_ruc(re.sub(r"\D", "", ruc or "")[:11], _oid(id))}


@router.post("/egresos/proveedores/guardar")
async def guardar_proveedor(request: Request):
    """Crea o actualiza. Los egresos guardan solo `proveedor_id`: al editar aquí, todos muestran los datos nuevos."""
    form = await request.form()
    json_ = _quiere_json(request)
    pid = _oid(str(form.get("id") or ""))
    try:
        datos = _proveedor_limpio(form, pid)
    except ErroresFormulario as e:
        if json_:
            return JSONResponse({"ok": False, "errores": e.errores}, status_code=422)
        return _volver("/egresos/proveedores/lista", error=str(e))
    if pid:
        proveedores_col.update_one({"_id": pid}, {"$set": datos})
    else:
        pid = proveedores_col.insert_one({**datos, "created_at": _ahora()}).inserted_id
    if json_:
        n = egresos_col.count_documents({"proveedor_id": str(pid), "estado": {"$ne": "anulado"}})
        return {"ok": True, "proveedor": {"_id": str(pid), **{k: datos[k] for k in ("nombre", "ruc", "banco", "cuenta", "cci", "email", "notas")}},
                "mensaje": "Proveedor guardado." + (f" Sus {n} egreso(s) ya muestran estos datos." if n else "")}
    return _volver("/egresos/proveedores/lista", ok="Proveedor guardado.")


@router.post("/egresos/configuracion")
async def configuracion(request: Request):
    """Qué cargo del consejo aprueba (por defecto «Tesorero»). La persona sale siempre del consejo vigente."""
    if request.session.get("user_role") != "admin":
        raise HTTPException(403, "Solo un administrador define qué cargo aprueba.")
    form = await request.form()
    cargo = str(form.get("cargo_aprobador") or "").strip()
    if cargo not in catalogos.get_catalogo("cargos_consejo"):
        return _volver(error="Elige un cargo del consejo directivo.")
    db.config.update_one({"_id": _CONFIG}, {"$set": {"cargo_aprobador": cargo}, "$unset": {"aprobadores": ""}}, upsert=True)
    catalogos.invalidar()
    return _volver(ok=f"Aprueba quien ocupe el cargo de {cargo}.")


# ── Excel para el contador ────────────────────────────────────────────────────

@router.get("/egresos/exportar/excel")
def exportar(request: Request, vista: str = "todos", mes: str = "", categoria: str = "", buscar: str = "", proveedor: str = ""):
    import io
    from openpyxl import Workbook
    q = _filtro(vista, mes, categoria, buscar, proveedor)
    provs = {str(p["_id"]): p for p in proveedores_col.find({})}
    wb = Workbook()
    ws = wb.active
    ws.title = "Egresos"
    ws.append(["N.º", "Fecha documento", "Concepto", "Categoría", "Proveedor", "RUC", "Tipo comprobante", "N.º comprobante",
               "Moneda", "Monto original", "Tipo de cambio", "Monto S/", "Retención S/", "A pagar S/", "Estado", "Fecha de pago",
               "Operación", "Reembolsar a", "Evento", "Archivos"])
    for e in egresos_col.find(q).sort([("fecha_documento", 1), ("numero", 1)]):
        p = provs.get(e.get("proveedor_id") or "", {})
        ws.append([e.get("numero"), e.get("fecha_documento"), e.get("concepto"), e.get("categoria"), p.get("nombre", ""), p.get("ruc", ""),
                   e.get("tipo_doc"), e.get("numero_doc"), e.get("moneda"), e.get("monto_original"), e.get("tipo_cambio"), e.get("monto"),
                   e.get("retencion") or 0, a_pagar(e), ESTADOS.get(e.get("estado"), (e.get("estado"),))[0], e.get("fecha_pago", ""),
                   e.get("operacion", ""), e.get("reembolsar_a", ""), e.get("evento_id", ""), " ; ".join(e.get("archivos") or [])])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="egresos{("-" + mes) if mes else ""}.xlsx"'})
