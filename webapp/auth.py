import os
import re
import bcrypt
from datetime import datetime, timezone
from bson import ObjectId
from config.settings import DB_NAME, ADMIN_EMAIL, ADMIN_PASSWORD
from webapp.mongo_client import db as _db
users_col = _db.users

# Secciones de la plataforma (clave, etiqueta, ícono FA, grupo). Cada usuario tiene por sección un nivel:
# «ver» (solo mirar: el servidor rechaza todo lo que no sea GET) o «editar» (ver y modificar).
# En `users.permisos` se guarda "clave" (= editar, como siempre) o "clave:ver".
SECCIONES = [   # el grupo y el orden son los del menú (base.html)
    ("dashboard",        "Inicio",              "fa-house",            "General"),
    ("asistente",        "Preguntar a la IA (Inicio)", "fa-wand-magic-sparkles", "General"),
    ("inbox",            "Cola de emails",      "fa-inbox",            "General"),
    ("pendientes",       "Pendientes",          "fa-clipboard-list",   "General"),
    ("members",          "Socios",              "fa-users",            "Asociados"),
    ("postulantes",      "Postulantes",         "fa-user-clock",       "Asociados"),
    ("empresas",         "Empresas",            "fa-building",         "Asociados"),
    ("billing",          "Cobranzas y comprobantes", "fa-money-bill-wave", "Finanzas"),
    ("fraccionamientos", "Cobranzas: fraccionamientos", "fa-calendar-days", "Finanzas"),
    ("egresos",          "Egresos",             "fa-money-bill-transfer", "Finanzas"),
    ("bancos",           "Bancos y conciliación", "fa-building-columns", "Finanzas"),
    ("productos",        "Productos y cuotas",  "fa-tags",             "Finanzas"),
    ("eventos",          "Eventos y ponentes",  "fa-calendar-week",    "Eventos"),
    ("alianzas",         "Alianzas",            "fa-handshake",        "Eventos"),
    ("marketing",        "Marketing",           "fa-bullhorn",         "Difusión"),
    ("publico",          "Público",             "fa-address-book",     "Difusión"),
    ("comunicaciones",   "Comunicaciones",      "fa-paper-plane",      "Difusión"),
    ("sitio",            "Página web y pagos web", "fa-globe",         "Difusión"),
    ("redes",            "Redes sociales",      "fa-share-nodes",      "Difusión"),
    ("faqs",             "Preguntas frecuentes", "fa-circle-question", "Difusión"),
    ("organizacion",     "IPIDET y consejo",    "fa-landmark",         "Administración"),
    ("configuracion",    "Configuración",       "fa-sliders",          "Administración"),
    ("salud",            "Salud del ecosistema", "fa-heart-pulse",     "Administración"),
    ("finanzas",         "WordPress: pedidos y usuarios", "fa-box-archive", "En retiro"),
]
ALL_SECTIONS = [s[0] for s in SECCIONES]
NIVELES = {"ver": "Ver", "editar": "Ver y editar"}

# Acciones delicadas dentro de una sección (clave, sección, etiqueta). Se dan una por una y exigen además
# «Ver y editar» en su sección. Un administrador las tiene todas. Se guardan en `users.permisos` con su clave
# («billing.emitir»), junto a las secciones. Se revisan en la ruta con `puede_req()` y en la plantilla con `puede()`.
ACCIONES = [
    ("members.unir",              "members",        "Unir fichas duplicadas de socios"),
    ("members.baja",              "members",        "Dar de baja y reincorporar socios"),
    ("postulantes.convocatorias", "postulantes",    "Eliminar convocatorias sin postulaciones"),
    ("billing.emitir",            "billing",        "Emitir comprobantes a SUNAT"),
    ("billing.anular",            "billing",        "Anular comprobantes, hacer notas de crédito y dar de baja facturas"),
    ("billing.eliminar",          "billing",        "Eliminar registros anulados que nunca llegaron a SUNAT"),
    ("egresos.anular_pagado",     "egresos",        "Anular egresos ya pagados"),
    ("egresos.configuracion",     "egresos",        "Encender la aprobación del tesorero y elegir el cargo que aprueba"),
    ("bancos.eliminar",           "bancos",         "Eliminar estados de cuenta cargados"),
    ("comunicaciones.enviar",     "comunicaciones", "Enviar comunicaciones masivas (envíos, campañas y programados)"),
    ("sitio.pagos",               "sitio",          "Confirmar, observar o anular pagos de la página web"),
    ("sitio.contenido",           "sitio",          "Publicar la página web y cambiar sus ajustes, contenido y biblioteca"),
    ("sitio.cuentas_pago",        "sitio",          "Cambiar las cuentas bancarias de IPIDET"),
    ("configuracion.facturacion", "configuracion",  "Cambiar la facturación e IGV"),
]
ACCION_SECCION = {a[0]: a[1] for a in ACCIONES}
ACCION_ETIQUETA = {a[0]: a[2] for a in ACCIONES}

