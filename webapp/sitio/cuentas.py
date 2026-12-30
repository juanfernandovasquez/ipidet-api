"""Cuentas del sitio: sin contraseña, con un código de 6 dígitos al correo.

- La sesión es propia (cookie `ipidet_web`, colección `web_sesiones`) y NUNCA usa `session["user_email"]`:
  esa llave abre el panel del equipo.
- Socio = el correo está (no inhabilitado) en la ficha de un único socio con estado «activo». Se calcula
  en cada visita: si deja de estar activo o le quitan el correo, pierde el acceso completo al instante.
"""
import hashlib
import hmac
import re
import secrets
from datetime import timedelta, timezone

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from config.mongo_client import db
from config.settings import SECRET_KEY
from webapp.sitio import config

cuentas_col = db.web_cuentas
codigos_col = db.web_codigos
sesiones_col = db.web_sesiones
limites_col = db.web_limites

COOKIE = "ipidet_web"
DIAS_SESION = 30
MINUTOS_CODIGO = 10
MAX_INTENTOS = 5


def asegurar_indices() -> None:
    for col, clave, opciones in (
        (cuentas_col, "email", {"unique": True}),
        (cuentas_col, "created_at", {}),
        (cuentas_col, "documento.numero", {"sparse": True}),
        (sesiones_col, "token", {"unique": True}),
        (sesiones_col, "cuenta_id", {}),
        (sesiones_col, "expira", {"expireAfterSeconds": 0}),
        (codigos_col, "expira", {"expireAfterSeconds": 0}),
        (limites_col, "expira", {"expireAfterSeconds": 0}),
    ):
        try:
            col.create_index(clave, **opciones)
        except Exception as e:  # noqa: BLE001
            print(f"[sitio] Aviso: no se pudo crear el índice {col.name}.{clave}: {e}")


def _hash(*partes: str) -> str:
    return hmac.new(SECRET_KEY.encode(), "|".join(partes).encode(), hashlib.sha256).hexdigest()


def permitido(clave: str, maximo: int, segundos: int) -> bool:
    """Límite por ventana fija, en la base para que no se reinicie con cada despliegue."""
    ahora = config.ahora()
    ventana = int(ahora.timestamp()) // segundos
    _id = f"{_hash('limite', clave)}:{segundos}:{ventana}"
    cambio = {"$inc": {"n": 1}, "$setOnInsert": {"expira": ahora + timedelta(seconds=segundos)}}
    try:
        doc = limites_col.find_one_and_update({"_id": _id}, cambio, upsert=True, return_document=True)
    except DuplicateKeyError:
        doc = limites_col.find_one_and_update({"_id": _id}, cambio, return_document=True)
    return (doc or {}).get("n", 0) <= maximo


# ── Código de ingreso ─────────────────────────────────────────────────────────

def _hash_codigo(reto: str, codigo: str, proposito: str) -> str:
    return _hash(reto, codigo) if proposito == "web" else _hash(reto, codigo, proposito)


def crear_codigo(email: str, proposito: str = "web") -> tuple[str, str]:
    """(reto, código). El código no se guarda: solo su HMAC. `proposito`: «web» (Mi cuenta) o «panel» (panel de
    administración): un código sirve solo para lo que se pidió, así uno de la web nunca abre el panel."""
    reto, codigo = secrets.token_urlsafe(24), f"{secrets.randbelow(1_000_000):06d}"
    doc = {"_id": reto, "email": email, "hash": _hash_codigo(reto, codigo, proposito), "intentos": 0,
           "expira": config.ahora() + timedelta(minutes=MINUTOS_CODIGO)}
    if proposito != "web":
        doc["proposito"] = proposito
    codigos_col.insert_one(doc)
    return reto, codigo


def verificar_codigo(reto: str, codigo: str, proposito: str = "web") -> str | None:
    """Correo verificado, o None. Cada intento cuenta antes de comparar y el código sirve una vez."""
    doc = codigos_col.find_one_and_update(
        {"_id": str(reto or ""), "intentos": {"$lt": MAX_INTENTOS}, "expira": {"$gt": config.ahora()},
         "proposito": proposito if proposito != "web" else {"$exists": False}},
        {"$inc": {"intentos": 1}})
    if not doc or not hmac.compare_digest(doc["hash"], _hash_codigo(doc["_id"], str(codigo or ""), proposito)):
        return None
    if not codigos_col.delete_one({"_id": doc["_id"]}).deleted_count:
        return None
    return doc["email"]


