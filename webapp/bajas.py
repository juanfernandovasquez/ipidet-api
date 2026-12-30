"""Bajas de socios (pedido del usuario, 2026-12-30: «tiene que ser retirado del padrón, no es más un asociado, pierde
todos los beneficios»): dar de baja, corregir y reincorporar.

- **Único camino** para que un socio deje de estar activo: `dar_de_baja`. Guarda en `members.baja` la fecha, el motivo
  (catálogo `motivos_baja`), la nota, el sustento (enlace) y una foto de lo que debía. La ficha, sus pagos, comprobantes y
  eventos se conservan: nunca se borra a nadie.
- `members.estado` pasa a «retirar» («Retirado del padrón»). Solo es asociado quien está «activo»: el retirado no sale en
  el padrón ni en los buscadores, no se le generan cobros, no recibe comunicaciones de asociados, no tiene constancia, y
  en la página web queda como cualquier cuenta gratuita (sin grabaciones de socios, directorio ni precio de socio).
- En Público deja de figurar como socio y no recibe envíos (`sin_avisos`) salvo que él mismo se suscriba.
- **Lo que debía lo decide la persona, nunca el programa:** `cerrar` (sus deudas pasan al estado «retirar», que no se
  cobra) o `mantener` (siguen como deuda). La cuota de un año posterior a la baja se cierra siempre.
- `reincorporar` lo vuelve a activar, dice desde qué año paga y, si se elige, le devuelve las deudas que se cerraron.
  Lo anterior queda en `members.bajas_anteriores`.
Nada de esto envía correos.
"""
import io
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from bson import ObjectId
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from config import catalogos
from config.mongo_client import db
from webapp import db as pdb
from webapp.agente_db import _sin_tildes

router = APIRouter()
DEUDA = {"cerrar": "Dejar de cobrarla", "mantener": "Seguir cobrándola"}


def hoy() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=5)).date().isoformat()   # hora de Lima


def _nombre(m: dict) -> str:
    return f"{(m.get('apellidos') or '').strip()}, {(m.get('nombres') or '').strip()}".strip(", ") or m.get("member_id", "")


def _fecha(valor: str, que: str) -> str:
    try:
        f = date.fromisoformat(str(valor or "").strip()).isoformat()
    except ValueError:
        raise ValueError(f"Pon la {que}.")
    if f > hoy():
        raise ValueError(f"La {que} no puede ser futura: regístrala ese día.")
    return f


def _datos(motivo, nota, sustento) -> dict:
    motivo = " ".join(str(motivo or "").split())
    if motivo not in catalogos.get_catalogo("motivos_baja"):
        raise ValueError("Elige el motivo de la lista.")
    sustento = str(sustento or "").strip()[:500]
    if sustento and not re.match(r"https://\S+$", sustento):
        raise ValueError("El sustento es un enlace que empieza con https://")
    return {"motivo": motivo, "nota": " ".join(str(nota or "").split())[:500], "sustento": sustento}


