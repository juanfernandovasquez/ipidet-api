"""Admisión en línea: solicitud con CV y firmas digitales de los proponentes (decisión del usuario, 2026-12-14).

Todo se junta en la página web y se gestiona en el panel. No se suben ni se guardan documentos (decisión del
usuario, 2026-12-14: «no pretendemos guardar estos documentos en la plataforma»).

- **Un solo formulario** (`/web/postulacion`): datos personales y profesión (`postulantes.web.solicitud`) más el CV
  (colección `cv`, uno por persona, también para socios: `titular` = «member:<id>» o «publico:<prospecto_id>»).
  Sin campos repetidos: el centro de trabajo es la experiencia marcada «actual»; otros títulos y membresías son
  filas del CV. Profesión y universidad salen de catálogos editables (`profesiones_admision`, `universidades`,
  R10) con «Otra». El tipo de asociado (sede) lo decide el equipo en el panel, no el postulante.
- **Enviar** congela la solicitud con una copia del CV (`cv_enviado`) y su `huella` (SHA-256): lo que firman los
  proponentes. Si falta algo, el servidor devuelve todos los campos que faltan a la vez (`ErroresEnvio`).
- **El nombre es el de su DNI** (`nombre_segun_dni`, 2026-12-25): al enviar, nombres y apellidos quedan como en el DNI,
  antes de calcular la huella, y de ahí pasan a su cuenta y a su ficha de Público. Si el DNI es de otra persona no se
  envía, y nunca se le dice de quién es: la página no debe servir para averiguar nombres.
- **Firmas** (`postulantes.proponentes`): el postulante (o el equipo) invita a un asociado del padrón y él firma
  desde Mi cuenta. Solo firma quien hoy puede avalar (`puede_avalar`: activo, antigüedad mínima y, si se exige,
  sin deuda de años anteriores; reglas en `config.admision_web`). Cada firma guarda fecha, IP, correo de la cuenta
  y la huella de lo que se firmó. Si la solicitud cambia, una firma de la versión anterior deja de contar.
- **Requisitos** (`sincronizar`): solicitud, CV y firmas se marcan solos con usuario «web». Lo que marcó una
  persona del equipo no se toca. El título lo confirma el equipo: queda «a medias» con lo declarado.
"""
import hashlib
import json
import re
import secrets
import unicodedata
from datetime import date, datetime, timezone

from bson import ObjectId

from config import catalogos
from config.mongo_client import db
from webapp.sitio import config

cv_col = db.cv
postulantes_col = db.postulantes

USUARIO = "web"
MAX_FILAS = 15
OTRA = "Otra"
TIPOS_DOCUMENTO = {"dni": "DNI", "ce": "Carné de extranjería", "pasaporte": "Pasaporte"}
GRADOS = ("Maestría", "Doctorado", "Segunda especialidad", "Especialización", "Diplomado", "Membresía", "Otro")
ESTADOS_FIRMA = {"invitado": "Esperando su firma", "firmado": "Firmó", "rechazado": "No puede firmar",
                 "retirado": "Invitación retirada"}
DECLARACION = ("Conozco a {nombre} y, como asociado de IPIDET, presento y respaldo su solicitud de admisión "
               "al Instituto Peruano de Investigación y Desarrollo Tributario.")

_REGLAS_DEFECTO = {"antiguedad_minima": 5, "exigir_al_dia": True, "firmas_necesarias": 2, "max_invitaciones": 5}

# Solicitud: (clave, etiqueta, largo, obligatorio, tipo). Tipos: texto, fecha, anio, tel, documento, profesion, universidad.
SOLICITUD = (
    ("Datos personales", (
        ("nombres", "Nombres", 80, True, "texto"), ("apellidos", "Apellidos", 80, True, "texto"),
        ("tipo_documento", "Tipo de documento", 12, True, "documento"), ("numero_documento", "Número de documento", 12, True, "texto"),
        ("fecha_nacimiento", "Fecha de nacimiento", 10, True, "fecha"), ("lugar_nacimiento", "Lugar de nacimiento", 80, False, "texto"),
        ("celular", "Celular", 20, True, "tel"), ("domicilio", "Domicilio", 160, False, "texto"),
        ("distrito", "Distrito", 60, False, "texto"))),
    ("Profesión", (
        ("profesion", "Profesión", 80, True, "profesion"), ("universidad", "Universidad donde obtuviste tu título", 140, True, "universidad"),
        ("anio_titulo", "Año en que obtuviste tu título", 4, True, "anio"), ("colegio", "Colegio profesional", 120, False, "texto"),
        ("registro", "N.º de colegiatura", 20, False, "texto"))),
)
CAMPOS_SOLICITUD = {c[0]: c for _, campos in SOLICITUD for c in campos}
# Lo que ve el asociado que firma: datos profesionales; nunca documento, domicilio, celular ni nacimiento.
PRIVADOS = {"tipo_documento", "numero_documento", "domicilio", "distrito", "celular", "fecha_nacimiento", "lugar_nacimiento"}