# Ver comprobantes (lista, PDF, Excel de contabilidad, registro de ventas): basta una de estas secciones.
# Registrar, editar, emitir o anular es siempre de Cobranzas.
SECCIONES_COMPROBANTES = ("billing", "fraccionamientos", "bancos")

# Al separar secciones (2026-12-07) quien tenía la de la izquierda recibe también las de la derecha,
# para que nadie pierda acceso (migrate_permisos.py).
SEPARADAS_DE = {
    "members": ["publico"], "billing": ["empresas", "productos", "organizacion", "sitio", "configuracion"],
    "finanzas": ["egresos"], "comunicaciones": ["inbox"],
}

# Mapeo prefijo de ruta → clave de sección (o tupla: basta una). Gana el primero que coincide.
# None = libre para quien tenga sesión (solo lo de esta lista). CERRADO POR DEFECTO: una ruta que no está aquí
# solo la usa un administrador (SIN_SECCION). El panel está en desarrollo: toda parte nueva (también /api) se
# agrega aquí, y si es una sección nueva, también a SECCIONES y al menú (R15). Usuarios avisa lo que falta.
SIN_SECCION = "__sin_seccion__"
_PATH_MAP = [
    ("/",                 None),        # Inicio: cada bloque se muestra según su sección
    ("/api/estado",       None),        # pulso de la página: contadores de las secciones que tiene y sus trabajos en curso
    ("/api/asistente",    None),        # preguntas a la IA: la ruta revisa quién puede (asistente.puede_usar) y no guarda datos del panel
    ("/mi-cuenta",        None),        # permisos propios y contraseña
    ("/api/buscar",       None),        # búsqueda global: devuelve solo los grupos de las secciones que tiene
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
    ("/api/sunat",        "billing"),
    ("/comprobantes",     SECCIONES_COMPROBANTES),
    ("/api/comprobantes", SECCIONES_COMPROBANTES),
    ("/fraccionamientos", "fraccionamientos"),
    ("/api/fraccionamientos", "fraccionamientos"),
    ("/salud",            "salud"),     # vínculos que faltan entre módulos (webapp/salud.py); cada uno, con su sección
    ("/configuracion",    "configuracion"),
    ("/faqs",             "faqs"),
    ("/marketing",        "marketing"),
    ("/comunicaciones",   "comunicaciones"),
    ("/api/comunicaciones", "comunicaciones"),
    ("/api/plantillas",   "comunicaciones"),
    ("/api/cobranza",     ("billing", "comunicaciones", "members", "fraccionamientos")),   # cartera y tablero de cobranza
    ("/api/email",        "comunicaciones"),
    ("/inbox",            "inbox"),
    ("/eventos",          "eventos"),
    ("/api/eventos",      "eventos"),
    ("/api/zoom",         "eventos"),
    ("/ponentes",         "eventos"),
    ("/pendientes",       "pendientes"),
    ("/api/ia-tareas",    "pendientes"),
    ("/ia-tareas",        "pendientes"),
    ("/redes",            "redes"),
    ("/alianzas",         "alianzas"),
    ("/admin",            "__admin__"),
]