def revisar(member_ids: list[str]) -> list[dict]:
    """Lo que pasaría al dar de baja a cada uno: lo que debe, lo que lo impide y lo que conviene saber. Solo lee."""
    from webapp import cobranza, organizacion
    ids = list(dict.fromkeys(str(i) for i in member_ids if i))[:200]
    socios = {m["member_id"]: m for m in db.members.find({"member_id": {"$in": ids}}, {
        "member_id": 1, "apellidos": 1, "nombres": 1, "estado": 1, "baja": 1, "emails": 1})}
    cartera = cobranza.cartera(ids)
    cargos: dict[str, list] = {}
    for f in db.consejo_directivo.find({"member_id": {"$in": ids}}):
        if organizacion.es_vigente(f):
            cargos.setdefault(f["member_id"], []).append(f.get("cargo") or "")
    actual = hoy()[:4]
    adelantado: dict[str, list] = {}
    for p in db.payments.find({"member_id": {"$in": ids}, "estado": "pagado", "periodo": {"$gt": actual}}, {"member_id": 1, "periodo": 1}):
        adelantado.setdefault(p["member_id"], []).append(p["periodo"])
    inscrito: dict[str, list] = {}
    for ev in db.eventos_ipidet.find({"inscritos.member_id": {"$in": ids}, "fecha": {"$gte": hoy()}, "estado": {"$ne": "cancelado"}},
                                     {"titulo": 1, "inscritos.member_id": 1}):
        for i in ev.get("inscritos") or []:
            if i.get("member_id") in socios:
                inscrito.setdefault(i["member_id"], []).append(f"«{ev.get('titulo') or ''}»")
    correos = {(e.get("email") or "").strip().lower(): mid for mid, m in socios.items() for e in m.get("emails") or []}
    panel = {correos[u["email"]] for u in db.users.find({"email": {"$in": list(correos)}, "active": {"$ne": False}}, {"email": 1})}
    salida = []
    for mid in ids:
        m, c = socios.get(mid), cartera.get(mid) or {}
        if not m:
            continue
        impide, avisos = "", []
        if m.get("baja"):
            impide = "Ya está de baja."
        elif cargos.get(mid):
            impide = f"Hoy es {', '.join(cargos[mid])} en el consejo directivo: primero termina su cargo en IPIDET y consejo."
        elif c.get("en_revision"):
            impide = f"Informó en la página web el pago de {', '.join(c['en_revision'])}: primero confírmalo u obsérvalo en Pagos web."
        if c.get("a_cargo_empresa"):
            avisos.append(f"La cuota {', '.join(c['a_cargo_empresa'])} está en una factura al crédito de su empresa: se le sigue cobrando a la empresa.")
        if inscrito.get(mid):
            avisos.append(f"Está inscrito en {', '.join(inscrito[mid])}: si entró con precio de asociado, revísalo en Eventos.")
        if adelantado.get(mid):
            avisos.append(f"Ya pagó la cuota {', '.join(sorted(adelantado[mid]))}: si corresponde devolverla, se hace con una nota de crédito en Comprobantes.")
        if mid in panel:
            avisos.append("Tiene una cuenta de este panel: si ya no debe entrar, desactívala en Usuarios.")
        salida.append({"member_id": mid, "nombre": _nombre(m), "debe": c.get("total", 0.0), "periodos": c.get("periodos", []),
                       "impide": impide, "avisos": avisos})
    return salida


def dar_de_baja(member_id: str, fecha: str, motivo: str, deuda: str = "", nota: str = "", sustento: str = "",
                usuario: str = "") -> dict:
    """Da de baja a un socio. `deuda` (cerrar | mantener) es obligatoria si debe algo. Devuelve {cerradas, siguen}."""
    from webapp import cobranza
    f, datos = _fecha(fecha, "fecha de la baja"), _datos(motivo, nota, sustento)
    rev = revisar([member_id])
    if not rev:
        raise ValueError("Ese socio no existe.")
    if rev[0]["impide"]:
        raise ValueError(rev[0]["impide"])
    lineas = (cobranza.cartera([member_id]).get(member_id) or {}).get("lineas") or []
    if any(x["periodo"] <= f[:4] for x in lineas) and deuda not in DEUDA:
        raise ValueError("Elige qué hacer con lo que debe.")
    cerrar = [x for x in lineas if deuda == "cerrar" or x["periodo"] > f[:4]]
    siguen = [x["periodo"] for x in lineas if x not in cerrar]
    # Los años que ya paga el plan de otro año (acuerdo) no tienen saldo propio: se cierran con ese plan
    planes = [x["payment_id"] for x in cerrar]
    por_plan = [{"payment_id": str(p["_id"]), "periodo": p["periodo"], "estado": p["estado"], "saldo": 0.0} for p in db.payments.find(
        {"member_id": member_id, "en_acuerdo": {"$in": planes}, "estado": {"$in": list(catalogos.ESTADOS_CON_DEUDA)}})] if planes else []
    pagos = [{"payment_id": x["payment_id"], "periodo": x["periodo"], "estado": x["estado"], "saldo": x["saldo"]} for x in cerrar] + por_plan
    baja = {"fecha": f, **datos, "deuda": deuda if lineas else "", "debia": round(sum(x["saldo"] for x in lineas), 2),
            "periodos_debia": [x["periodo"] for x in lineas], "pagos_cerrados": pagos,
            "usuario": usuario, "registrada_el": datetime.now(timezone.utc)}
    asistente = (db.members.find_one({"member_id": member_id}, {"asistente": 1}) or {}).get("asistente")
    if asistente:               # pierde el acceso y las copias; si el socio vuelve, se indica de nuevo
        baja["asistente"] = asistente
    # Primero la ficha (solo si nadie la dio de baja a la vez) y después sus pagos
    if not db.members.update_one({"member_id": member_id, "baja": {"$exists": False}},
                                 {"$set": {"estado": "retirar", "baja": baja}, "$unset": {"asistente": ""}}).modified_count:
        raise ValueError("Ya está de baja.")
    for x in pagos:
        pdb.update_payment(x["payment_id"], estado="retirar")
    # En Público deja de ser socio y sale de los envíos; se recuerda cómo estaba por si vuelve
    fichas = [{"id": str(p["_id"]), "sin_avisos": bool(p.get("sin_avisos"))}
              for p in db.publico.find({"member_id": member_id}, {"sin_avisos": 1})]
    if fichas:
        db.members.update_one({"member_id": member_id}, {"$set": {"baja.publico": fichas}})
        db.publico.update_many({"member_id": member_id}, {"$set": {"es_socio": False, "sin_avisos": True}})
    cerradas = sorted({x["periodo"] for x in pagos})
    pdb.add_comentario(member_id, f"Baja el {_pe(f)}. Motivo: {datos['motivo']}." + (f" {datos['nota']}." if datos["nota"] else "")
                       + (f" Se deja de cobrar: {', '.join(cerradas)}." if cerradas else "")
                       + (f" Sigue debiendo: {', '.join(siguen)}." if siguen else ""), usuario)
    catalogos.invalidar()
    return {"cerradas": cerradas, "siguen": siguen}


