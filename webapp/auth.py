import os
import bcrypt
from datetime import datetime, timezone
from bson import ObjectId
from config.settings import DB_NAME, ADMIN_EMAIL, ADMIN_PASSWORD
from webapp.mongo_client import db as _db
users_col = _db.users

# Secciones de la plataforma (clave, etiqueta, ícono FA, grupo). Cada usuario tiene por sección un nivel:
# «ver» (solo mirar: el servidor rechaza todo lo que no sea GET) o «editar» (ver y modificar).
# En `users.permisos` se guarda "clave" (= editar, como siempre) o "clave:ver".
SECCIONES = [
    ("dashboard",        "Inicio",              "fa-house",            "General"),
    ("inbox",            "Cola de emails",      "fa-inbox",            "General"),
    ("members",          "Socios",              "fa-users",            "Personas"),
    ("publico",          "Público",             "fa-address-book",     "Personas"),
    ("postulantes",      "Postulantes",         "fa-user-clock",       "Personas"),
    ("empresas",         "Empresas",            "fa-building",         "Personas"),
    ("billing",          "Cobranzas y comprobantes", "fa-money-bill-wave", "Finanzas"),
    ("fraccionamientos", "Fraccionamientos",    "fa-calendar-days",    "Finanzas"),
    ("productos",        "Productos",           "fa-tags",             "Finanzas"),
    ("egresos",          "Egresos",             "fa-money-bill-transfer", "Finanzas"),
    ("bancos",           "Bancos y conciliación", "fa-building-columns", "Finanzas"),
    ("finanzas",         "Pedidos WordPress",   "fa-chart-line",       "Finanzas"),
    ("comunicaciones",   "Comunicaciones",      "fa-paper-plane",      "Comunicación"),
    ("eventos",          "Eventos y ponentes",  "fa-calendar-week",    "Comunicación"),
    ("marketing",        "Marketing",           "fa-bullhorn",         "Comunicación"),
    ("faqs",             "FAQs",                "fa-circle-question",  "Comunicación"),
    ("redes",            "Redes sociales",      "fa-share-nodes",      "Comunicación"),
    ("organizacion",     "IPIDET y consejo",    "fa-landmark",         "Gestión"),
    ("sitio",            "Sitio web y pagos web", "fa-globe",          "Gestión"),
    ("alianzas",         "Alianzas",            "fa-handshake",        "Gestión"),
    ("pendientes",       "Pendientes",          "fa-clipboard-list",   "Gestión"),
    ("configuracion",    "Configuración",       "fa-sliders",          "Gestión"),
]
ALL_SECTIONS = [s[0] for s in SECCIONES]
NIVELES = {"ver": "Ver", "editar": "Ver y editar"}

# Al separar secciones (2026-12-07) quien tenía la de la izquierda recibe también las de la derecha,
# para que nadie pierda acceso (migrate_permisos.py).
SEPARADAS_DE = {
    "members": ["publico"], "billing": ["empresas", "productos", "organizacion", "sitio", "configuracion"],
    "finanzas": ["egresos"], "comunicaciones": ["inbox"],
}

# Mapeo prefijo de ruta → clave de sección. Gana el primero que coincide. None = libre para quien tenga sesión.
# Toda ruta nueva con datos entra aquí, también las de /api (R13).
_PATH_MAP = [
    ("/members",          "members"),
    ("/api/members",      None),        # libre, pero la ruta da solo lo necesario para elegir a quien no ve Socios ni Cobranzas
    ("/postulantes",      "postulantes"),
    ("/publico",          "publico"),
    ("/api/publico/tags", None),        # solo nombres de etiquetas
    ("/api/publico",      "comunicaciones"),   # vista previa y envío a Público desde Comunicaciones
    ("/empresas",         "empresas"),
    ("/api/empresas",     "empresas"),
    ("/api/companies",    "billing"),   # autocompletar empresa al cobrar o facturar
    ("/productos",        "productos"),
    ("/sitio",            "sitio"),
    ("/organizacion",     "organizacion"),
    ("/egresos",          "egresos"),
    ("/bancos",           "bancos"),    # estados de cuenta y conciliación (webapp/bancos.py)
    ("/wc-orders",        "finanzas"),
    ("/sync-usuarios",    "finanzas"),
    ("/billing",          "billing"),
    ("/api/billing",      "billing"),
    ("/api/payments",     "billing"),
    ("/api/facturacion",  "billing"),
    ("/api/facturas-credito", "billing"),
    ("/api/sunat",        "billing"),
    ("/fraccionamientos", "fraccionamientos"),
    ("/api/fraccionamientos", "fraccionamientos"),
    ("/configuracion",    "configuracion"),
    ("/faqs",             "faqs"),
    ("/marketing",        "marketing"),
    ("/comunicaciones",   "comunicaciones"),
    ("/api/comunicaciones", "comunicaciones"),
    ("/api/plantillas",   "comunicaciones"),
    ("/api/email",        "comunicaciones"),
    ("/inbox",            "inbox"),
    ("/eventos",          "eventos"),
    ("/api/eventos",      "eventos"),
    ("/api/zoom",         "eventos"),
    ("/ponentes",         "eventos"),
    ("/pendientes",       "pendientes"),
    ("/api/ia-tareas",    "pendientes"),
    ("/redes",            "redes"),
    ("/alianzas",         "alianzas"),
    ("/admin",            "__admin__"),
]

