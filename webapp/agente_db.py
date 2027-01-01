"""
Datos del agente de correos: la cola (colección `correos`), su estado y el contexto
de cada remitente.

Un documento por correo recibido. El ciclo de vida está en catalogos.ESTADOS_CORREO;
los cambios de estado pasan siempre por las funciones de este módulo, que registran
quién hizo qué en `historial`.
"""
import re
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from bson.codec_options import CodecOptions
from bson.errors import InvalidId
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from config import catalogos
from config.mongo_client import db

# Fechas con zona (UTC) al leer: se comparan con las de Gmail y se muestran en hora de Lima.
_UTC = CodecOptions(tz_aware=True, tzinfo=timezone.utc)
correos_col = db.get_collection("correos", codec_options=_UTC)
_config = db.get_collection("config", codec_options=_UTC)
_blocked = db.blocked_senders
# Archivos que el equipo agrega a una respuesta: adjuntos e imágenes del texto. Van aparte del
# correo para no acercarlo al límite de 16 MB de MongoDB y para enviarlos también desde Telegram.
archivos_col = db.get_collection("correos_archivos", codec_options=_UTC)

_INDICES_LISTOS = False


def asegurar_indices() -> None:
    global _INDICES_LISTOS
    if _INDICES_LISTOS:
        return
    correos_col.create_index("clave", unique=True)
    correos_col.create_index([("estado", ASCENDING), ("fecha", DESCENDING)])
    correos_col.create_index([("de_email", ASCENDING), ("fecha", DESCENDING)])
    correos_col.create_index("gm_thrid")
    correos_col.create_index("cuenta", sparse=True)
    correos_col.create_index("telegram_msg_id", sparse=True)
    archivos_col.create_index("correo_id")
    archivos_col.create_index("token", unique=True)
    _INDICES_LISTOS = True


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _oid(correo_id: str) -> ObjectId | None:
    try:
        return ObjectId(correo_id)
    except (InvalidId, TypeError):
        return None


def _evento_historial(accion: str, usuario: str = "agente", detalle: str = "") -> dict:
    return {"fecha": _ahora(), "accion": accion, "usuario": usuario, "detalle": detalle[:500]}


# ── Estado del agente (último UID leído, candado del ciclo) ───────────────────

def get_estado() -> dict:
    return _config.find_one({"_id": "agente_correo_estado"}) or {}


def set_estado(**campos) -> None:
    _config.update_one({"_id": "agente_correo_estado"}, {"$set": campos}, upsert=True)


def reservar_ciclo(minutos: int = 20) -> bool:
    """Candado atómico: solo un proceso (web o local) revisa el correo a la vez.

    Caduca solo, por si un reinicio deja el ciclo a medias.
    """
    ahora = _ahora()
    try:
        _config.update_one(
            {"_id": "agente_correo_estado",
             "$or": [{"en_curso_hasta": {"$exists": False}}, {"en_curso_hasta": None},
                     {"en_curso_hasta": {"$lt": ahora}}]},
            {"$set": {"en_curso_hasta": ahora + timedelta(minutes=minutos), "inicio_ciclo": ahora}},
            upsert=True,
        )
        return True
    except DuplicateKeyError:
        # El documento existe y el candado está tomado: el upsert intentó crear otro con el mismo _id.
        return False


def liberar_ciclo(**campos) -> None:
    set_estado(en_curso_hasta=None, **campos)


def get_estado_cuenta(cuenta: str, principal: bool = False) -> dict:
    """Último UID leído de cada buzón. La principal hereda el valor de antes de ser multicuenta."""
    doc = _config.find_one({"_id": f"agente_correo_cuenta:{cuenta}"}) or {}
    if doc.get("ultimo_uid") is None and principal:
        previo = get_estado()
        if previo.get("ultimo_uid") is not None:
            return {**doc, "ultimo_uid": previo["ultimo_uid"], "uidvalidity": previo.get("uidvalidity")}
    return doc