def cuenta_de_email(email: str) -> dict:
    """La cuenta del correo ya verificado; la crea si no existe (perfil por completar)."""
    ahora = config.ahora()
    filtro = {"email": email}
    cambio = {"$set": {"ultimo_ingreso": ahora},
              "$setOnInsert": {"nombre": "", "apellido": "", "celular": "", "empresa": "", "ciudad": "",
                               "perfil_completo": False, "acepta_avisos": False, "bloqueada": False,
                               "created_at": ahora}}
    try:
        return cuentas_col.find_one_and_update(filtro, cambio, upsert=True, return_document=True)
    except DuplicateKeyError:
        return cuentas_col.find_one_and_update(filtro, cambio, return_document=True)


# ── Sesión ────────────────────────────────────────────────────────────────────

def abrir_sesion(cuenta_id) -> str:
    token = secrets.token_urlsafe(32)
    sesiones_col.insert_one({"token": _hash("sesion", token), "cuenta_id": str(cuenta_id),
                             "expira": config.ahora() + timedelta(days=DIAS_SESION)})
    return token


def cerrar_sesion(token: str) -> None:
    if token:
        sesiones_col.delete_one({"token": _hash("sesion", token)})


def cerrar_todas(cuenta_id: str) -> None:
    sesiones_col.delete_many({"cuenta_id": str(cuenta_id)})


# ── Quién es ──────────────────────────────────────────────────────────────────

def socio_de(email: str) -> dict | None:
    """El socio activo dueño del correo. Con el mismo correo en dos fichas activas no se adivina: None."""
    fichas = activas_con(email)
    return fichas[0] if len(fichas) == 1 else None


def activas_con(email: str) -> list[dict]:
    if not email:
        return []
    return list(db.members.find(
        {"estado": "activo",
         "emails": {"$elemMatch": {"email": {"$regex": rf"^\s*{re.escape(email)}\s*$", "$options": "i"},
                                   "estado": {"$ne": "inhabilitado"},
                                   # Lo que llegó por el portal de WordPress no prueba identidad.
                                   "origen": {"$ne": "portal"}}}},
        {"member_id": 1, "apellidos": 1, "nombres": 1, "titulo": 1, "tipo_socio": 1, "dni": 1, "foto_at": 1,
         "centro_trabajo": 1, "celular": 1, "ubicacion": 1, "emails": 1, "fecha_ingreso": 1,
         "sexo": 1, "fecha_nacimiento": 1, "linkedin": 1},
    ).limit(3))


def en_varias_fichas(correos: list[str]) -> list[str]:
    """De esos correos, los que están en más de una ficha activa (misma regla que `activas_con`, en una consulta)."""
    correos = [c for c in correos if c]
    if not correos:
        return []
    veces: dict[str, int] = {}
    for m in db.members.find({"estado": "activo", "emails": {"$elemMatch": {
            "email": {"$in": [re.compile(rf"^\s*{re.escape(c)}\s*$", re.I) for c in correos]},
            "estado": {"$ne": "inhabilitado"}, "origen": {"$ne": "portal"}}}}, {"emails": 1}):
        for suyo in {(e.get("email") or "").strip().lower() for e in m.get("emails") or []
                     if e.get("estado") != "inhabilitado" and e.get("origen") != "portal"}:
            veces[suyo] = veces.get(suyo, 0) + 1
    return [c for c in correos if veces.get(c.strip().lower(), 0) > 1]


def persona(request) -> dict | None:
    """Quien visita, o None. Es lo único que deciden los permisos del sitio."""
    if hasattr(request.state, "persona"):
        return request.state.persona
    request.state.persona = _persona(request.cookies.get(COOKIE) or "")
    return request.state.persona


def anotar_visita(cuenta: dict) -> None:
    """Última visita con la sesión abierta (que dura 30 días sin pedir código). Como máximo una escritura cada 6 horas."""
    ahora, previa = config.ahora(), cuenta.get("ultima_visita")
    if not previa or ahora - previa.replace(tzinfo=timezone.utc) > timedelta(hours=6):
        cuentas_col.update_one({"_id": cuenta["_id"]}, {"$set": {"ultima_visita": ahora}})


def _persona(token: str) -> dict | None:
    if not token or len(token) > 100:
        return None
    ses = sesiones_col.find_one({"token": _hash("sesion", token)})
    if not ses:
        return None
    if ses["expira"].replace(tzinfo=timezone.utc) <= config.ahora() or not ObjectId.is_valid(ses["cuenta_id"]):
        return None
    cuenta = cuentas_col.find_one({"_id": ObjectId(ses["cuenta_id"])})
    if not cuenta or cuenta.get("bloqueada"):
        return None
    anotar_visita(cuenta)
    return de_cuenta(cuenta)