def section_for_path(path: str, metodo: str = "GET") -> str | None:
    """Devuelve la sección que controla el acceso a esa ruta, o None si es libre."""
    # Ver comprobantes es libre; registrar, editar, emitir a SUNAT o anular es de Cobranzas.
    if metodo not in ("GET", "HEAD") and (path.startswith("/comprobantes") or path.startswith("/api/comprobantes")):
        return "billing"
    for prefix, section in _PATH_MAP:
        if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "?"):
            return section
    return None  # /, /comprobantes (ver), /api/buscar (filtra por permisos) → cualquier usuario con sesión


# ── Niveles, perfiles y acceso por cargo del consejo ─────────────────────────
# El consejo directivo cambia cada cierto tiempo: el acceso que da un cargo NUNCA se copia al usuario.
# Se calcula en cada visita según quién ocupa hoy el cargo (consejo_directivo + correo de su ficha de socio),
# así que al terminar un cargo ese acceso se va solo y su cuenta queda con sus permisos propios.

def leer_permisos(lista) -> dict:
    """["billing", "members:ver"] → {"billing": "editar", "members": "ver"} (solo secciones conocidas)."""
    res: dict = {}
    for p in lista or []:
        clave, _, nivel = str(p).partition(":")
        if clave in ALL_SECTIONS:
            nivel = "ver" if nivel == "ver" else "editar"
            if res.get(clave) != "editar":
                res[clave] = nivel
    return res


def escribir_permisos(niveles: dict) -> list[str]:
    return [k if niveles[k] == "editar" else f"{k}:ver" for k in ALL_SECTIONS if niveles.get(k) in NIVELES]


def _sumar(a: dict, b: dict) -> dict:
    """El nivel más alto de los dos para cada sección."""
    res = dict(a)
    for k, n in b.items():
        if res.get(k) != "editar":
            res[k] = n
    return res


_PERFILES = "perfiles_acceso"


def get_perfiles() -> list[dict]:
    """[{id, nombre, cargos: [..], permisos: {seccion: nivel}}] — se editan en Usuarios (solo administradores)."""
    doc = _db.config.find_one({"_id": _PERFILES}) or {}
    return [{"id": p.get("id"), "nombre": p.get("nombre") or "", "cargos": p.get("cargos") or [],
             "permisos": leer_permisos(p.get("permisos"))} for p in doc.get("valores") or [] if p.get("id")]


def set_perfiles(perfiles: list) -> list[dict]:
    import re
    limpio, vistos = [], set()
    for p in perfiles or []:
        if not isinstance(p, dict):
            continue
        nombre = str(p.get("nombre") or "").strip()[:60]
        if not nombre:
            continue
        pid = str(p.get("id") or "").strip() or re.sub(r"[^a-z0-9]+", "-", nombre.lower()).strip("-") or "perfil"
        base, n = pid, 2
        while pid in vistos:
            pid, n = f"{base}-{n}", n + 1
        vistos.add(pid)
        niveles = {k: v for k, v in (p.get("permisos") or {}).items() if k in ALL_SECTIONS and v in NIVELES}
        cargos = sorted({str(c).strip() for c in p.get("cargos") or [] if str(c).strip()})
        limpio.append({"id": pid, "nombre": nombre, "cargos": cargos, "permisos": escribir_permisos(niveles)})
    _db.config.replace_one({"_id": _PERFILES}, {"_id": _PERFILES, "valores": limpio}, upsert=True)
    invalidar_accesos()
    return get_perfiles()