def set_estado_cuenta(cuenta: str, **campos) -> None:
    _config.update_one({"_id": f"agente_correo_cuenta:{cuenta}"}, {"$set": {"cuenta": cuenta, **campos}}, upsert=True)


# ── Cola ───────────────────────────────────────────────────────────────────────

def clave_correo(msg: dict) -> str:
    """Identifica el correo aunque llegue a las dos cuentas (el Message-ID es el mismo en ambas)."""
    mid = (msg.get("message_id") or "").strip().strip("<>").lower()
    if mid:
        return f"mid:{mid}"
    return f"{msg.get('cuenta', '')}:{msg.get('gm_msgid') or msg.get('uid')}"


def registrar_recibido(msg: dict) -> str | None:
    """Inserta el correo en la cola. Devuelve el id, o None si ya estaba (otro ciclo lo tomó)."""
    asegurar_indices()
    doc = {
        "clave": clave_correo(msg),
        "cuenta": msg.get("cuenta", ""),
        "gm_msgid": msg.get("gm_msgid", ""),
        "gm_thrid": msg.get("gm_thrid", ""),
        "uid": msg.get("uid"),
        "message_id": msg.get("message_id", ""),
        "references": msg.get("references", ""),
        "de": msg.get("de", ""),
        "de_nombre": msg.get("de_nombre", ""),
        "de_email": msg.get("de_email", ""),
        "reply_to": msg.get("reply_to", ""),
        "remitente_verificado": bool(msg.get("remitente_verificado")),
        "para": msg.get("para", []),
        "cc": msg.get("cc", []),
        "asunto": msg.get("asunto", ""),
        "fecha": msg.get("fecha") or _ahora(),
        "cuerpo": (msg.get("cuerpo") or "")[:20000],
        "adjuntos": [{"n": i, "nombre": a["nombre"], "tipo": a["tipo"], "tamano": a["tamano"]}
                     for i, a in enumerate(msg.get("adjuntos", []))],
        "estado": "procesando",
        "intentos": 0,
        "historial": [_evento_historial("recibido")],
        "created_at": _ahora(),
        "updated_at": _ahora(),
    }
    try:
        return str(correos_col.insert_one(doc).inserted_id)
    except DuplicateKeyError:
        return None


def guardar_analisis(correo_id: str, campos: dict, estado: str, detalle: str = "") -> None:
    correos_col.update_one(
        {"_id": _oid(correo_id)},
        {"$set": {**campos, "estado": estado, "preguntas_at": None, "updated_at": _ahora()},
         "$push": {"historial": _evento_historial(f"analizado → {estado}", detalle=detalle)}},
    )
    catalogos.invalidar()


def marcar_error(correo_id: str, error: str, contar_intento: bool = True) -> None:
    correos_col.update_one(
        {"_id": _oid(correo_id)},
        {"$set": {"estado": "error", "error": error[:1000], "updated_at": _ahora()},
         "$inc": {"intentos": 1 if contar_intento else 0},
         "$push": {"historial": _evento_historial("error", detalle=error)}},
    )
    catalogos.invalidar()


def para_reintentar(max_intentos: int = 3) -> list[dict]:
    """Correos cuyo análisis falló (API caída, saldo agotado) y aún tienen reintentos."""
    return list(correos_col.find({"estado": "error", "intentos": {"$lt": max_intentos},
                                  "analizado_at": {"$exists": False}}).limit(10))


def get_correo(correo_id: str) -> dict | None:
    oid = _oid(correo_id)
    return correos_col.find_one({"_id": oid}) if oid else None


def get_correo_por_telegram(msg_id: int) -> dict | None:
    return correos_col.find_one({"telegram_msg_id": msg_id})


def actualizar(correo_id: str, campos: dict, accion: str = "", usuario: str = "", detalle: str = "") -> None:
    update: dict = {"$set": {**campos, "updated_at": _ahora()}}
    if accion:
        update["$push"] = {"historial": _evento_historial(accion, usuario or "agente", detalle)}
    correos_col.update_one({"_id": _oid(correo_id)}, update)
    catalogos.invalidar()


