"""Asistente de un socio (pedido del usuario, 2026-12-30: «quiere que todos sus temas los vea con su asistente y que la
mantenga en copia a ella»).

- `members.asistente` {nombre, email, copia, acceso, origen: panel|web, usuario, desde}: una persona por socio. Una misma
  persona puede asistir a varios socios. NO es un correo del socio: nunca va en `members.emails` (con ese correo la página
  web la tomaría por el socio, con todos sus beneficios).
- `copia`: va en copia de lo que se le escribe al socio. Lo pone `mailer` en un solo lugar (`copias_de`), así ningún envío
  nuevo se olvida. Lo que no debe copiarse (el código de ingreso, una prueba) sale con `copia_asistente=False`.
- `acceso`: entra a la página web con SU correo y gestiona los temas del socio en /web/asistente (`sitio/asistente.py`).
- Todo se decide en el momento, contra el padrón: solo cuenta para un socio activo.
"""
import logging
import re
from datetime import datetime, timezone

from config.mongo_client import db

logger = logging.getLogger(__name__)
_EMAIL = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+")
CAMPOS = ("nombre", "email", "copia", "acceso")


def _limpio(email) -> str:
    return re.sub(r"[\s\u200b-\u200f\u2060\ufeff]", "", str(email or "")).lower()[:120]


def validar(member_id: str, nombre, email, copia: bool, acceso: bool) -> dict | None:
    """Los datos listos para guardar, o None si se quita (sin nombre ni correo). ValueError con el motivo."""
    nombre, email = " ".join(re.sub(r"[<>]", "", str(nombre or "")).split())[:120], _limpio(email)
    if not nombre and not email:
        return None
    if not nombre:
        raise ValueError("Escribe el nombre de la persona que asiste.")
    if not _EMAIL.fullmatch(email):
        raise ValueError("Revisa el correo de la persona que asiste.")
    if not copia and not acceso:
        raise ValueError("Elige si recibe las copias, si entra a la página web o ambas.")
    m = db.members.find_one({"member_id": member_id}, {"emails": 1, "estado": 1})
    if not m or m.get("estado") != "activo":
        raise ValueError("Solo un asociado activo puede tener asistente.")
    if any(_limpio(e.get("email")) == email for e in m.get("emails") or []):
        raise ValueError("Ese correo figura entre los correos del asociado: con él, la página web la toma por el asociado. "
                         "Quítalo primero de sus correos.")
    return {"nombre": nombre, "email": email, "copia": bool(copia), "acceso": bool(acceso)}


def guardar(member_id: str, datos: dict | None, usuario: str, origen: str = "panel") -> bool:
    """Guarda lo que devolvió `validar` (None = quitar). True si cambió algo; queda en los comentarios de la ficha."""
    from webapp import db as pdb
    m = db.members.find_one({"member_id": member_id}, {"asistente": 1}) or {}
    previo = m.get("asistente") or {}
    if datos is None:
        if not previo:
            return False
        db.members.update_one({"member_id": member_id}, {"$unset": {"asistente": ""}})
        texto = f"Se quitó a su asistente: {previo.get('nombre', '')} ({previo.get('email', '')})."
    else:
        if all(previo.get(k) == datos[k] for k in CAMPOS):
            return False
        mismo = previo.get("email") == datos["email"]
        nuevo = {**(previo if mismo else {}), **datos, "usuario": usuario, "origen": origen,
                 "desde": previo.get("desde") if mismo and previo.get("desde") else datetime.now(timezone.utc)}
        db.members.update_one({"member_id": member_id}, {"$set": {"asistente": nuevo}})
        puede = " y ".join(t for t, si in (("recibe copia de los correos", datos["copia"]),
                                           ("gestiona sus temas en la página web", datos["acceso"])) if si)
        texto = f"Asistente: {datos['nombre']} ({datos['email']}); {puede}."
    pdb.add_comentario(member_id, texto + (" Lo indicó desde la página web." if origen == "web" else ""), usuario)
    return True


def asistidos(email: str) -> list[dict]:
    """Socios activos cuyos temas gestiona ese correo en la página web."""
    email = _limpio(email)
    if not email:
        return []
    return list(db.members.find({"asistente.email": email, "asistente.acceso": True, "estado": "activo"},
                                {"member_id": 1, "apellidos": 1, "nombres": 1}).sort("apellidos", 1).limit(50))


def de_quien(email: str) -> list[dict]:
    """Socios activos de los que ese correo es asistente, con cualquiera de los dos permisos (para la cola)."""
    email = _limpio(email)
    return list(db.members.find({"asistente.email": email, "estado": "activo"},
                                {"member_id": 1, "apellidos": 1, "nombres": 1, "asistente": 1}).limit(50)) if email else []


def copias_de(correos: list[str]) -> dict[str, list[str]]:
    """{correo del socio: [correo de su asistente]} de los que piden copia. Un correo que está en dos fichas activas no
    se copia: no se sabe de cuál de los dos es. Pocas consultas para toda la lista; si algo falla, el correo sale igual."""
    buscados = {_limpio(c) for c in correos or [] if c}
    if not buscados:
        return {}
    try:
        con_copia = list(db.members.find({"asistente.copia": True, "estado": "activo"}, {"emails.email": 1, "asistente": 1}))
        res: dict[str, list[str]] = {}
        for m in con_copia:
            a = m["asistente"]
            if a.get("rebotado") or not a.get("email"):
                continue
            for c in {_limpio(e.get("email")) for e in m.get("emails") or []} & buscados:
                if c != a["email"]:
                    res.setdefault(c, []).append(a["email"])
        if not res:
            return {}
        veces: dict[str, int] = {}
        for m in db.members.find({"estado": "activo", "emails.email": {"$in": [re.compile(rf"^\s*{re.escape(c)}\s*$", re.I) for c in res]}},
                                 {"emails.email": 1}):
            for c in {_limpio(e.get("email")) for e in m.get("emails") or []}:
                veces[c] = veces.get(c, 0) + 1
        return {c: v for c, v in res.items() if veces.get(c) == 1}
    except Exception:  # noqa: BLE001 — la copia es un extra: nunca impide el envío
        logger.exception("No se pudieron leer las copias a asistentes")
        return {}


def sumar_copias(para, cc: list[str] | None, copias: dict[str, list[str]] | None = None) -> list[str] | None:
    """El CC de un envío con las asistentes de sus destinatarios, sin repetir a nadie."""
    para = [para] if isinstance(para, str) else list(para or [])
    copias = copias_de(para) if copias is None else copias
    res, vistos = list(cc or []), {_limpio(x) for x in [*para, *(cc or [])]}
    for p in para:
        for c in copias.get(_limpio(p), []):
            if c not in vistos:
                res.append(c)
                vistos.add(c)
    return res or None


def marcar_rebote(email: str) -> int:
    """Su correo rebotó: deja de ir en copia y la ficha lo avisa. Al corregirlo se guarda uno nuevo, sin la marca."""
    return db.members.update_many({"asistente.email": _limpio(email)}, {"$set": {"asistente.rebotado": True}}).modified_count