def cargos_vigentes(email: str) -> list[dict]:
    """Cargos que la persona con este correo ocupa HOY en el consejo: [{cargo, member_id}].
    El correo debe estar en su ficha de socio y no estar inhabilitado."""
    email = (email or "").strip().lower()
    if not email:
        return []
    from webapp.organizacion import es_vigente
    socios = [m["member_id"] for m in _db.members.find(
        {"emails": {"$elemMatch": {"email": email, "estado": {"$ne": "inhabilitado"}}}}, {"member_id": 1})]
    if not socios:
        return []
    return [{"cargo": f.get("cargo") or "", "member_id": f.get("member_id")}
            for f in _db.consejo_directivo.find({"member_id": {"$in": socios}}) if es_vigente(f)]


_cache_accesos: dict = {}
_TTL_ACCESO = 60


def invalidar_accesos() -> None:
    _cache_accesos.clear()


def acceso(email: str) -> dict | None:
    """Lo que puede hacer hoy esta cuenta: {email, role, permisos: {seccion: nivel}, propios, por_cargo: [{cargo,
    perfil}]} o None si no existe o está desactivada. Se recalcula cada minuto (cambios de permisos o del consejo)."""
    import time
    email = (email or "").strip().lower()
    hit = _cache_accesos.get(email)
    if hit and time.time() - hit[0] < _TTL_ACCESO:
        return hit[1]
    u = users_col.find_one({"email": email, "active": {"$ne": False}}, {"role": 1, "permisos": 1}) if email else None
    if not u:
        res = None
    else:
        propios = leer_permisos(u.get("permisos"))
        por_cargo, total = [], dict(propios)
        if u.get("role") != "admin":
            perfiles = get_perfiles()
            for c in cargos_vigentes(email):
                for p in perfiles:
                    if c["cargo"].strip().lower() in {x.lower() for x in p["cargos"]}:
                        por_cargo.append({"cargo": c["cargo"], "perfil": p["nombre"]})
                        total = _sumar(total, p["permisos"])
        res = {"email": email, "role": u.get("role") or "viewer", "permisos": total, "propios": propios,
               "por_cargo": por_cargo}
    _cache_accesos[email] = (time.time(), res)
    return res


def nivel(email: str, seccion: str) -> str:
    """'editar', 'ver' o '' para esa sección. Un administrador edita todo."""
    a = acceso(email)
    if not a:
        return ""
    return "editar" if a["role"] == "admin" else a["permisos"].get(seccion, "")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def _serialize(doc: dict) -> dict:
    doc["_id"] = str(doc["_id"])
    doc.pop("password_hash", None)
    if isinstance(doc.get("created_at"), datetime):
        doc["created_at"] = doc["created_at"].isoformat()
    return doc


def get_user(email: str) -> dict | None:
    """Devuelve el usuario incluyendo password_hash (necesario para verificar en login)."""
    doc = users_col.find_one({"email": email.lower().strip(), "active": True})
    if not doc:
        return None
    d = dict(doc)
    d["_id"] = str(d["_id"])
    if isinstance(d.get("created_at"), datetime):
        d["created_at"] = d["created_at"].isoformat()
    return d


def list_users() -> list:
    return [_serialize(dict(d)) for d in users_col.find({}).sort("email", 1)]


def create_user(email: str, password: str, role: str = "viewer",
                permisos: list[str] | None = None) -> str:
    email = email.lower().strip()
    if permisos is None:
        permisos = ALL_SECTIONS if role == "viewer" else []
    existing = users_col.find_one({"email": email})
    if existing:
        users_col.update_one(
            {"email": email},
            {"$set": {"active": True, "password_hash": hash_password(password),
                      "role": role, "permisos": permisos}},
        )
        invalidar_accesos()
        return str(existing["_id"])
    invalidar_accesos()
    result = users_col.insert_one({
        "email": email,
        "password_hash": hash_password(password),
        "role": role,
        "permisos": permisos,
        "active": True,
        "created_at": datetime.now(timezone.utc),
    })
    return str(result.inserted_id)


def update_user_permisos(user_id: str, permisos: list[str]):
    users_col.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"permisos": permisos}},
    )
    invalidar_accesos()


def delete_user(user_id: str):
    users_col.delete_one({"_id": ObjectId(user_id)})
    invalidar_accesos()


def seed_admin():
    if users_col.count_documents({}) == 0 and ADMIN_EMAIL and ADMIN_PASSWORD:
        create_user(ADMIN_EMAIL, ADMIN_PASSWORD, role="admin")