def reclamar_para_envio(correo_id: str, usuario: str) -> dict | None:
    """Pasa a «enviando» de forma atómica: dos clics (web y Telegram) no envían dos veces."""
    doc = correos_col.find_one_and_update(
        {"_id": _oid(correo_id), "estado": {"$in": ["pendiente", "error"]}},
        {"$set": {"estado": "enviando", "enviando_desde": _ahora(), "enviando_por": usuario}},
        return_document=ReturnDocument.AFTER,
    )
    return doc


def liberar_envios_trabados(minutos: int = 5) -> int:
    r = correos_col.update_many(
        {"estado": "enviando", "enviando_desde": {"$lt": _ahora() - timedelta(minutes=minutos)}},
        {"$set": {"estado": "pendiente", "error": "El envío quedó interrumpido; revisa si salió antes de reintentar."}},
    )
    return r.modified_count


def liberar_analisis_trabados(minutos: int = 15) -> int:
    """Un reinicio a mitad de análisis deja el correo en «procesando»: pasa a error para reintentarlo."""
    r = correos_col.update_many(
        {"estado": "procesando", "updated_at": {"$lt": _ahora() - timedelta(minutes=minutos)}},
        {"$set": {"estado": "error", "error": "El análisis se interrumpió; se reintentará."}},
    )
    return r.modified_count


def _de_cuenta(cuenta: str, principal: bool) -> dict:
    """Filtro de los correos de un buzón (los anteriores a la multicuenta son de la principal)."""
    if principal:
        return {"$or": [{"cuenta": cuenta}, {"cuenta": {"$in": ["", None]}}, {"cuenta": {"$exists": False}}]}
    return {"cuenta": cuenta}


def pendientes_para_verificar(cuenta: str, principal: bool, limite: int = 20) -> list[dict]:
    """Pendientes con hilo de Gmail, para detectar los que el equipo ya respondió desde Gmail."""
    return list(correos_col.find({"estado": "pendiente", "gm_thrid": {"$ne": ""}, **_de_cuenta(cuenta, principal)},
                                 {"gm_thrid": 1, "fecha": 1}).sort("fecha", DESCENDING).limit(limite))


def auto_enviados_recientes(de_email: str, horas: int = 24) -> int:
    return correos_col.count_documents({
        "de_email": de_email, "estado": "enviado_auto",
        "enviado_at": {"$gte": _ahora() - timedelta(hours=horas)},
    })


def auto_enviados_hoy() -> int:
    """Respuestas automáticas de las últimas 24 horas (tope diario de la configuración)."""
    return correos_col.count_documents({"estado": "enviado_auto",
                                        "enviado_at": {"$gte": _ahora() - timedelta(hours=24)}})


def contar_uso_faqs(fuentes: list[str]) -> None:
    ids = [_oid(f.split(":", 1)[1]) for f in fuentes if f.startswith("faq:")]
    ids = [i for i in ids if i]
    if ids:
        db.faqs.update_many({"_id": {"$in": ids}}, {"$inc": {"times_used": 1}, "$set": {"last_used": _ahora()}})


# Lo que está saliendo ya no espera a nadie: va con los respondidos (si falla, vuelve solo a «Por responder»).
_ABIERTOS = tuple(e for e in catalogos.ESTADOS_CORREO_ABIERTOS if e != "enviando")
VISTAS = {"atender": _ABIERTOS, "informativos": _ABIERTOS,
          "respondidos": ("enviando", "enviado", "enviado_auto", "respondido_gmail", "reenviado"),
          "sin_respuesta": ("ignorado", "descartado")}
# Lo que muestra una fila de la lista. El texto, el hilo, el chat y el borrador se leen al abrir el correo.
_CAMPOS_LISTA = {"asunto": 1, "de_nombre": 1, "de_email": 1, "fecha": 1, "estado": 1, "categoria": 1, "prioridad": 1,
                 "resumen": 1, "member_id": 1, "cuenta": 1, "datos_faltantes": 1, "adjuntos.n": 1, "enviado_at": 1}