def corregir(member_id: str, fecha: str, motivo: str, nota: str = "", sustento: str = "", usuario: str = "") -> None:
    """Corrige los datos de una baja ya registrada. No toca pagos ni el estado."""
    f, datos = _fecha(fecha, "fecha de la baja"), _datos(motivo, nota, sustento)
    if not db.members.update_one({"member_id": member_id, "baja": {"$exists": True}},
                                 {"$set": {"baja.fecha": f, **{f"baja.{k}": v for k, v in datos.items()}}}).matched_count:
        raise ValueError("Ese socio no está de baja.")
    pdb.add_comentario(member_id, f"Se corrigieron los datos de su baja: {_pe(f)}, {datos['motivo']}.", usuario)


def reincorporar(member_id: str, fecha: str, desde: str, deuda: str = "", nota: str = "", usuario: str = "") -> dict:
    """Vuelve a ser socio activo. `desde` = primer año que paga tras volver; `deuda` = «recuperar» (vuelven a deberse las
    cuotas que se cerraron con la baja) o «no». Devuelve {recuperadas, cobro}."""
    m = db.members.find_one({"member_id": member_id})
    if not m or m.get("estado") == "activo":
        raise ValueError("Ese socio ya está activo.")
    f, desde = _fecha(fecha, "fecha de reincorporación"), str(desde or "").strip()
    baja = m.get("baja") or {}
    if baja.get("fecha") and f < baja["fecha"]:
        raise ValueError(f"No puede ser anterior a su baja ({_pe(baja['fecha'])}).")
    if not re.fullmatch(r"20\d\d", desde):
        raise ValueError("Elige desde qué año paga.")
    cerrados = baja.get("pagos_cerrados") or []
    if any(x["periodo"] < desde for x in cerrados) and deuda not in ("recuperar", "no"):
        raise ValueError("Elige qué hacer con lo que debía.")
    nota = " ".join(str(nota or "").split())[:500]
    hecho = {**baja, "reingreso": {"fecha": f, "desde": desde, "deuda": deuda, "nota": nota, "usuario": usuario,
                                   "registrado_el": datetime.now(timezone.utc)}}
    if not db.members.update_one({"member_id": member_id, "estado": m.get("estado")},
                                 {"$set": {"estado": "activo"}, "$unset": {"baja": ""}, "$push": {"bajas_anteriores": hecho}}).modified_count:
        raise ValueError("Otra persona acaba de cambiar esta ficha: vuelve a abrirla.")
    recuperadas = []
    for x in cerrados:
        if x["periodo"] < desde and deuda != "recuperar":
            continue
        pago = db.payments.find_one({"_id": ObjectId(x["payment_id"])}, {"estado": 1})
        if pago and pago.get("estado") == "retirar":     # lo que cambió después de la baja (p. ej. lo pagó) no se toca
            pdb.update_payment(x["payment_id"], estado=x["estado"])
            recuperadas.append(x["periodo"])
    db.publico.update_many({"member_id": member_id}, {"$set": {"es_socio": True}})
    con_avisos = [ObjectId(x["id"]) for x in baja.get("publico") or [] if not x["sin_avisos"]]
    if con_avisos:
        db.publico.update_many({"_id": {"$in": con_avisos}}, {"$set": {"sin_avisos": False}})
    cobro = ""
    if desde in catalogos.get_periodos_cobro() and not db.payments.find_one({"member_id": member_id, "periodo": desde}, {"_id": 1}):
        pdb.get_or_create_payment(member_id, desde)
        cobro = desde
    pdb.add_comentario(member_id, f"Reincorporación el {_pe(f)}: paga desde {desde}." + (f" {nota}." if nota else "")
                       + (f" Vuelve a deber: {', '.join(sorted(set(recuperadas)))}." if recuperadas else ""), usuario)
    catalogos.invalidar()
    return {"recuperadas": sorted(set(recuperadas)), "cobro": cobro}


