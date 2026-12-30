"""Cuentas de empresa (decisión del usuario, 2026-11-28).

- Una empresa grande (EY) es un GRUPO de sociedades. Cada sociedad es una ficha de Empresas (`companies`) con su
  razón social y RUC; las del mismo grupo comparten `companies.grupo` (texto, por ejemplo «EY").
- Cada socio se liga a UNA sociedad: `members.empresa_id` (FK → companies._id). Se hace en la ficha de la empresa
  (/empresas/{id}) o en la del socio. Nunca se deduce del centro de trabajo: las sugerencias se confirman a mano.
- Quien tiene su correo en `companies.accesos_web` de una sociedad entra a /web/empresa y ve todo el grupo.
  Una empresa puede tener varios usuarios.
- Qué ve de cada socio (lo definió el usuario): nombre, DNI, N.º de socio, sociedad, si está al día (y lo que
  debe) y su asistencia a eventos. Nada más: ni teléfonos ni correos.
- Puede elegir qué cuotas pagar: `ordenes.pagar_empresa` crea UNA orden «empresa» con esas cuotas, que se paga,
  informa y confirma como cualquier otra (ordenes.confirmar aplica cada cuota en Cobranzas, R3).
"""
import re
from datetime import date, timedelta
from urllib.parse import urlencode

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from config import catalogos
from config.mongo_client import db

router = APIRouter()
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def asegurar_indices() -> None:
    for col, campo in ((db.companies, "accesos_web"), (db.companies, "grupo"), (db.members, "empresa_id")):
        try:
            col.create_index(campo)
        except Exception as e:  # noqa: BLE001
            print(f"[sitio] Aviso: índice {col.name}.{campo}: {e}")


def _oid(x: str):
    return ObjectId(x) if ObjectId.is_valid(x or "") and x == x.lower() else None


def grupo_de(c: dict) -> str:
    return (c.get("grupo") or "").strip() or (c.get("nombre") or "").strip()


def sociedades_del_grupo(c: dict) -> list[dict]:
    if (c.get("grupo") or "").strip():
        return list(db.companies.find({"grupo": c["grupo"].strip()}).sort("razon_social", 1))
    return [c]


def acceso(email: str) -> dict | None:
    """{grupo, sociedades:[{id, nombre, razon_social, ruc}]} si ese correo administra una empresa."""
    email = (email or "").strip().lower()
    if not email:
        return None
    propias = list(db.companies.find({"accesos_web": email}))
    if not propias:
        return None
    sociedades: dict[str, dict] = {}
    for c in propias:
        for s in sociedades_del_grupo(c):
            sociedades[str(s["_id"])] = {"id": str(s["_id"]), "nombre": s.get("nombre", ""),
                                         "razon_social": s.get("razon_social") or s.get("nombre", ""),
                                         "ruc": s.get("ruc", "")}
    return {"grupo": grupo_de(propias[0]), "sociedades": sorted(sociedades.values(), key=lambda s: s["razon_social"])}


def _asistencias(mids: list[str]) -> dict[str, dict]:
    """Por socio: eventos de los últimos 24 meses a los que se inscribió y si asistió."""
    desde = (date.today() - timedelta(days=730)).isoformat()
    res = {m: {"inscrito": 0, "asistio": 0, "eventos": []} for m in mids}
    if not mids:
        return res
    for ev in db.eventos_ipidet.find(
            {"fecha": {"$gte": desde}, "$or": [{"inscritos.member_id": {"$in": mids}}, {"zoom_registrants.member_id": {"$in": mids}}]},
            {"titulo": 1, "fecha": 1, "inscritos.member_id": 1, "inscritos.asistio": 1,
             "zoom_registrants.member_id": 1, "zoom_registrants.asistio": 1}).sort("fecha", -1):
        estado: dict[str, bool | None] = {}
        for i in ev.get("inscritos") or []:
            if i.get("member_id") in res:
                estado[i["member_id"]] = bool(i.get("asistio")) if i.get("asistio") is not None else estado.get(i["member_id"])
        for z in ev.get("zoom_registrants") or []:
            if z.get("member_id") in res:
                estado[z["member_id"]] = bool(z.get("asistio")) or bool(estado.get(z["member_id"]))
        for mid, asistio in estado.items():
            r = res[mid]
            r["inscrito"] += 1
            r["asistio"] += 1 if asistio else 0
            if len(r["eventos"]) < 8:
                r["eventos"].append({"titulo": ev.get("titulo", ""), "fecha": ev.get("fecha", ""), "asistio": asistio})
    return res