# Secciones del CV: (clave, título, [(campo, etiqueta, largo)]).
CV_SECCIONES = (
    ("experiencia", "Experiencia", (("cargo", "Cargo", 120), ("organizacion", "Empresa o institución", 140),
                                    ("desde", "Desde (año)", 4), ("hasta", "Hasta (año o «actual»)", 6),
                                    ("descripcion", "Qué haces o hiciste", 400))),
    ("formacion", "Otros grados, títulos y membresías", (("grado", "Tipo", 40), ("titulo", "Nombre del grado o institución", 160),
                                                          ("institucion", "Universidad o entidad", 140), ("anio", "Año", 4))),
    ("cursos", "Cursos, seminarios y congresos", (("nombre", "Nombre", 160), ("institucion", "Organiza", 140),
                                                  ("anio", "Año", 4))),
    ("docencia", "Docencia", (("curso", "Curso o asignatura", 140), ("institucion", "Universidad o centro", 140),
                              ("desde", "Desde (año)", 4))),
    ("publicaciones", "Publicaciones y reconocimientos", (("titulo", "Título", 200), ("medio", "Revista, libro o medio", 140),
                                                          ("anio", "Año", 4))),
)
AYUDA_CV = {
    "experiencia": "Empieza por tu trabajo actual: en «Hasta» escribe «actual». Así sabemos dónde trabajas hoy.",
    "formacion": "Maestrías, doctorados, diplomados, otras carreras o membresías (colegios, asociaciones). Una fila por cada uno.",
}


class Invalido(ValueError):
    """Error que se le puede mostrar a la persona."""


class ErroresEnvio(Invalido):
    """Faltan datos para enviar: {campo: mensaje}, todos a la vez para marcarlos en rojo."""

    def __init__(self, campos: dict):
        super().__init__("Te falta completar lo que está marcado en rojo.")
        self.campos = campos


def asegurar_indices() -> None:
    for col, claves, opciones in (
        (cv_col, "titular", {"unique": True}),
        (postulantes_col, "proponentes.member_id", {"sparse": True}),
        (postulantes_col, "proponentes.id", {"sparse": True}),
    ):
        try:
            col.create_index(claves, **opciones)
        except Exception as e:  # noqa: BLE001
            print(f"[admision] Aviso: no se pudo crear el índice {col.name}.{claves}: {e}")


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _texto(v, n: int) -> str:
    from webapp.web_publica import dato_persona
    return dato_persona(v, n)


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]", " ", t)


def opciones() -> dict:
    """Desplegables de la solicitud (R10: se editan en Configuración)."""
    return {"profesion": catalogos.get_catalogo("profesiones_admision"),
            "universidad": catalogos.get_catalogo("universidades"), "documento": TIPOS_DOCUMENTO}


# ── Reglas (R10: se editan en Postulantes → Convocatorias) ───────────────────

def reglas() -> dict:
    doc = db.config.find_one({"_id": "admision_web"}) or {}
    return {**_REGLAS_DEFECTO, **{k: doc[k] for k in _REGLAS_DEFECTO if k in doc}}


def guardar_reglas(datos: dict) -> dict:
    try:
        r = {"antiguedad_minima": max(0, min(50, int(datos.get("antiguedad_minima") or 0))),
             "exigir_al_dia": bool(datos.get("exigir_al_dia")),
             "firmas_necesarias": max(1, min(5, int(datos.get("firmas_necesarias") or 2))),
             "max_invitaciones": max(1, min(20, int(datos.get("max_invitaciones") or 5)))}
    except (TypeError, ValueError):
        raise Invalido("Revisa los números de las reglas.")
    r["max_invitaciones"] = max(r["max_invitaciones"], r["firmas_necesarias"])
    db.config.update_one({"_id": "admision_web"}, {"$set": r}, upsert=True)
    return r


def texto_reglas(r: dict | None = None) -> str:
    r = r or reglas()
    partes = ["asociado activo"]
    if r["antiguedad_minima"]:
        partes.append(f"con al menos {r['antiguedad_minima']} años en IPIDET")
    if r["exigir_al_dia"]:
        partes.append("sin deudas de años anteriores")
    return ", ".join(partes)


# ── Quién puede avalar (padrón y pagos) ───────────────────────────────────────

def _anios_desde(fecha) -> float | None:
    if not fecha:
        return None
    try:
        d = fecha.date() if isinstance(fecha, datetime) else date.fromisoformat(str(fecha)[:10])
    except ValueError:
        return None
    return (date.fromisoformat(config.hoy()) - d).days / 365.25


def _deudas_anteriores(member_ids: list[str]) -> set[str]:
    """Socios con saldo en un período anterior al de trabajo (una sola consulta)."""
    from webapp import variables_correo
    actual = catalogos.get_periodo_actual()
    con_deuda, cache = set(), {}
    for p in db.payments.find({"member_id": {"$in": member_ids}, "periodo": {"$lt": actual}}):
        if variables_correo.saldo_de_pago(p, cache) > 0:
            con_deuda.add(p["member_id"])
    return con_deuda