def validar_facturacion(cuenta_id: str, datos: dict, socio: bool = False) -> dict:
    """El tipo de comprobante que prefiere y sus datos de SUNAT (RUC y razón social), sin guardar.
    Una factura exige un RUC válido; la boleta usa el nombre y el DNI de la persona. Lo que el formulario no manda
    (los campos del comprobante no elegido) se conserva como estaba."""
    from webapp.sitio.ordenes import Invalido, ruc_valido
    from webapp.web_publica import dato_persona
    previa = (db.web_cuentas.find_one({"_id": ObjectId(cuenta_id)}, {"facturacion": 1}) or {}).get("facturacion") or {}
    datos = {**previa, **datos}
    tipo = "factura" if datos.get("tipo") == "factura" else "boleta"
    f = {"tipo": tipo, "ruc": re.sub(r"\D", "", str(datos.get("ruc") or ""))[:11],
         "razon_social": dato_persona(datos.get("razon_social"), 160), "direccion": ""}
    if not socio:
        f["dni"] = re.sub(r"\D", "", str(datos.get("dni") or ""))[:8]
        if f["dni"] and len(f["dni"]) != 8:
            raise Invalido("El DNI debe tener 8 dígitos.")
    if f["ruc"] and not ruc_valido(f["ruc"]):
        raise Invalido("Revisa el RUC: debe tener 11 dígitos y ser uno válido de SUNAT.")
    if tipo == "factura" and not (f["ruc"] and f["razon_social"]):
        raise Invalido("Para la factura escribe el RUC y la razón social.")
    if f["ruc"]:   # la dirección fiscal no se le pide a la persona
        from webapp import consulta_documento
        f["direccion"] = consulta_documento.direccion_de_ruc(f["ruc"])
    return f


def guardar_facturacion(cuenta_id: str, validada: dict) -> None:
    db.web_cuentas.update_one({"_id": ObjectId(cuenta_id)}, {"$set": {"facturacion": validada, "updated_at": config.ahora()}})


def _documento(cuenta: dict, ficha: dict) -> dict:
    """Su documento, una sola vez: en un socio manda el DNI de su ficha. {} en las cuentas anteriores a pedirlo."""
    doc, dni = cuenta.get("documento") or {}, str((ficha or {}).get("dni") or "").strip()
    if re.fullmatch(r"[0-9]{8}", dni) and doc.get("numero") != dni:
        return {"tipo": "dni", "numero": dni, "verificado": False}
    return doc


def de_cuenta(cuenta: dict) -> dict:
    socio = socio_de(cuenta["email"])
    nombre, apellido = cuenta.get("nombre") or "", cuenta.get("apellido") or ""
    if socio and not (nombre or apellido):
        nombre, apellido = (socio.get("nombres") or "").title(), (socio.get("apellidos") or "").title()
    # Un socio tiene sus datos en su ficha del padrón: se leen de ahí (una sola fuente, sincronizada con el panel).
    ficha = socio if socio and cuenta.get("perfil_completo") else {}
    if ficha:
        nombre, apellido = (ficha.get("nombres") or nombre).strip(), (ficha.get("apellidos") or apellido).strip().title()
    return {
        "id": str(cuenta["_id"]),
        "email": cuenta["email"],
        "nombre": nombre, "apellido": apellido,
        "nombre_completo": f"{nombre} {apellido}".strip() or cuenta["email"],
        "celular": (ficha.get("celular") if ficha else cuenta.get("celular")) or "",
        "empresa": (ficha.get("centro_trabajo") if ficha else cuenta.get("empresa")) or "",
        "ciudad": (ficha.get("ubicacion") if ficha else cuenta.get("ciudad")) or "",
        "acepta_avisos": bool(cuenta.get("acepta_avisos")),
        "registrada": bool(cuenta.get("perfil_completo")),
        # Socio completo solo con el perfil terminado (aceptó términos y privacidad).
        "socio": socio if cuenta.get("perfil_completo") else None,
        "socio_detectado": socio,
        "member_id": socio["member_id"] if socio and cuenta.get("perfil_completo") else None,
        # Datos para sus comprobantes (SUNAT): se proponen al pagar. Del socio, el DNI sale de su ficha.
        "facturacion": cuenta.get("facturacion") or {},
        "documento": _documento(cuenta, ficha),
    }