def _pe(f: str) -> str:
    return f"{f[8:10]}/{f[5:7]}/{f[:4]}" if len(f or "") >= 10 else (f or "")


# ── Listas ────────────────────────────────────────────────────────────────────

def por_evaluar(segmento: str) -> list[dict]:
    """Socios activos que deben (mismos segmentos que Cobranza), del que más debe al que menos. Solo ayuda a decidir."""
    from webapp import cobranza
    per = catalogos.get_periodo_actual()
    socios = {m["member_id"]: m for m in db.members.find({"estado": "activo"}, {"member_id": 1, "apellidos": 1, "nombres": 1, "emails": 1})}
    cartera = cobranza.cartera(list(socios))
    contacto = cobranza.ultimo_contacto(list(socios))
    filas = [{"member_id": mid, "nombre": _nombre(socios[mid]), "debe": c["total"], "periodos": c["periodos"],
              "en_revision": bool(c["en_revision"]), "correo": pdb.correo_principal(socios[mid]) or "", "contacto": contacto.get(mid)}
             for mid, c in cartera.items() if mid in socios and cobranza.en_segmento(c, segmento, per)]
    return sorted(filas, key=lambda x: (-x["debe"], x["nombre"]))


def registradas() -> list[dict]:
    """Quienes hoy están de baja, de la más reciente a la más antigua; primero las que no tienen fecha ni motivo."""
    filas = [{"member_id": m["member_id"], "nombre": _nombre(m), "baja": m.get("baja") or {}, "notas": m.get("notas") or ""}
             for m in db.members.find({"estado": {"$ne": "activo"}}, {"member_id": 1, "apellidos": 1, "nombres": 1, "baja": 1, "notas": 1})]
    filas.sort(key=lambda x: x["nombre"])
    filas.sort(key=lambda x: x["baja"].get("fecha") or "9999", reverse=True)
    return filas


def por_anio() -> dict[str, int]:
    """Bajas de cada año, también las de quienes ya volvieron."""
    res: dict[str, int] = {}
    for m in db.members.find({"$or": [{"baja": {"$exists": True}}, {"bajas_anteriores.0": {"$exists": True}}]},
                             {"baja.fecha": 1, "bajas_anteriores.fecha": 1}):
        for b in [m.get("baja") or {}] + (m.get("bajas_anteriores") or []):
            if b.get("fecha"):
                res[b["fecha"][:4]] = res.get(b["fecha"][:4], 0) + 1
    return res


# ── Panel (/members/bajas) ────────────────────────────────────────────────────

