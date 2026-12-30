"""Quién ya ingresó a la página web y quién nunca, para el padrón, la ficha del socio y Comunicaciones.

Nada se copia a la ficha: se lee de `web_cuentas`, unida por los correos del socio (la misma llave con que la página web
lo reconoce). Una cuenta solo existe si la persona verificó su correo con el código, así que tener cuenta = ingresó.
«Última visita» = la visita más reciente con su sesión abierta (`cuentas.anotar_visita`) o, si no hay, su último ingreso."""
import re
from datetime import timedelta

from webapp.sitio.cuentas import cuentas_col

FILTROS = {"nunca": "Nunca ingresó", "ingreso": "Ya ingresó", "sin_completar": "Ingresó y no completó su cuenta"}


def _norm(email) -> str:
    return str(email or "").strip().lower()


def cuentas(correos: list[str] | None = None) -> dict[str, dict]:
    """{correo: cuenta} de quienes ingresaron (todas, o solo las de esos correos)."""
    q: dict = {"ultimo_ingreso": {"$ne": None}}
    if correos is not None:
        q["email"] = {"$in": [_norm(c) for c in correos if c]}
    return {_norm(c["email"]): c for c in cuentas_col.find(
        q, {"email": 1, "perfil_completo": 1, "ultimo_ingreso": 1, "ultima_visita": 1, "created_at": 1})}


def en_lima(fecha):
    """La base guarda las horas en UTC: una visita de las 8 p. m. en Lima saldría con la fecha del día siguiente."""
    return fecha - timedelta(hours=5) if hasattr(fecha, "hour") else fecha


def ultima(cuenta: dict):
    return en_lima(max((x for x in (cuenta.get("ultima_visita"), cuenta.get("ultimo_ingreso")) if x), default=None))


def de_socio(socio: dict, todas: dict[str, dict]) -> dict | None:
    """Lo que se sabe de sus ingresos, o None si nunca ingresó con ninguno de sus correos."""
    suyas = [todas[e] for e in {_norm(x.get("email")) for x in socio.get("emails") or []} if e in todas]
    if not suyas:
        return None
    return {"primera": en_lima(min((c["created_at"] for c in suyas if c.get("created_at")), default=None)),
            "ultima": max((u for u in map(ultima, suyas) if u), default=None),
            "completa": any(c.get("perfil_completo") for c in suyas)}


def cumple(socio: dict, filtro: str, todas: dict[str, dict]) -> bool:
    c = de_socio(socio, todas)
    return {"nunca": c is None, "ingreso": c is not None,
            "sin_completar": c is not None and not c["completa"]}.get(filtro, True)


def condicion(filtro: str) -> dict | None:
    """El mismo filtro como consulta sobre `members` (padrón paginado)."""
    if filtro not in FILTROS:
        return None
    todas = cuentas()

    def con(correos):
        # Los correos antiguos de la ficha pueden tener mayúsculas o espacios
        return {"emails": {"$elemMatch": {"email": {"$in": [re.compile(rf"^\s*{re.escape(c)}\s*$", re.I) for c in correos]}}}}
    if filtro == "nunca":
        return {"$nor": [con(todas)]}
    if filtro == "ingreso":
        return con(todas)
    return {"$and": [con(todas), {"$nor": [con([e for e, c in todas.items() if c.get("perfil_completo")])]}]}
