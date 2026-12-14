"""Directorio de asociados (decisión del usuario, 2026-12-14): los socios se encuentran entre ellos en la web.

- Solo lo ven socios activos con su cuenta (nunca visitantes ni cuentas que no son socias).
- Cada socio elige en Mi cuenta si aparece (`members.directorio.visible`, por defecto NO) y si muestra su correo
  y su LinkedIn. Sin su permiso no sale nada: ni nombre, ni foto, ni CV.
- Se muestra lo profesional: nombre, foto, título, centro de trabajo, ciudad, año de ingreso y su CV de la web.
  Nunca DNI, celular, fecha de nacimiento ni pagos.
"""
import re
import unicodedata
from datetime import datetime, timezone

from config.mongo_client import db

_CAMPOS = {"member_id": 1, "nombres": 1, "apellidos": 1, "titulo": 1, "centro_trabajo": 1, "ubicacion": 1,
           "fecha_ingreso": 1, "foto_at": 1, "emails": 1, "directorio": 1, "linkedin": 1}


def preferencias(ficha: dict | None) -> dict:
    d = (ficha or {}).get("directorio") or {}
    return {"visible": bool(d.get("visible")), "mostrar_correo": bool(d.get("mostrar_correo")),
            "mostrar_linkedin": bool(d.get("mostrar_linkedin"))}


def guardar(member_id: str, datos: dict, email: str) -> dict:
    pref = {"visible": bool(datos.get("visible")), "mostrar_correo": bool(datos.get("mostrar_correo")),
            "mostrar_linkedin": bool(datos.get("mostrar_linkedin")),
            "actualizado_at": datetime.now(timezone.utc), "actualizado_por": email}
    db.members.update_one({"member_id": member_id}, {"$set": {"directorio": pref}})
    return pref


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", t)).strip()


def _correo(m: dict, email_cuenta: str = "") -> str:
    habil = [e for e in m.get("emails") or [] if e.get("estado") == "habilitado"]
    return next((e["email"] for e in habil if e.get("principal")), habil[0]["email"] if habil else "")


def _tarjeta(m: dict, cv: dict) -> dict:
    pref = preferencias(m)
    linkedin = (cv.get("linkedin") or m.get("linkedin") or "") if pref["mostrar_linkedin"] else ""
    return {"member_id": m["member_id"],
            "nombre": f"{(m.get('nombres') or '').strip().title()} {(m.get('apellidos') or '').strip().title()}".strip(),
            "titulo": m.get("titulo") or "", "trabajo": m.get("centro_trabajo") or "", "ciudad": m.get("ubicacion") or "",
            "desde": str(m.get("fecha_ingreso") or "")[:4], "foto_at": m.get("foto_at"),
            "especialidades": cv.get("especialidades") or "", "resumen": cv.get("resumen") or "",
            "correo": _correo(m) if pref["mostrar_correo"] else "",
            "linkedin": linkedin if re.fullmatch(r"https://([a-z]{2,3}\.)?linkedin\.com/\S+", linkedin or "") else ""}


def _visibles(filtro: dict | None = None):
    return db.members.find({"estado": "activo", "directorio.visible": True, **(filtro or {})}, _CAMPOS)


def listar(q: str = "") -> list[dict]:
    """Socios visibles; `q` busca en nombre, centro de trabajo, título, ciudad y especialidades."""
    socios = list(_visibles())
    cvs = {c["member_id"]: c for c in db.cv.find({"member_id": {"$in": [m["member_id"] for m in socios]}},
                                                 {"member_id": 1, "especialidades": 1, "resumen": 1, "linkedin": 1})}
    palabras = _norm(q).split()
    res = []
    for m in socios:
        t = _tarjeta(m, cvs.get(m["member_id"]) or {})
        texto = _norm(" ".join((t["nombre"], t["titulo"], t["trabajo"], t["ciudad"], t["especialidades"])))
        if all(p in texto for p in palabras):
            res.append(t)
    return sorted(res, key=lambda t: _norm(t["nombre"]))


def perfil(member_id: str) -> dict | None:
    m = next(_visibles({"member_id": str(member_id or "")[:40]}), None)
    if not m:
        return None
    cv = db.cv.find_one({"member_id": m["member_id"]}) or {}
    return {**_tarjeta(m, cv), "cv": cv}


def es_visible(member_id: str) -> bool:
    return bool(db.members.find_one({"member_id": member_id, "estado": "activo", "directorio.visible": True}, {"_id": 1}))