def section_for_path(path: str, metodo: str = "GET") -> str | tuple | None:
    """La sección (o tupla de secciones: basta una) que controla esa ruta, o None si es libre."""
    # Ver comprobantes: Cobranzas, Fraccionamientos o Bancos; registrar, editar, emitir o anular: Cobranzas.
    if metodo not in ("GET", "HEAD") and (path.startswith("/comprobantes") or path.startswith("/api/comprobantes")):
        return "billing"
    for prefix, section in _PATH_MAP:
        if prefix == "/":
            if path == "/":
                return section
        elif path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "?"):
            return section
    return SIN_SECCION  # parte nueva sin asignar: solo administradores hasta que entre a _PATH_MAP


def nivel_en(permisos: dict, section) -> str:
    """El nivel más alto que dan esos permisos en la sección (o en alguna de la tupla): 'editar', 'ver' o ''."""
    secciones = section if isinstance(section, tuple) else (section,)
    niveles = {permisos.get(s) for s in secciones}
    return "editar" if "editar" in niveles else "ver" if "ver" in niveles else ""


def etiqueta_seccion(section) -> str:
    if section == SIN_SECCION:
        return "esta parte del panel (aún no tiene permisos asignados: por ahora solo la usa un administrador)"
    clave = section[0] if isinstance(section, tuple) else section
    return next((s[1] for s in SECCIONES if s[0] == clave), str(clave or ""))


def mapa_escritura(acc: dict | None) -> list:
    """Para el navegador: [[prefijo, puede_escribir], …] en el orden en que decide el servidor. Con esto la página
    desactiva los formularios que el servidor rechazaría. Un administrador no lo necesita (lista vacía)."""
    if not acc or acc["role"] == "admin":
        return []
    edita_cobranzas = acc["permisos"].get("billing") == "editar"
    res = [["/comprobantes", edita_cobranzas], ["/api/comprobantes", edita_cobranzas]]
    # Lo que no está en la lista (sin sección) solo lo guarda un administrador: ipidet.js lo trata como cerrado.
    return res + [[p, s is None or nivel_en(acc["permisos"], s) == "editar"]
                  for p, s in _PATH_MAP if p not in ("/comprobantes", "/api/comprobantes")]


def rutas_sin_seccion(app, publica) -> list[str]:
    """Rutas del panel que aún no tienen sección en _PATH_MAP (hoy solo las usa un administrador).
    `publica(ruta)` dice si la ruta es pública (login, web, webhooks). Se muestra en Usuarios."""
    faltan = set()
    for r in getattr(app, "routes", []):
        ruta, metodos = getattr(r, "path", ""), getattr(r, "methods", None)
        if not ruta or not metodos or publica(ruta):   # sin métodos = carpeta montada (estáticos)
            continue
        ejemplo = re.sub(r"\{[^}]+\}", "x", ruta)
        for m in metodos:
            if section_for_path(ejemplo, m) == SIN_SECCION:
                faltan.add(ruta)
    return sorted(faltan)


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


def leer_acciones(lista) -> set:
    """Las acciones delicadas de la lista (las demás entradas son secciones)."""
    return {str(p) for p in lista or [] if str(p) in ACCION_SECCION}


def escribir_permisos(niveles: dict, acciones=()) -> list[str]:
    """Secciones con su nivel y, después, las acciones cuya sección queda con «Ver y editar»."""
    res = [k if niveles[k] == "editar" else f"{k}:ver" for k in ALL_SECTIONS if niveles.get(k) in NIVELES]
    acciones = set(acciones or ())
    return res + [a for a, sec, _e in ACCIONES if a in acciones and niveles.get(sec) == "editar"]


def _sumar(a: dict, b: dict) -> dict:
    """El nivel más alto de los dos para cada sección."""
    res = dict(a)
    for k, n in b.items():
        if res.get(k) != "editar":
            res[k] = n
    return res


_PERFILES = "perfiles_acceso"


