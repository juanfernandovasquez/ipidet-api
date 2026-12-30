"""Lo que hace en la página web la persona que asiste a un socio (webapp/asistentes.py; pedido del usuario, 2026-12-30).

Entra con SU correo y su cuenta. Para los temas del socio se arma `en_nombre_de`: una «persona» con el N.º del socio con la
que trabajan las mismas funciones que usa él (cuotas, inscripciones, comprobantes, constancia). Se calcula en cada visita
contra el padrón: si el socio la quita o deja de estar activo, pierde el acceso al instante.

Puede: ver y pagar cuotas, comprobantes, constancia, sus inscripciones a eventos. No puede: firmar como proponente, cambiar sus
datos, fraccionar una cuota, ni usar para ella el directorio, las grabaciones o el precio de asociado: esas rutas miran
`cuentas.persona`, que sigue siendo la de ella. No usar `en_nombre_de` en otra ruta sin decidirlo con el usuario.
"""
from config.mongo_client import db
from webapp import asistentes
from webapp.sitio import cuentas


def asistidos(p: dict | None) -> list[dict]:
    if not p or not p.get("registrada"):
        return []
    return [{"member_id": m["member_id"], "nombre": f"{m.get('nombres', '')} {m.get('apellidos', '')}".strip().title()}
            for m in asistentes.asistidos(p["email"])]


def en_nombre_de(p: dict | None, member_id: str) -> dict | None:
    """La persona del socio, para actuar por él, o None si hoy no es su asistente. `gestor` = quién lo hace de verdad."""
    if not p or not p.get("registrada") or member_id not in {m["member_id"] for m in asistentes.asistidos(p["email"])}:
        return None
    ficha = db.members.find_one({"member_id": member_id, "estado": "activo"}, {"emails": 1}) or {}
    correos = sorted((e for e in ficha.get("emails") or [] if e.get("estado") == "habilitado" and e.get("email")),
                     key=lambda e: not e.get("principal"))
    # A su nombre y con un correo que sea solo suyo: los avisos le llegan a él (con copia a ella si lo pidió)
    correo = next((e["email"].strip().lower() for e in correos
                   if (cuentas.socio_de(e["email"].strip()) or {}).get("member_id") == member_id), "")
    if not correo:
        return None
    cuenta = db.web_cuentas.find_one({"email": correo}) or {}
    q = cuentas.de_cuenta({"_id": f"asistente:{p['id']}:{member_id}", "email": correo, "perfil_completo": True,
                           "facturacion": cuenta.get("facturacion") or {}})
    return {**q, "gestor": {"email": p["email"], "nombre": p["nombre_completo"]}}


def quien(p: dict) -> str:
    """Quién hizo la acción, para el historial: la asistente si actúa por el socio."""
    return (p.get("gestor") or {}).get("email") or p["email"]