@router.get("/members/bajas")
def pagina(request: Request, vista: str = "registradas", segmento: str = "anteriores", search: str = ""):
    from webapp import cobranza
    from webapp.app import _ctx, templates
    segmento = segmento if segmento in cobranza.SEGMENTOS else "anteriores"
    evaluar = vista == "evaluar"
    filas = por_evaluar(segmento) if evaluar else registradas()
    if not evaluar and search.strip():
        filas = [x for x in filas if all(t in _sin_tildes(f"{x['nombre']} {x['member_id']}") for t in _sin_tildes(search).split())]
    return templates.TemplateResponse(request, "bajas.html", _ctx(
        request, vista="evaluar" if evaluar else "registradas", segmento=segmento, filas=filas, search=search,
        segmentos=[(k, v[0]) for k, v in cobranza.SEGMENTOS.items()], anio=hoy()[:4], del_anio=por_anio().get(hoy()[:4], 0),
        **contexto_modal()))


def contexto_modal() -> dict:
    """Lo que necesita `_baja_modal.html`."""
    anio = int(hoy()[:4])
    return {"motivos_baja": catalogos.get_catalogo("motivos_baja"), "hoy_baja": hoy(),
            "anios_reingreso": sorted({*catalogos.get_periodos_cobro(), str(anio), str(anio + 1)} - {str(a) for a in range(2000, anio)}),
            "deuda_baja": DEUDA}


@router.get("/members/bajas/revisar")
def api_revisar(ids: str = ""):
    return {"socios": revisar(ids.split(","))}


@router.get("/members/bajas/excel")
def excel():
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Bajas"
    ws.append(["N.º", "Socio", "Fecha de baja", "Motivo", "Nota", "Debía (S/)", "Años que debía", "Deuda", "Sustento", "Registrado por"])
    for c in ws[1]:
        c.font = Font(bold=True)
    for x in registradas():
        b = x["baja"]
        ws.append([
            x["member_id"], x["nombre"], date.fromisoformat(b["fecha"]) if b.get("fecha") else "Sin registrar", b.get("motivo") or "",
            b.get("nota") or "", b.get("debia") or 0, ", ".join(b.get("periodos_debia") or []), DEUDA.get(b.get("deuda"), ""),
            b.get("sustento") or "", b.get("usuario") or ""])
    for i, ancho in enumerate((14, 38, 14, 30, 40, 12, 18, 20, 40, 28), 1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = ancho
    for fila in ws.iter_rows(min_row=2):
        fila[2].number_format, fila[5].number_format = "dd/mm/yyyy", "#,##0.00"
    ws.freeze_panes = "C2"
    for fila in ws.iter_rows(min_row=2):      # un texto que empieza con «=» es texto, no una fórmula
        for c in fila:
            if c.data_type == "f":
                c.data_type = "s"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f"attachment; filename=Retirados_IPIDET_{hoy()}.xlsx"})


def _permiso(request: Request):
    from webapp import auth
    from webapp.app import _sin_accion
    return None if auth.puede_req(request, "members.baja") else _sin_accion("members.baja")


@router.post("/members/bajas")
async def api_baja(request: Request):
    """{ids, fecha, motivo, deuda, nota, sustento} → {hechas, errores}. Cada socio por separado: el que no se puede, se dice."""
    if (no := _permiso(request)):
        return no
    d = await request.json()
    hechas, errores = [], []
    for mid in list(dict.fromkeys(str(i) for i in d.get("ids") or []))[:200]:
        try:
            dar_de_baja(mid, d.get("fecha"), d.get("motivo"), str(d.get("deuda") or ""), d.get("nota"), d.get("sustento"),
                        request.session.get("user_email", ""))
            hechas.append(mid)
        except ValueError as exc:
            errores.append({"member_id": mid, "error": str(exc)})
    if not hechas:
        return JSONResponse({"error": errores[0]["error"] if errores else "Elige al menos un socio."}, status_code=400)
    return {"hechas": hechas, "errores": errores}


@router.post("/members/{member_id}/baja/corregir")
async def api_corregir(request: Request, member_id: str):
    if (no := _permiso(request)):
        return no
    d = await request.json()
    try:
        corregir(member_id, d.get("fecha"), d.get("motivo"), d.get("nota"), d.get("sustento"), request.session.get("user_email", ""))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"ok": True}


@router.post("/members/{member_id}/reincorporar")
async def api_reincorporar(request: Request, member_id: str):
    if (no := _permiso(request)):
        return no
    d = await request.json()
    try:
        return reincorporar(member_id, d.get("fecha"), d.get("desde"), str(d.get("deuda") or ""), d.get("nota"),
                            request.session.get("user_email", ""))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
