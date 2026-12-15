"""Directorio de asociados (decisión del usuario, 2026-12-14): los socios se encuentran entre ellos en la web.

- Solo lo ven socios activos con su cuenta (nunca visitantes ni cuentas que no son socias).
- Cada socio elige en Mi cuenta si aparece (`members.directorio.visible`, por defecto NO) y **qué se muestra, dato por
  dato** (`members.directorio.mostrar`, pedido del usuario: «cada uno debe poder elegir qué es lo que se quiere
  mostrar»). Su nombre siempre se ve si aparece; lo demás solo si lo marca. La búsqueda solo mira lo que muestra.
- Nunca DNI, fecha de nacimiento ni pagos. El celular y el correo solo si el socio los marca.
"""
import re
import unicodedata
from datetime import datetime, timezone

from config.mongo_client import db

# (clave, etiqueta en Mi cuenta, marcado por defecto al activar el directorio)
CAMPOS = (
    ("foto", "Mi foto de perfil", True),
    ("titulo", "Mi profesión", True),
    ("trabajo", "Mi centro de trabajo", True),
    ("ciudad", "Mi ciudad", True),
    ("desde", "Mi año de ingreso a IPIDET", True),
    ("especialidades", "Mis especialidades y mi resumen profesional", True),
    ("cv", "Mi CV (experiencia, grados, cursos, docencia y publicaciones)", True),
    ("correo", "Mi correo, para que me escriban", False),
    ("celular", "Mi celular", False),
    ("linkedin", "Mi LinkedIn", False),
)
_DEFECTO = {k: d for k, _, d in CAMPOS}
_CAMPOS_BD = {"member_id": 1, "nombres": 1, "apellidos": 1, "titulo": 1, "centro_trabajo": 1, "ubicacion": 1,
              "fecha_ingreso": 1, "foto_at": 1, "emails": 1, "directorio": 1, "linkedin": 1, "celular": 1}


def preferencias(ficha: dict | None) -> dict:
    """{visible, mostrar: {campo: bool}}. Las preferencias antiguas (mostrar_correo, mostrar_linkedin) se respetan."""
    d = (ficha or {}).get("directorio") or {}
    guardado = d.get("mostrar") or {}
    mostrar = {k: bool(guardado.get(k, _DEFECTO[k])) for k in _DEFECTO}
    if "mostrar" not in d:
        mostrar["correo"] = bool(d.get("mostrar_correo"))
        mostrar["linkedin"] = bool(d.get("mostrar_linkedin"))
    return {"visible": bool(d.get("visible")), "mostrar": mostrar}


def guardar(member_id: str, datos: dict, email: str) -> dict:
    pref = {"visible": bool(datos.get("visible")),
            "mostrar": {k: bool(datos.get(f"mostrar_{k}")) for k in _DEFECTO},
            "actualizado_at": datetime.now(timezone.utc), "actualizado_por": email}
    db.members.update_one({"member_id": member_id}, {"$set": {"directorio": pref}})   # reemplaza también las claves antiguas
    return pref


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", t)).strip()


def _correo(m: dict) -> str:
    habil = [e for e in m.get("emails") or [] if e.get("estado") == "habilitado"]
    return next((e["email"] for e in habil if e.get("principal")), habil[0]["email"] if habil else "")


def _tarjeta(m: dict, cv: dict) -> dict:
    ver = preferencias(m)["mostrar"]
    linkedin = (cv.get("linkedin") or m.get("linkedin") or "") if ver["linkedin"] else ""
    return {"member_id": m["member_id"],
            "nombre": f"{(m.get('nombres') or '').strip().title()} {(m.get('apellidos') or '').strip().title()}".strip(),
            "titulo": (m.get("titulo") or "") if ver["titulo"] else "",
            "trabajo": (m.get("centro_trabajo") or "") if ver["trabajo"] else "",
            "ciudad": (m.get("ubicacion") or "") if ver["ciudad"] else "",
            "desde": str(m.get("fecha_ingreso") or "")[:4] if ver["desde"] else "",
            "foto_at": m.get("foto_at") if ver["foto"] else None,
            "especialidades": (cv.get("especialidades") or "") if ver["especialidades"] else "",
            "resumen": (cv.get("resumen") or "") if ver["especialidades"] else "",
            "correo": _correo(m) if ver["correo"] else "",
            "celular": re.sub(r"[^0-9+ ]", "", m.get("celular") or "")[:20] if ver["celular"] else "",
            "linkedin": linkedin if re.fullmatch(r"https://([a-z]{2,3}\.)?linkedin\.com/\S+", linkedin or "") else "",
            "ver_cv": ver["cv"]}


def _visibles(filtro: dict | None = None):
    return db.members.find({"estado": "activo", "directorio.visible": True, **(filtro or {})}, _CAMPOS_BD)


def listar(q: str = "") -> list[dict]:
    """Socios visibles; `q` busca en el nombre y en lo que cada uno eligió mostrar (trabajo, profesión, ciudad…)."""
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


def perfil(member_id: str, propio: bool = False) -> dict | None:
    """El perfil de un socio visible. `propio`: el socio ve su vista previa aunque aún no aparezca."""
    filtro = {"member_id": str(member_id or "")[:40]}
    m = (db.members.find_one({**filtro, "estado": "activo"}, _CAMPOS_BD) if propio else next(_visibles(filtro), None))
    if not m:
        return None
    cv = db.cv.find_one({"member_id": m["member_id"]}) or {}
    t = _tarjeta(m, cv)
    return {**t, "cv": cv if t["ver_cv"] else {}, "visible": preferencias(m)["visible"]}


def es_visible(member_id: str, campo: str = "") -> bool:
    m = db.members.find_one({"member_id": member_id, "estado": "activo", "directorio.visible": True}, {"directorio": 1})
    return bool(m) and (not campo or preferencias(m)["mostrar"].get(campo, False))