def socios(acc: dict) -> list[dict]:
    """Los socios ligados a las sociedades del grupo, con lo que la empresa puede ver y pagar."""
    from webapp.sitio import ordenes
    por_id = {s["id"]: s for s in acc["sociedades"]}
    miembros = list(db.members.find({"estado": "activo", "empresa_id": {"$in": list(por_id)}},
                                    {"member_id": 1, "apellidos": 1, "nombres": 1, "dni": 1, "estado": 1, "empresa_id": 1})
                    .sort([("apellidos", 1), ("nombres", 1)]))
    mids = [m["member_id"] for m in miembros]
    deudas = ordenes.cuotas_pendientes(mids)
    asist = _asistencias(mids)
    periodo = catalogos.get_periodo_actual()
    del_periodo = {p["member_id"]: p.get("estado") for p in db.payments.find({"member_id": {"$in": mids}, "periodo": periodo},
                                                                              {"member_id": 1, "estado": 1})}
    en_curso = ordenes.claves_en_curso()
    filas = []
    for m in miembros:
        pendientes = []
        for f in deudas.get(m["member_id"], []):
            clave = f"cuota:{f['payment_id']}:{f['cuota_numero'] or 0}"
            pendientes.append({**f, "clave": clave, "en_curso": clave in en_curso})
        estado_p = del_periodo.get(m["member_id"], "")
        filas.append({
            "member_id": m["member_id"], "nombre": f"{(m.get('apellidos') or '').strip()}, {(m.get('nombres') or '').strip()}".strip(", "),
            "dni": m.get("dni") or "", "activo": m.get("estado") == "activo",
            "sociedad": por_id.get(m.get("empresa_id"), {}), "pendientes": pendientes,
            "debe": round(sum(p["monto"] for p in pendientes), 2),
            "al_dia": not pendientes, "estado_periodo": catalogos.ESTADOS_PAGO.get(estado_p, (estado_p or "Sin registro",))[0],
            "asistencia": asist.get(m["member_id"], {"inscrito": 0, "asistio": 0, "eventos": []}),
        })
    return filas


# ── Panel: ficha de la empresa (/empresas/{id}) ───────────────────────────────

def _volver(company_id: str, **q) -> RedirectResponse:
    return RedirectResponse(f"/empresas/{company_id}" + ("?" + urlencode(q) if q else ""), status_code=303)