def puede_avalar(member_id: str) -> tuple[bool, str]:
    """(sí/no, motivo). Se pregunta al invitar y otra vez al firmar: el padrón manda."""
    m = db.members.find_one({"member_id": member_id}, {"estado": 1, "fecha_ingreso": 1})
    if not m or m.get("estado") != "activo":
        return False, "no figura como asociado activo"
    r = reglas()
    anios = _anios_desde(m.get("fecha_ingreso"))
    if r["antiguedad_minima"]:
        if anios is None:
            return False, "su fecha de ingreso no está registrada en el padrón"
        if anios < r["antiguedad_minima"]:
            return False, f"aún no cumple {r['antiguedad_minima']} años como asociado"
    if r["exigir_al_dia"] and _deudas_anteriores([member_id]):
        return False, "tiene cuotas de años anteriores por pagar"
    return True, ""


def _nombre_socio(m: dict) -> str:
    return f"{(m.get('nombres') or '').strip().title()} {(m.get('apellidos') or '').strip().title()}".strip()


def buscar_avales(q: str, excluir: set[str] | None = None, limite: int = 6) -> list[dict]:
    """Asociados que hoy pueden firmar y cuyo nombre contiene todas las palabras buscadas (al menos dos).
    Solo devuelve nombre y año de ingreso: nunca correo, DNI ni estado de pagos."""
    palabras = [p for p in _norm(q).split() if len(p) >= 3]
    if len(palabras) < 2:
        return []
    r = reglas()
    excluir = excluir or set()
    candidatos = []
    for m in db.members.find({"estado": "activo"}, {"member_id": 1, "nombres": 1, "apellidos": 1, "fecha_ingreso": 1}):
        if m["member_id"] in excluir:
            continue
        texto = _norm(f"{m.get('nombres', '')} {m.get('apellidos', '')}")
        if all(re.search(rf"\b{re.escape(p)}", texto) for p in palabras):
            anios = _anios_desde(m.get("fecha_ingreso"))
            if r["antiguedad_minima"] and (anios is None or anios < r["antiguedad_minima"]):
                continue
            candidatos.append(m)
        if len(candidatos) > 20:
            break
    if r["exigir_al_dia"] and candidatos:
        deuda = _deudas_anteriores([m["member_id"] for m in candidatos])
        candidatos = [m for m in candidatos if m["member_id"] not in deuda]
    return [{"member_id": m["member_id"], "nombre": _nombre_socio(m),
             "desde": str(m.get("fecha_ingreso") or "")[:4]} for m in candidatos[:limite]]


# ── CV ────────────────────────────────────────────────────────────────────────

def titular_de(persona: dict) -> str:
    """De quién es el CV: el socio por su ficha; el resto por su ficha de Público (la crea si falta)."""
    if persona.get("member_id"):
        return f"member:{persona['member_id']}"
    from webapp.web_publica import _ficha_publico
    pid = _ficha_publico(persona["email"], {k: persona.get(k) or "" for k in ("nombre", "apellido", "celular", "empresa", "ciudad")},
                         "web-cuenta", "Cuenta de la web")
    return f"publico:{pid}"


def cv_de(titular: str) -> dict:
    doc = cv_col.find_one({"titular": titular}) or {}
    return {"resumen": doc.get("resumen", ""), "especialidades": doc.get("especialidades", ""),
            "linkedin": doc.get("linkedin", ""),
            **{k: doc.get(k) or [] for k, _, _ in CV_SECCIONES},
            "updated_at": doc.get("updated_at")}


def cv_completo(cv: dict) -> bool:
    return bool(cv.get("experiencia"))


def trabajo_actual(cv: dict) -> dict:
    """El centro de trabajo de la solicitud = la experiencia «actual» (o la más reciente)."""
    filas = cv.get("experiencia") or []
    actual = next((f for f in filas if (f.get("hasta") or "").strip().lower() == "actual"), None)
    if not actual and filas:
        actual = max(filas, key=lambda f: (f.get("hasta") or f.get("desde") or ""))
    return {"cargo": (actual or {}).get("cargo", ""), "organizacion": (actual or {}).get("organizacion", "")}