def get_perfiles() -> list[dict]:
    """[{id, nombre, permisos: {seccion: nivel}, acciones: [..]}] — plantillas para llenar los permisos de un usuario
    o de un cargo sin marcarlos uno por uno. Se editan en Usuarios (solo administradores)."""
    doc = _db.config.find_one({"_id": _PERFILES}) or {}
    return [{"id": p.get("id"), "nombre": p.get("nombre") or "",
             "permisos": leer_permisos(p.get("permisos")), "acciones": sorted(leer_acciones(p.get("permisos")))}
            for p in doc.get("valores") or [] if p.get("id")]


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
        limpio.append({"id": pid, "nombre": nombre, "permisos": escribir_permisos(niveles, p.get("acciones") or [])})
    _db.config.replace_one({"_id": _PERFILES}, {"_id": _PERFILES, "valores": limpio}, upsert=True)
    invalidar_accesos()
    return get_perfiles()


# ── Permisos por cargo del consejo (Usuarios → Cargos del consejo) ─────────
# {_id: "permisos_cargos", valores: {cargo en minúsculas: {cargo, permisos: [..]}}}. El cargo es el del catálogo
# `cargos_consejo`; varias plazas con el mismo nombre (Vocal) comparten permisos.
_PERMISOS_CARGOS = "permisos_cargos"


def _clave_cargo(cargo: str) -> str:
    return " ".join(str(cargo or "").split()).lower()


def get_permisos_cargos() -> dict:
    """{clave: {cargo, permisos: {seccion: nivel}, acciones: [..]}}."""
    doc = _db.config.find_one({"_id": _PERMISOS_CARGOS}) or {}
    return {k: {"cargo": v.get("cargo") or k, "permisos": leer_permisos(v.get("permisos")),
                "acciones": sorted(leer_acciones(v.get("permisos")))}
            for k, v in (doc.get("valores") or {}).items() if isinstance(v, dict)}


def set_permisos_cargo(cargo: str, niveles: dict, acciones=()) -> None:
    """Lo que ve quien ocupe hoy ese cargo. Sin ninguna sección, el cargo no da acceso (se borra la entrada)."""
    clave = _clave_cargo(cargo)
    if not clave:
        raise ValueError("Falta el cargo.")
    permisos = escribir_permisos({k: v for k, v in niveles.items() if k in ALL_SECTIONS and v in NIVELES}, acciones)
    if permisos:
        cambio = {"$set": {f"valores.{clave}": {"cargo": " ".join(str(cargo).split()), "permisos": permisos}}}
    else:
        cambio = {"$unset": {f"valores.{clave}": ""}}
    _db.config.update_one({"_id": _PERMISOS_CARGOS}, cambio, upsert=True)
    invalidar_accesos()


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


_ORDEN_NIVEL = {"": 0, "ver": 1, "editar": 2}


def repetidos_con_cargo(email: str, permisos_propios, por_cargo: dict | None = None) -> dict:
    """Permisos propios de la cuenta que su cargo de hoy ya le da (igual o más). Mientras ocupe el cargo no suman
    nada, pero al terminar su gestión los conservaría: Usuarios lo avisa en ámbar para dejarlos solo en el cargo.
    → {cargos: [..], secciones: {seccion: nivel propio}, acciones: [..]} (vacío si no hay repetidos).
    `por_cargo` = get_permisos_cargos() ya leído, para no repetir la consulta por cada cuenta."""
    cfg = get_permisos_cargos() if por_cargo is None else por_cargo
    cargos, niveles, acciones = [], {}, set()
    for c in cargos_vigentes(email):
        pc = cfg.get(_clave_cargo(c["cargo"]))
        if pc:
            cargos.append(c["cargo"])
            niveles = _sumar(niveles, pc["permisos"])
            acciones |= set(pc["acciones"])
    propios = leer_permisos(permisos_propios)
    acciones_propias = leer_acciones(permisos_propios)
    # Una sección queda si la cuenta tiene en ella una acción que el cargo no da (la acción necesita su sección).
    sostienen = {ACCION_SECCION[a] for a in acciones_propias - acciones}
    secciones = {k: n for k, n in propios.items()
                 if k not in sostienen and _ORDEN_NIVEL[niveles.get(k, "")] >= _ORDEN_NIVEL[n]}
    repetidas = sorted(acciones_propias & acciones)
    if not secciones and not repetidas:
        return {}
    return {"cargos": list(dict.fromkeys(cargos)), "secciones": secciones, "acciones": repetidas}