@router.get("/empresas/{company_id}")
def ficha(request: Request, company_id: str):
    from webapp.app import templates, _ctx
    oid = _oid(company_id)
    c = db.companies.find_one({"_id": oid}) if oid else None
    if not c:
        raise HTTPException(404)
    grupo = sociedades_del_grupo(c)
    ids = [str(s["_id"]) for s in grupo]
    ligados = list(db.members.find({"estado": "activo", "empresa_id": {"$in": ids}},
                                   {"member_id": 1, "apellidos": 1, "nombres": 1, "dni": 1, "estado": 1, "empresa_id": 1})
                   .sort([("apellidos", 1)]))
    # Sugerencias (se confirman a mano): pagó la empresa o su centro de trabajo menciona el nombre o el grupo.
    nombres = {n for s in grupo for n in (s.get("nombre"), s.get("grupo")) if n and len(n.strip()) >= 2}
    texto = [{"centro_trabajo": {"$regex": rf"(^|\W){re.escape(n.strip())}(\W|$)", "$options": "i"}} for n in nombres]
    pagados = db.payments.distinct("member_id", {"$or": [{"empresa_id": {"$in": ids}},
                                                           *[{"empresa_pagadora": {"$regex": rf"^{re.escape(n.strip())}$", "$options": "i"}} for n in nombres]]})
    sugeridos = list(db.members.find({"estado": "activo", "empresa_id": {"$in": [None, ""]},
                                      "$or": [{"member_id": {"$in": pagados}}, *texto]},
                                     {"member_id": 1, "apellidos": 1, "nombres": 1, "centro_trabajo": 1}).sort("apellidos", 1).limit(300))
    for s in grupo:
        s["_id"] = str(s["_id"])
    return templates.TemplateResponse(request, "empresa_ficha.html", _ctx(
        request, c={**c, "_id": str(c["_id"])}, grupo=grupo, ligados=ligados, sugeridos=sugeridos,
        pagados=set(pagados), por_id={s["_id"]: s for s in grupo},
        grupos=sorted(g for g in db.companies.distinct("grupo") if g)))


@router.post("/empresas/{company_id}/grupo")
async def guardar_grupo(request: Request, company_id: str):
    oid = _oid(company_id)
    if not oid or not db.companies.find_one({"_id": oid}, {"_id": 1}):
        raise HTTPException(404)
    form = await request.form()
    grupo = re.sub(r"\s+", " ", str(form.get("grupo") or "")).strip()[:80]
    correos, malos = [], []
    for x in form.getlist("acceso"):
        e = str(x).strip().lower()
        if not e:
            continue
        (correos if _EMAIL.fullmatch(e) and len(e) <= 120 else malos).append(e)
    if malos:
        return _volver(company_id, error=f"Correo no válido: {', '.join(malos[:3])}")
    db.companies.update_one({"_id": oid}, {"$set": {"grupo": grupo, "accesos_web": sorted(set(correos))[:30]}})
    return _volver(company_id, ok="Grupo y acceso a la página web guardados.")


@router.post("/empresas/{company_id}/socios")
async def ligar_socios(request: Request, company_id: str):
    """Liga (o quita) socios a una sociedad. `sociedad_id` vacío = quitar el vínculo."""
    oid = _oid(company_id)
    if not oid or not db.companies.find_one({"_id": oid}, {"_id": 1}):
        raise HTTPException(404)
    form = await request.form()
    sociedad = str(form.get("sociedad_id") or "")
    if sociedad and not db.companies.find_one({"_id": _oid(sociedad)}, {"_id": 1}):
        return _volver(company_id, error="Elige una sociedad válida.")
    mids = [str(x).strip().upper() for x in form.getlist("member_id") if str(x).strip()][:500]
    if not mids:
        return _volver(company_id, error="Elige al menos un socio.")
    db.members.update_many({"member_id": {"$in": mids}},
                           {"$set": {"empresa_id": sociedad}} if sociedad else {"$unset": {"empresa_id": ""}})
    return _volver(company_id, ok=(f"{len(mids)} socio(s) ligado(s)." if sociedad else f"{len(mids)} socio(s) desligado(s)."))


@router.post("/members/{member_id}/empresa")
async def empresa_de_socio(request: Request, member_id: str):
    form = await request.form()
    sociedad = str(form.get("empresa_id") or "")
    if sociedad and not db.companies.find_one({"_id": _oid(sociedad)}, {"_id": 1}):
        raise HTTPException(400, "Sociedad no válida")
    db.members.update_one({"member_id": member_id},
                          {"$set": {"empresa_id": sociedad}} if sociedad else {"$unset": {"empresa_id": ""}})
    return RedirectResponse(f"/members/{member_id}?ok=" + ("Empresa guardada" if sociedad else "Empresa quitada"), status_code=303)