def _filas(datos: dict, seccion: str, campos) -> list[dict]:
    """Filas «seccion__N__campo» del formulario (una casilla por parte, nunca «a | b»)."""
    por_n: dict[int, dict] = {}
    patron = re.compile(rf"^{seccion}__(\d+)__(\w+)$")
    largos = {c: n for c, _, n in campos}
    for k, v in datos.items():
        m = patron.match(str(k))
        if m and m.group(2) in largos and int(m.group(1)) < 100:
            por_n.setdefault(int(m.group(1)), {})[m.group(2)] = _texto(v, largos[m.group(2)])
    filas = []
    titulo = dict((k, t) for k, t, _ in CV_SECCIONES)[seccion]
    for n in sorted(por_n):
        f = {c: por_n[n].get(c, "") for c in largos}
        if any(v for c, v in f.items() if c != "grado"):
            for c in ("anio", "desde"):
                if f.get(c) and not re.fullmatch(r"(19|20)\d\d", f[c]):
                    raise Invalido(f"Revisa el año en «{titulo}»: usa cuatro cifras (por ejemplo 2019).")
            if f.get("hasta") and not re.fullmatch(r"(19|20)\d\d|actual", f["hasta"].lower()):
                raise Invalido("En «Hasta» escribe un año (por ejemplo 2022) o «actual».")
            if f.get("hasta", "").lower() == "actual":
                f["hasta"] = "actual"
            filas.append(f)
    if len(filas) > MAX_FILAS:
        raise Invalido(f"Hasta {MAX_FILAS} filas por sección.")
    return filas


def validar_cv(datos: dict) -> dict:
    """El CV del formulario, revisado y sin guardar. Invalido con un mensaje para la persona."""
    linkedin = str(datos.get("linkedin") or "").strip()[:300]
    if linkedin and not re.fullmatch(r"https://([a-z]{2,3}\.)?linkedin\.com/in/[\w\-%]+/?", linkedin):
        raise Invalido("El LinkedIn debe ser el enlace de tu perfil (https://www.linkedin.com/in/…).")
    return {"resumen": _texto(datos.get("resumen"), 1200), "especialidades": _texto(datos.get("especialidades"), 200),
            "linkedin": linkedin, **{k: _filas(datos, k, campos) for k, _, campos in CV_SECCIONES}}


def guardar_cv(titular: str, datos: dict, email: str) -> dict:
    doc = {**validar_cv(datos), "email": email, "updated_at": _ahora()}
    tipo, _, ident = titular.partition(":")
    doc["member_id" if tipo == "member" else "prospecto_id"] = ident
    cv_col.update_one({"titular": titular}, {"$set": doc, "$setOnInsert": {"created_at": _ahora()}}, upsert=True)
    return doc


# ── Postulación del visitante ────────────────────────────────────────────────

def postulacion_de(persona: dict) -> dict | None:
    """La postulación abierta de quien entra (por su ficha de Público), o None."""
    from webapp import db as pdb
    ficha = pdb.ficha_publico_de(persona["email"], {"_id": 1})
    if not ficha:
        return None
    return postulantes_col.find_one({"prospecto_id": str(ficha["_id"]),
                                     "etapa": {"$in": list(catalogos.ETAPAS_POSTULANTE_ABIERTAS)}})


def _web(pos: dict) -> dict:
    return pos.get("web") or {}


def enviada(pos: dict) -> bool:
    return _web(pos).get("estado") == "enviada"


def propuesta(pos: dict | None, persona: dict) -> dict:
    """Lo guardado y, en lo vacío, lo que ya sabemos de su cuenta (Mis datos) y de su ficha en Público."""
    sol = dict((_web(pos).get("solicitud") or {}) if pos else {})
    from webapp import db as pdb
    ficha = pdb.ficha_publico_de(persona["email"], {"dni": 1, "celular": 1, "ciudad": 1}) or {}
    if not (pos and enviada(pos)):
        sol.update(_de_la_cuenta(persona))
    for clave, valor in (("nombres", persona.get("nombre")), ("apellidos", persona.get("apellido")),
                         ("celular", persona.get("celular") or ficha.get("celular")),
                         ("numero_documento", (persona.get("documento") or {}).get("numero") or ficha.get("dni") or (persona.get("facturacion") or {}).get("dni"))):
        if valor and not sol.get(clave):
            sol[clave] = valor
    if sol.get("numero_documento") and not sol.get("tipo_documento"):
        sol["tipo_documento"] = "dni"
    return sol


def _de_la_cuenta(persona: dict | None) -> dict:
    """Lo que ya dijo al crear su cuenta no se vuelve a escribir: su documento y, si se comprobó, su nombre. Un DNI
    que no se pudo comprobar sigue editable: al enviar se consulta otra vez."""
    doc = (persona or {}).get("documento") or {}
    if not doc or (doc["tipo"] == "dni" and not doc.get("verificado")):
        return {}
    fijo = {"tipo_documento": doc["tipo"], "numero_documento": doc["numero"]}
    if doc.get("verificado"):
        fijo.update(nombres=persona["nombre"], apellidos=persona["apellido"])
    return fijo


def _lista_con_otra(valor: str, otra: str, catalogo: list[str], largo: int) -> str:
    valor = str(valor or "").strip()
    if valor == OTRA:
        return _texto(otra, largo)
    return valor if valor in catalogo else _texto(valor, largo)