def quitar_repetidos_con_cargo(user_id: str) -> dict:
    """Quita de la cuenta lo que su cargo de hoy ya le da (se recalcula aquí, no se confía en el formulario).
    Devuelve lo que se quitó."""
    u = users_col.find_one({"_id": ObjectId(user_id)}, {"email": 1, "permisos": 1}) if ObjectId.is_valid(user_id) else None
    if not u:
        raise ValueError("No existe esa cuenta.")
    rep = repetidos_con_cargo(u["email"], u.get("permisos"))
    if not rep:
        return {}
    niveles = {k: n for k, n in leer_permisos(u.get("permisos")).items() if k not in rep["secciones"]}
    acciones = leer_acciones(u.get("permisos")) - set(rep["acciones"])
    update_user_permisos(user_id, escribir_permisos(niveles, acciones))
    return rep


_cache_accesos: dict = {}
_TTL_ACCESO = 60


def invalidar_accesos() -> None:
    _cache_accesos.clear()


def acceso(email: str) -> dict | None:
    """Lo que puede hacer hoy esta cuenta: {email, role, permisos: {seccion: nivel}, acciones: [..], propios,
    por_cargo: [{cargo}]} o None si no existe o está desactivada. Se recalcula cada minuto (cambios de
    permisos o del consejo)."""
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
        por_cargo, total, acciones = [], dict(propios), leer_acciones(u.get("permisos"))
        es_admin = u.get("role") == "admin"
        if not es_admin:
            por_cargo_cfg = get_permisos_cargos()
            cargos = cargos_vigentes(email)
            if cargos:   # el equipo directivo puede preguntarle a la IA; responde solo de las secciones que ve
                total.setdefault("asistente", "ver")
            for c in cargos:
                pc = por_cargo_cfg.get(_clave_cargo(c["cargo"]))
                if pc and c["cargo"] not in [x["cargo"] for x in por_cargo]:
                    por_cargo.append({"cargo": c["cargo"]})
                    total = _sumar(total, pc["permisos"])
                    acciones |= set(pc["acciones"])
        # Una acción solo vale con «Ver y editar» en su sección. Un administrador las tiene todas.
        acciones = (sorted(ACCION_SECCION) if es_admin
                    else sorted(a for a in acciones if total.get(ACCION_SECCION[a]) == "editar"))
        res = {"email": email, "role": u.get("role") or "viewer", "permisos": total, "propios": propios,
               "acciones": acciones, "por_cargo": por_cargo}
    _cache_accesos[email] = (time.time(), res)
    return res


async def acceso_sin_bloquear(email: str) -> dict | None:
    """`acceso` para el middleware: si hay que ir a la base, en un hilo, para no detener a los demás."""
    import time
    from starlette.concurrency import run_in_threadpool
    hit = _cache_accesos.get((email or "").strip().lower())
    return hit[1] if hit and time.time() - hit[0] < _TTL_ACCESO else await run_in_threadpool(acceso, email)


def nivel(email: str, seccion: str) -> str:
    """'editar', 'ver' o '' para esa sección. Un administrador edita todo."""
    a = acceso(email)
    if not a:
        return ""
    return "editar" if a["role"] == "admin" else a["permisos"].get(seccion, "")


def puede(email: str, accion: str) -> bool:
    """¿Puede hoy esta cuenta hacer esa acción delicada (ACCIONES)? Un administrador puede todas."""
    a = acceso(email)
    return bool(a and (a["role"] == "admin" or accion in a["acciones"]))


def puede_req(request, accion: str) -> bool:
    return puede(request.session.get("user_email", ""), accion)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str | None) -> bool:
    """Una cuenta sin contraseña entra solo con un código a su correo."""
    if not hashed or not password:
        return False
    return bcrypt.checkpw(password.encode(), hashed.encode())


def _serialize(doc: dict) -> dict:
    doc["_id"] = str(doc["_id"])
    doc["tiene_clave"] = bool(doc.pop("password_hash", None))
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


MIN_CLAVE = 10


def error_clave(password: str) -> str:
    """'' si sirve. Vacía también sirve: la cuenta entra solo con un código a su correo."""
    if password and len(password) < MIN_CLAVE:
        return f"La contraseña debe tener al menos {MIN_CLAVE} caracteres."
    return ""