def _filtro_lista(vista: str, categoria: str, search: str, cuenta: str, principal: bool) -> dict:
    q: dict = {}
    if cuenta:
        q.update(_de_cuenta(cuenta, principal))
    if vista in VISTAS:
        q["estado"] = {"$in": list(VISTAS[vista])}
    if vista in ("atender", "informativos"):
        q["$expr"] = catalogos.CORREO_INFORMATIVO if vista == "informativos" else {"$not": [catalogos.CORREO_INFORMATIVO]}
    if categoria:
        q["categoria"] = categoria
    if search.strip():
        patron = {"$regex": re.escape(search.strip()), "$options": "i"}
        q.setdefault("$and", []).append(
            {"$or": [{"asunto": patron}, {"de": patron}, {"cuerpo": patron}, {"resumen": patron}]})
    return q


def listar(vista: str = "atender", categoria: str = "", search: str = "", page: int = 1, per_page: int = 30,
           cuenta: str = "", principal: bool = False) -> tuple[list, bool]:
    """(filas livianas, si hay más). Una sola consulta: los totales salen de `contar`."""
    orden = [("prioridad_orden", ASCENDING), ("fecha", DESCENDING)] if vista == "atender" else [("fecha", DESCENDING)]
    docs = list(correos_col.find(_filtro_lista(vista, categoria, search, cuenta, principal), _CAMPOS_LISTA).sort(orden)
                .skip((max(page, 1) - 1) * per_page).limit(per_page + 1))
    return docs[:per_page], len(docs) > per_page


def contar(vista: str = "atender") -> tuple[dict, dict]:
    """(correos por vista, correos por categoría de la vista elegida), en una sola consulta."""
    por_vista = {v: 0 for v in (*VISTAS, "todos", "rehaciendo")}
    por_categoria: dict[str, int] = {}
    de_estado = {e: v for v, estados in VISTAS.items() for e in estados if v != "informativos"}
    for d in correos_col.aggregate([{"$group": {"_id": {"e": "$estado", "c": "$categoria", "i": catalogos.CORREO_INFORMATIVO},
                                                "n": {"$sum": 1}, "rehacer": {"$sum": {"$cond": [{"$eq": ["$rehacer", True]}, 1, 0]}}}}]):
        suya = de_estado.get(d["_id"].get("e"))
        if suya == "atender" and d["_id"].get("i"):
            suya = "informativos"
        por_vista["todos"] += d["n"]
        por_vista["rehaciendo"] += d["rehacer"] if d["_id"].get("e") == "pendiente" else 0
        if suya:
            por_vista[suya] += d["n"]
        if d["_id"].get("c") and vista in (suya, "todos"):
            por_categoria[d["_id"]["c"]] = por_categoria.get(d["_id"]["c"], 0) + d["n"]
    return por_vista, por_categoria


# ── Rehacer borradores con lo que el agente sabe hoy ───────────────────────────

_SIN_TRABAJO_DEL_EQUIPO = {"estado": "pendiente", "chat.0": {"$exists": False}, "datos_completados.0": {"$exists": False}}


def marcar_para_rehacer(ids: list[str] | None = None) -> int:
    """Marca los pendientes cuyo borrador nadie del equipo tocó. `ids`: solo esos."""
    q = dict(_SIN_TRABAJO_DEL_EQUIPO)
    if ids is not None:
        q["_id"] = {"$in": [o for o in map(_oid, ids) if o]}
    return correos_col.update_many(q, {"$set": {"rehacer": True}}).modified_count


def tomar_para_rehacer() -> dict | None:
    """El siguiente marcado (se desmarca al tomarlo: dos procesos no rehacen el mismo)."""
    return correos_col.find_one_and_update({"estado": "pendiente", "rehacer": True},
                                           {"$unset": {"rehacer": ""}, "$set": {"rehecho_at": _ahora()}},
                                           sort=[("fecha", DESCENDING)])