def guardar_solicitud(pos: dict, datos: dict, persona: dict | None = None) -> dict:
    if enviada(pos):
        raise Invalido("Tu solicitud ya fue enviada. Si necesitas corregir algo, escríbenos.")
    op = opciones()
    sol = {}
    for clave, _, largo, _, tipo in CAMPOS_SOLICITUD.values():
        v = datos.get(clave)
        if tipo == "documento":
            v = v if v in TIPOS_DOCUMENTO else ""
        elif clave == "numero_documento":
            v = re.sub(r"[^0-9A-Za-z]", "", str(v or "")).upper()[:largo]
        elif tipo == "fecha":
            v = str(v or "").strip()
            if v and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                raise Invalido("Revisa la fecha de nacimiento.")
        elif tipo == "anio":
            v = re.sub(r"\D", "", str(v or ""))[:4]
        elif tipo in ("profesion", "universidad"):
            v = _lista_con_otra(v, datos.get(f"{clave}_otra"), op[tipo], largo)
        else:
            v = _texto(v, largo)
        sol[clave] = v
    sol.update(_de_la_cuenta(persona))
    postulantes_col.update_one({"_id": pos["_id"]}, {"$set": {
        "web.solicitud": sol, "web.estado": _web(pos).get("estado") or "borrador", "web.actualizada_at": _ahora(),
        "updated_at": _ahora()}})
    return sol


def errores_envio(sol: dict, cv: dict) -> dict:
    """Todo lo que falta para enviar, por campo (el formulario lo marca en rojo)."""
    e = {}
    for clave, etq, _, obligatorio, _ in CAMPOS_SOLICITUD.values():
        if obligatorio and not sol.get(clave):
            e[clave] = f"Falta: {etq.lower()}."
    doc, num = sol.get("tipo_documento"), sol.get("numero_documento") or ""
    if num and doc == "dni" and not re.fullmatch(r"\d{8}", num):
        e["numero_documento"] = "El DNI tiene 8 dígitos."
    elif num and doc in ("ce", "pasaporte") and not re.fullmatch(r"[0-9A-Z]{6,12}", num):
        e["numero_documento"] = "Revisa el número: entre 6 y 12 letras o números."
    if sol.get("fecha_nacimiento"):
        f = date.fromisoformat(sol["fecha_nacimiento"])
        edad = (date.fromisoformat(config.hoy()) - f).days / 365.25
        if not 18 <= edad <= 100:
            e["fecha_nacimiento"] = "Revisa la fecha de nacimiento."
    if sol.get("anio_titulo") and not (1950 <= int(sol["anio_titulo"]) <= int(config.hoy()[:4])):
        e["anio_titulo"] = "Revisa el año: cuatro cifras, por ejemplo 2015."
    if not cv.get("experiencia"):
        e["experiencia"] = "Agrega al menos tu trabajo actual."
    return e