def create_user(email: str, password: str = "", role: str = "viewer",
                permisos: list[str] | None = None) -> str:
    """Crea una cuenta nueva. Si el correo ya tiene cuenta → ValueError (se edita en la lista; antes se pisaban su
    contraseña y sus permisos sin avisar). Sin contraseña, entra solo con un código a su correo."""
    email = email.lower().strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("Escribe un correo válido.")
    if users_col.count_documents({"email": email}, limit=1):
        raise ValueError(f"{email} ya tiene una cuenta: edítala en la lista.")
    if error_clave(password):
        raise ValueError(error_clave(password))
    result = users_col.insert_one({
        "email": email,
        "password_hash": hash_password(password) if password else None,
        "role": "admin" if role == "admin" else "viewer",
        "permisos": permisos or [],
        "active": True,
        "created_at": datetime.now(timezone.utc),
    })
    invalidar_accesos()
    return str(result.inserted_id)


def _admins_activos(excepto: str = "") -> int:
    q: dict = {"role": "admin", "active": {"$ne": False}}
    if excepto:
        q["_id"] = {"$ne": ObjectId(excepto)}
    return users_col.count_documents(q)


def _cuenta(user_id: str) -> dict:
    u = users_col.find_one({"_id": ObjectId(user_id)}, {"role": 1, "email": 1}) if ObjectId.is_valid(user_id) else None
    if not u:
        raise ValueError("No existe esa cuenta.")
    return u


def set_role(user_id: str, role: str) -> None:
    """Cambia el rol. Nunca deja la plataforma sin un administrador activo."""
    u = _cuenta(user_id)
    role = "admin" if role == "admin" else "viewer"
    if u.get("role") == "admin" and role != "admin" and not _admins_activos(excepto=user_id):
        raise ValueError("Debe quedar al menos un administrador activo.")
    users_col.update_one({"_id": u["_id"]}, {"$set": {"role": role}})
    invalidar_accesos()


def set_active(user_id: str, activo: bool) -> None:
    """Desactivar no borra nada (se puede reactivar) y cierra su sesión en su siguiente clic."""
    u = _cuenta(user_id)
    if not activo and u.get("role") == "admin" and not _admins_activos(excepto=user_id):
        raise ValueError("Debe quedar al menos un administrador activo.")
    users_col.update_one({"_id": u["_id"]}, {"$set": {"active": bool(activo)}})
    invalidar_accesos()


def set_password(user_id: str, password: str) -> None:
    """Pone una contraseña nueva; vacía la quita (entra solo con un código a su correo)."""
    u = _cuenta(user_id)
    if error_clave(password):
        raise ValueError(error_clave(password))
    users_col.update_one({"_id": u["_id"]}, {"$set": {"password_hash": hash_password(password) if password else None,
                                                      "clave_cambiada_at": datetime.now(timezone.utc)}})


def registrar_ingreso(email: str, ip: str, metodo: str) -> None:
    """Último ingreso y los 20 más recientes (fecha, IP y si entró con contraseña o con código)."""
    ahora = datetime.now(timezone.utc)
    users_col.update_one({"email": (email or "").lower().strip()}, {
        "$set": {"ultimo_ingreso": ahora},
        "$push": {"ingresos": {"$each": [{"fecha": ahora, "ip": (ip or "")[:64], "metodo": metodo}], "$slice": -20}},
    })


def update_user_permisos(user_id: str, permisos: list[str]):
    users_col.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"permisos": permisos}},
    )
    invalidar_accesos()


def delete_user(user_id: str):
    u = _cuenta(user_id)
    if u.get("role") == "admin" and not _admins_activos(excepto=user_id):
        raise ValueError("Debe quedar al menos un administrador activo.")
    users_col.delete_one({"_id": u["_id"]})
    invalidar_accesos()


def seed_admin():
    if users_col.count_documents({}) == 0 and ADMIN_EMAIL and ADMIN_PASSWORD:
        try:
            create_user(ADMIN_EMAIL, ADMIN_PASSWORD, role="admin")
        except ValueError as e:
            print(f"[auth] No se creó el administrador inicial: {e}")