def tomar_turno_resumen(dia: str) -> bool:
    """True una sola vez por día: el resumen de Telegram no se repite aunque coincidan dos revisiones."""
    return _config.update_one({"_id": "agente_correo_estado", "resumen_telegram": {"$ne": dia}},
                              {"$set": {"resumen_telegram": dia}}).modified_count == 1


def resumen_uso(dias: int = 30) -> dict:
    desde = _ahora() - timedelta(days=dias)
    fila = next(correos_col.aggregate([
        {"$match": {"analizado_at": {"$gte": desde}, "uso.costo_usd": {"$exists": True}}},
        {"$group": {"_id": None, "costo": {"$sum": "$uso.costo_usd"}, "n": {"$sum": 1}}},
    ]), None) or {}
    return {"costo_usd": round(fila.get("costo", 0.0), 2), "analizados": fila.get("n", 0), "dias": dias}


def historial_remitente(de_email: str, excluir_id=None, limite: int = 3) -> list[dict]:
    from webapp import db as pdb
    ficha = pdb.ficha_publico_de(de_email, {"email": 1, "emails_alternos": 1}) or {}
    q = {"de_email": {"$in": list({de_email, ficha.get("email") or de_email, *(ficha.get("emails_alternos") or [])})}}
    if excluir_id:
        q["_id"] = {"$ne": excluir_id}
    return list(correos_col.find(q, {"asunto": 1, "fecha": 1, "resumen": 1, "estado": 1, "respuesta_enviada": 1})
                .sort("fecha", DESCENDING).limit(limite))


def vincular_prospecto(de_email: str, prospecto_id: str, usuario: str = "") -> int:
    """Une a la ficha de Público todos los correos de ese remitente. Devuelve cuántos cambió."""
    de_email = (de_email or "").strip().lower()
    if not de_email:
        return 0
    r = correos_col.update_many(
        {"de_email": de_email, "prospecto_id": {"$ne": prospecto_id}},
        {"$set": {"prospecto_id": prospecto_id, "updated_at": _ahora()},
         "$push": {"historial": _evento_historial("agregado a Público", usuario or "equipo", prospecto_id)}},
    )
    return r.modified_count


def correos_de_remitente(de_emails: list[str], limite: int = 20) -> list[dict]:
    """Correos que una persona envió a IPIDET desde cualquiera de sus direcciones."""
    de_emails = [e.strip().lower() for e in de_emails if (e or "").strip()]
    if not de_emails:
        return []
    return list(correos_col.find({"de_email": {"$in": de_emails}},
                                 {"de_email": 1, "asunto": 1, "fecha": 1, "resumen": 1, "estado": 1, "categoria": 1})
                .sort("fecha", DESCENDING).limit(limite))


# ── Remitentes bloqueados (mismo listado que /bloquear de Telegram) ───────────

def bloquear_remitente(patron: str) -> None:
    patron = patron.strip().lower()
    if patron:
        _blocked.update_one({"pattern": patron}, {"$set": {"pattern": patron, "added_at": _ahora()}}, upsert=True)


def patrones_bloqueados() -> list[str]:
    return [d["pattern"] for d in _blocked.find({}, {"pattern": 1})]


def coincide(email: str, patrones: list[str]) -> bool:
    email = (email or "").lower()
    dominio = email.split("@")[-1]
    for p in patrones:
        p = (p or "").strip().lower()
        if not p:
            continue
        if p.startswith("@") and dominio == p[1:]:
            return True
        if "@" not in p and (dominio == p or dominio.endswith("." + p)):
            return True
        if email == p:
            return True
    return False


# ── Contexto del remitente ─────────────────────────────────────────────────────

def _sin_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto or "") if unicodedata.category(c) != "Mn").lower()


def buscar_socio_por_email(email: str) -> dict | None:
    if not email:
        return None
    return db.members.find_one({"emails": {"$elemMatch": {
        "email": {"$regex": f"^{re.escape(email.strip())}$", "$options": "i"}}}})