def _huella(sol: dict, cv: dict) -> str:
    base = {"solicitud": sol, "cv": {k: cv.get(k) or [] for k, _, _ in CV_SECCIONES} | {"resumen": cv.get("resumen", "")}}
    return hashlib.sha256(json.dumps(base, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def nombre_segun_dni(sol: dict, quien: str) -> tuple[dict, str]:
    """(solicitud con el nombre oficial, "si" | "no"). «no» = documento distinto del DNI o servicio sin respuesta: se
    envía igual y el equipo lo comprueba. `quien` = id de la cuenta, para el tope de consultas."""
    from webapp import consulta_documento
    from webapp.sitio import cuentas
    if sol.get("tipo_documento") != "dni":
        return sol, "no"
    if not cuentas.permitido(f"dni-solicitud:{quien}", 8, 86400):
        raise Invalido("Intentaste enviar tu solicitud muchas veces hoy. Tu avance está guardado: escríbenos y te ayudamos.")
    if not cuentas.permitido("dni-web", 100, 86400):
        return sol, "no"
    of = consulta_documento.persona_de_dni(sol["numero_documento"])
    if of.get("error"):
        return sol, "no"
    if consulta_documento.comparar(f"{sol['nombres']} {sol['apellidos']}", of) == "otro":
        raise ErroresEnvio({"numero_documento": "Este DNI no corresponde a los nombres y apellidos que escribiste. "
                                                "Revisa el número y escribe tu nombre como figura en tu DNI."})
    return {**sol, "nombres": of["nombres"].title(), "apellidos": of["apellidos"].title()}, "si"


def enviar_solicitud(pos: dict, titular: str, quien: str = "", verificado_antes: bool = False) -> dict:
    pos = postulantes_col.find_one({"_id": pos["_id"]})
    cv = cv_de(titular)
    sol = _web(pos).get("solicitud") or {}
    errores = errores_envio(sol, cv)
    if errores:
        raise ErroresEnvio(errores)
    sol, verificado = (sol, "si") if verificado_antes else nombre_segun_dni(sol, quien or titular)
    copia = {k: cv.get(k) or [] for k, _, _ in CV_SECCIONES} | {"resumen": cv.get("resumen", ""),
                                                                  "especialidades": cv.get("especialidades", ""),
                                                                  "linkedin": cv.get("linkedin", "")}
    huella = _huella(sol, copia)
    postulantes_col.update_one({"_id": pos["_id"]}, {
        "$set": {"web.estado": "enviada", "web.enviada_at": _ahora(), "web.huella": huella, "web.cv_enviado": copia,
                 "web.titular": titular, "web.solicitud": sol, "web.nombre_verificado": verificado, "updated_at": _ahora()},
        "$push": {"historial": _hist("solicitud web", "Envió su solicitud desde la web")}})
    # Una sola identidad: su ficha de Público (de ahí salen su comprobante y su alta) dice lo mismo que la solicitud.
    if ObjectId.is_valid(pos.get("prospecto_id") or ""):
        ficha = {"nombre": sol["nombres"], "apellido": sol["apellidos"]}
        if sol.get("tipo_documento") == "dni":
            ficha["dni"] = sol["numero_documento"]
        db.publico.update_one({"_id": ObjectId(pos["prospecto_id"])}, {"$set": ficha})
    pos = postulantes_col.find_one({"_id": pos["_id"]})
    sincronizar(pos)
    return pos


def reabrir_solicitud(postulante_id: str, motivo: str, usuario: str) -> dict:
    """El equipo la devuelve para corregir. Las firmas siguen, pero solo cuentan si el contenido vuelve a ser el mismo."""
    pos = postulantes_col.find_one({"_id": ObjectId(postulante_id)})
    if not pos or not enviada(pos):
        raise Invalido("La solicitud no está enviada.")
    motivo = (motivo or "").strip()[:500]
    if not motivo:
        raise Invalido("Escribe qué debe corregir.")
    postulantes_col.update_one({"_id": pos["_id"]}, {
        "$set": {"web.estado": "borrador", "web.observacion": motivo, "updated_at": _ahora()},
        "$push": {"historial": _hist("solicitud web", f"Devuelta para corregir: {motivo}", usuario)}})
    return postulantes_col.find_one({"_id": pos["_id"]})


def _hist(accion: str, detalle: str, usuario: str = USUARIO) -> dict:
    return {"fecha": _ahora(), "accion": accion, "usuario": usuario, "detalle": detalle[:500]}


# ── Proponentes y firmas ──────────────────────────────────────────────────────

def nombre_postulante(pos: dict) -> str:
    sol = _web(pos).get("solicitud") or {}
    if sol.get("nombres"):
        return f"{sol['nombres']} {sol.get('apellidos', '')}".strip()
    p = db.publico.find_one({"_id": ObjectId(pos["prospecto_id"])}, {"nombre": 1, "apellido": 1}) \
        if ObjectId.is_valid(pos.get("prospecto_id", "")) else None
    return f"{(p or {}).get('nombre', '')} {(p or {}).get('apellido', '')}".strip() or "Postulante"


def firmas_validas(pos: dict) -> list[dict]:
    huella = _web(pos).get("huella")
    return [f for f in pos.get("proponentes") or []
            if f.get("estado") == "firmado" and huella and (f.get("firma") or {}).get("huella") == huella]


def invitar(pos: dict, member_id: str, por: str, usuario: str) -> dict:
    """Invita a un asociado a firmar. `por` = postulante | equipo. Devuelve la invitación (para avisarle)."""
    if pos.get("etapa") not in catalogos.ETAPAS_POSTULANTE_ABIERTAS:
        raise Invalido("La postulación está cerrada.")
    if not enviada(pos):
        raise Invalido("Primero envía tu solicitud: es lo que firmarán tus proponentes.")
    r = reglas()
    props = pos.get("proponentes") or []
    if any(f["member_id"] == member_id and f["estado"] in ("invitado", "firmado") for f in props):
        raise Invalido("Ya invitaste a esta persona.")
    activas = [f for f in props if f["estado"] in ("invitado", "firmado")]
    if len(activas) >= r["firmas_necesarias"] + 1:
        raise Invalido("Ya tienes suficientes invitaciones en curso. Espera sus respuestas o retira alguna.")
    if por == "postulante" and sum(1 for f in props if f.get("por") == "postulante") >= r["max_invitaciones"]:
        raise Invalido("Llegaste al máximo de invitaciones. Escríbenos y te ayudamos con tus proponentes.")
    m = db.members.find_one({"member_id": member_id}, {"member_id": 1, "nombres": 1, "apellidos": 1, "emails": 1})
    if not m:
        raise Invalido("Asociado no encontrado.")
    ok, motivo = puede_avalar(member_id)
    if not ok:
        raise Invalido(f"Esta persona no puede firmar: {motivo}.")
    inv = {"id": secrets.token_urlsafe(12), "member_id": member_id, "nombre": _nombre_socio(m), "estado": "invitado",
           "por": por, "invitado_por": usuario, "invitado_at": _ahora(), "respondido_at": None, "firma": None, "motivo": ""}
    postulantes_col.update_one({"_id": pos["_id"]}, {
        "$push": {"proponentes": inv, "historial": _hist("proponente", f"Invitó a {inv['nombre']} a firmar", usuario)},
        "$set": {"updated_at": _ahora()}})
    return inv


def retirar(pos: dict, inv_id: str, usuario: str) -> None:
    inv = next((f for f in pos.get("proponentes") or [] if f["id"] == inv_id), None)
    if not inv or inv["estado"] != "invitado":
        raise Invalido("Solo se retira una invitación que aún no tiene respuesta.")
    postulantes_col.update_one({"_id": pos["_id"], "proponentes.id": inv_id}, {
        "$set": {"proponentes.$.estado": "retirado", "proponentes.$.respondido_at": _ahora(), "updated_at": _ahora()},
        "$push": {"historial": _hist("proponente", f"Retiró la invitación a {inv['nombre']}", usuario)}})


def invitacion(inv_id: str) -> tuple[dict, dict] | tuple[None, None]:
    pos = postulantes_col.find_one({"proponentes.id": str(inv_id or "")[:40]})
    if not pos:
        return None, None
    return pos, next(f for f in pos["proponentes"] if f["id"] == inv_id)


def responder(inv_id: str, persona: dict, firma: bool, motivo: str, ip: str, declara: bool) -> tuple[dict, dict]:
    """El asociado invitado firma o declina desde Mi cuenta. Se vuelve a validar todo contra el padrón."""
    pos, inv = invitacion(inv_id)
    if not inv or inv["member_id"] != persona.get("member_id"):
        raise Invalido("Esta invitación no es para tu cuenta.")
    if inv["estado"] != "invitado":
        raise Invalido("Esta invitación ya fue respondida o retirada.")
    if pos.get("etapa") not in catalogos.ETAPAS_POSTULANTE_ABIERTAS:
        raise Invalido("La postulación ya está cerrada.")
    cambios = {"proponentes.$.respondido_at": _ahora()}
    if firma:
        if not enviada(pos):
            raise Invalido("La solicitud se está corrigiendo. Te avisaremos cuando esté lista para firmar.")
        if not declara:
            raise Invalido("Marca la declaración para firmar.")
        ok, por_que = puede_avalar(inv["member_id"])
        if not ok:
            raise Invalido(f"Según el padrón aún no puedes firmar como proponente: {por_que}. Escríbenos si es un error.")
        nombre = nombre_postulante(pos)
        cambios.update({"proponentes.$.estado": "firmado", "proponentes.$.firma": {
            "fecha": _ahora(), "ip": ip[:60], "cuenta": persona["email"], "huella": _web(pos)["huella"],
            "declaracion": DECLARACION.format(nombre=nombre)}})
        detalle = f"{inv['nombre']} firmó como proponente"
    else:
        cambios.update({"proponentes.$.estado": "rechazado", "proponentes.$.motivo": _texto(motivo, 300)})
        detalle = f"{inv['nombre']} no puede firmar" + (f": {_texto(motivo, 300)}" if motivo else "")
    postulantes_col.update_one({"_id": pos["_id"], "proponentes.id": inv_id},
                               {"$set": {**cambios, "updated_at": _ahora()},
                                "$push": {"historial": _hist("proponente", detalle, persona["email"])}})
    pos = postulantes_col.find_one({"_id": pos["_id"]})
    sincronizar(pos)
    return pos, next(f for f in pos["proponentes"] if f["id"] == inv_id)


def pedir_ayuda(pos: dict) -> None:
    postulantes_col.update_one({"_id": pos["_id"]}, {
        "$set": {"web.pide_proponentes": True, "web.pide_proponentes_at": _ahora(), "updated_at": _ahora()},
        "$push": {"historial": _hist("proponente", "Pidió a IPIDET ayuda para conseguir proponentes")}})


def de_socio(member_id: str) -> dict:
    """Para Mi cuenta del asociado: lo que le piden firmar y a quiénes avaló (con en qué va cada uno)."""
    pendientes, avalados = [], []
    for pos in postulantes_col.find({"proponentes.member_id": member_id}):
        sol = _web(pos).get("solicitud") or {}
        trabajo = trabajo_actual(_web(pos).get("cv_enviado") or {})
        for f in pos.get("proponentes") or []:
            if f["member_id"] != member_id:
                continue
            fila = {"inv": f["id"], "postulante": nombre_postulante(pos), "estado": f["estado"],
                    "invitado_at": f.get("invitado_at"), "respondido_at": f.get("respondido_at"),
                    "etapa": pos.get("etapa"),
                    "etapa_texto": catalogos.ETAPAS_POSTULANTE.get(pos.get("etapa"), (pos.get("etapa", ""),))[0],
                    "profesion": sol.get("profesion", ""), "trabajo": trabajo["organizacion"],
                    "abierta": pos.get("etapa") in catalogos.ETAPAS_POSTULANTE_ABIERTAS,
                    "lista": enviada(pos)}
            if f["estado"] == "invitado" and fila["abierta"]:
                pendientes.append(fila)
            elif f["estado"] in ("firmado", "rechazado"):
                avalados.append(fila)
    avalados.sort(key=lambda x: x["respondido_at"] or _ahora(), reverse=True)
    return {"pendientes": pendientes, "historial": avalados}


# ── Requisitos y etapa (con el equipo al mando) ───────────────────────────────

def _fecha_corta(d) -> str:
    return d.strftime("%d/%m") if isinstance(d, datetime) else ""


def sincronizar(pos: dict) -> None:
    """Marca solicitud, CV y firmas según lo hecho en la web; el título queda «a medias» para que el equipo lo
    confirme. Nunca toca un requisito que marcó una persona. Solo avanza la etapa."""
    from webapp import db as pdb
    pid, web = str(pos["_id"]), _web(pos)
    actuales = pos.get("requisitos") or {}

    def marcar(rid: str, hecho: bool, nota: str) -> None:
        act = actuales.get(rid) or {}
        if act and act.get("usuario") not in (USUARIO, None, ""):
            return
        if bool(act.get("hecho")) == hecho and (act.get("nota") or "") == nota:
            return
        try:
            pdb.marcar_requisito_postulante(pid, rid, hecho, USUARIO, nota=nota)
        except ValueError:
            pass   # el requisito no está en el catálogo de esta instalación

    if web.get("estado") == "enviada":
        cuando = _fecha_corta(web.get("enviada_at"))
        marcar("solicitud", True, f"Solicitud enviada desde la web el {cuando}")
        cv = web.get("cv_enviado") or {}
        marcar("cv", cv_completo(cv), f"CV en la web ({len(cv.get('experiencia') or [])} experiencias, "
                                       f"{len(cv.get('formacion') or [])} otros grados o membresías)")
        sol = web.get("solicitud") or {}
        marcar("egresado", False, f"Declara: {sol.get('profesion', '')}, {sol.get('universidad', '')} "
                                  f"({sol.get('anio_titulo', '')}). Por confirmar")
    validas = firmas_validas(pos)
    necesarias = reglas()["firmas_necesarias"]
    if validas or any(f["estado"] == "invitado" for f in pos.get("proponentes") or []):
        nombres = " y ".join(f"{f['nombre']} ({_fecha_corta(f['firma']['fecha'])})" for f in validas)
        nota = (f"Firmas digitales de {nombres}" if len(validas) >= necesarias
                else f"{len(validas)} de {necesarias} firmas digitales" + (f": {nombres}" if nombres else ""))
        marcar("firmas", len(validas) >= necesarias, nota)
    # Etapa: solicitud enviada → documentos; con solicitud, CV y firmas → evaluación.
    pos = postulantes_col.find_one({"_id": pos["_id"]})
    req = pos.get("requisitos") or {}
    orden = {e: i for i, e in enumerate(catalogos.ETAPAS_POSTULANTE_ABIERTAS)}
    meta = None
    if web.get("estado") == "enviada":
        meta = "documentos"
        if all((req.get(r) or {}).get("hecho") for r in ("solicitud", "cv", "firmas")):
            meta = "evaluacion"
    if meta and meta in orden and pos.get("etapa") in orden and orden[meta] > orden[pos["etapa"]]:
        try:
            pdb.actualizar_postulante(pid, {"etapa": meta}, USUARIO)
        except ValueError:
            pass


# ── Para el panel ─────────────────────────────────────────────────────────────

def resumen_panel(pos: dict) -> dict:
    """Todo el expediente web para la ficha del postulante."""
    web = _web(pos)
    cv = web.get("cv_enviado") or {}
    if not cv and pos.get("prospecto_id"):
        cv = cv_de(f"publico:{pos['prospecto_id']}")
    validas = {f["id"] for f in firmas_validas(pos)}
    props = []
    for f in pos.get("proponentes") or []:
        props.append({**f, "estado_texto": ESTADOS_FIRMA.get(f["estado"], f["estado"]),
                      "version_anterior": f["estado"] == "firmado" and f["id"] not in validas})
    sol = dict(web.get("solicitud") or {})
    if sol.get("tipo_documento"):
        sol["tipo_documento"] = TIPOS_DOCUMENTO.get(sol["tipo_documento"], sol["tipo_documento"])
    return {"estado": web.get("estado") or "", "enviada_at": web.get("enviada_at"), "solicitud": sol,
            "observacion": web.get("observacion", ""), "huella": web.get("huella", ""), "cv": cv,
            "nombre_verificado": web.get("nombre_verificado", ""),
            "trabajo": trabajo_actual(cv), "proponentes": props, "firmas_validas": len(validas),
            "pide_proponentes": bool(web.get("pide_proponentes")), "reglas": reglas()}