def buscar_socio_por_nombre(nombre: str) -> dict | None:
    """Coincidencia exacta de todas las palabras del nombre visible con apellidos + nombres.

    Solo sirve como pista para el equipo: nunca se toma como identidad verificada.
    """
    palabras = [p for p in re.split(r"[\s,]+", _sin_tildes(nombre)) if len(p) > 2]
    if len(palabras) < 2:
        return None
    patron = {"$regex": re.escape(palabras[0]), "$options": "i"}
    candidatos = db.members.find({"$or": [{"apellidos": patron}, {"nombres": patron}]},
                                 {"member_id": 1, "apellidos": 1, "nombres": 1}).limit(30)
    encontrados = []
    for c in candidatos:
        completo = _sin_tildes(f"{c.get('apellidos', '')} {c.get('nombres', '')}")
        if all(p in completo for p in palabras):
            encontrados.append(c)
    return encontrados[0] if len(encontrados) == 1 else None


def buscar_prospecto(email: str) -> dict | None:
    if not email:
        return None
    from webapp import db as pdb
    p = pdb.ficha_publico_de(email)
    if not p:
        return None
    return {
        "prospecto_id": str(p["_id"]),
        "nombre": f"{p.get('nombre', '')} {p.get('apellido', '')}".strip(),
        "estado": p.get("estado") or "",
        "empresa": p.get("empresa") or "",
        "es_socio": bool(p.get("es_socio")),
        "eventos": [
            {"evento": z.get("evento_titulo"), "fecha": z.get("evento_fecha"), "asistio": z.get("asistio")}
            for z in (p.get("zoom_eventos") or [])[-5:]
        ],
    }


# ── Archivos de la respuesta (adjuntos e imágenes en el texto) ────────────────

def guardar_archivo(correo_id: str, tipo: str, nombre: str, mime: str, datos: bytes,
                    url_base: str, usuario: str = "") -> dict:
    """Guarda un adjunto o una imagen del texto. Las imágenes tienen una dirección pública
    (Brevo no admite imágenes incrustadas: el correo las muestra desde la plataforma)."""
    token = secrets.token_urlsafe(24)
    ext = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else "bin"
    doc = {
        "correo_id": correo_id, "tipo": tipo, "nombre": nombre, "mime": mime, "tamano": len(datos),
        "datos": datos, "token": token, "usuario": usuario, "created_at": _ahora(),
        "url": f"{url_base.rstrip('/')}/correo-img/{token}.{ext}" if tipo == "imagen" else "",
    }
    doc["_id"] = archivos_col.insert_one(doc).inserted_id
    return _archivo_vista(doc)


def _archivo_vista(doc: dict) -> dict:
    return {"id": str(doc["_id"]), "tipo": doc["tipo"], "nombre": doc["nombre"], "mime": doc["mime"],
            "tamano": doc["tamano"], "url": doc.get("url", "")}


def archivos_de(correo_id: str, con_datos: bool = False) -> list[dict]:
    proyeccion = None if con_datos else {"datos": 0}
    docs = archivos_col.find({"correo_id": correo_id}, proyeccion).sort("created_at", ASCENDING)
    return [({**_archivo_vista(d), "datos": d["datos"]} if con_datos else _archivo_vista(d)) for d in docs]


def archivos_por_correo(correo_ids: list[str]) -> dict[str, list[dict]]:
    salida: dict[str, list[dict]] = {}
    for d in archivos_col.find({"correo_id": {"$in": correo_ids}}, {"datos": 0}).sort("created_at", ASCENDING):
        salida.setdefault(d["correo_id"], []).append(_archivo_vista(d))
    return salida


def borrar_archivo(correo_id: str, archivo_id: str) -> bool:
    oid = _oid(archivo_id)
    return bool(oid) and archivos_col.delete_one({"_id": oid, "correo_id": correo_id}).deleted_count == 1


def imagen_publica(token: str) -> dict | None:
    """Solo las imágenes del texto se sirven sin sesión; los adjuntos nunca."""
    return archivos_col.find_one({"token": token, "tipo": "imagen"}, {"datos": 1, "mime": 1})
