"""El agente aprende de lo que el equipo ya responde (desde la cola o directamente en Gmail).

1. `guardar_respuesta_de_gmail` / `recuperar_respuestas`: guardan el texto con que el equipo contestó en Gmail
   (antes solo se sabía que alguien había contestado).
2. `aprender`: una vez al día, UNA llamada a Claude con las respuestas nuevas, sin datos de las personas. Devuelve
   propuestas: FAQ nueva, mejora de una que existe o «vacío» (algo que preguntan y nadie ha dejado escrito).
3. Automejora (pedido del usuario, 2026-12-31): la mejora de una FAQ que solo sirve para borradores se aplica sola
   (`mejorar_sola`), con su versión anterior para deshacer. La de una FAQ que responde sola nunca: la aprueba una persona.
4. `faqs_propuestas`: la bandeja con lo demás. Autorizar para que responda sola es otra decisión de una persona.
"""
import json
import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from config import catalogos
from config.mongo_client import db
from gmail.client import sin_citas
from webapp import agente_db, agente_ia, agente_saber

logger = logging.getLogger(__name__)
propuestas_col = db.faqs_propuestas

TIPOS = {"nueva": "FAQ nueva", "mejora": "Mejora de una FAQ", "vacio": "Falta la respuesta"}
MIN_RESPUESTAS = 4        # con menos, se espera al día siguiente
MAX_RESPUESTAS = 30       # por llamada
DIAS_RECUPERAR = 60
DIAS_RESPETO = 30         # lo que una persona escribió hace menos no se cambia solo: se propone
_RE_OID = re.compile(r"[0-9a-f]{24}")


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _clave(pregunta: str) -> str:
    t = "".join(c for c in unicodedata.normalize("NFD", (pregunta or "").lower()) if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


# ── Lo que el equipo respondió en Gmail ────────────────────────────────────────

def campos_de_respuesta(msg: dict | None) -> dict:
    """Campos del correo con lo que el equipo contestó en Gmail ({} si no hay texto)."""
    texto = agente_saber.sin_firma_personal(sin_citas((msg or {}).get("cuerpo") or ""))[:8000]
    if not texto:
        return {}
    return {"respuesta_enviada": texto, "respuesta_origen": "gmail", "enviado_at": msg.get("fecha"),
            "enviado_por": msg.get("de_nombre") or msg.get("de_email") or ""}


def recuperar_respuestas(clientes: dict, propias: set[str], cuenta_de, limite: int = 12) -> int:
    """Busca en Gmail el texto de lo ya respondido allí, por tandas (una conexión por buzón, sin costo de API)."""
    q = {"estado": "respondido_gmail", "respuesta_enviada": {"$in": [None, ""]}, "respuesta_buscada": {"$ne": True},
         "fecha": {"$gte": _ahora() - timedelta(days=DIAS_RECUPERAR)}}
    por_cuenta: dict[str, list] = {}
    for d in agente_db.correos_col.find(q, {"gm_thrid": 1, "message_id": 1, "fecha": 1, "cuenta": 1, "respondido_desde": 1}
                                        ).sort("fecha", -1).limit(limite * 4):
        cuenta = d.get("respondido_desde") or cuenta_de(d)
        # El número de hilo es propio de cada buzón: en el otro solo sirve el Message-ID.
        d["hilo"] = d.get("gm_thrid") if cuenta == cuenta_de(d) else ""
        if cuenta in clientes and len(por_cuenta.setdefault(cuenta, [])) < limite:
            por_cuenta[cuenta].append(d)
    guardadas = 0
    for cuenta, docs in por_cuenta.items():
        try:
            for d, msg in clientes[cuenta].respuestas_nuestras(docs, propias):
                campos = campos_de_respuesta(msg)
                agente_db.correos_col.update_one({"_id": d["_id"], "estado": "respondido_gmail"},
                                                 {"$set": {**campos, "respuesta_buscada": True}})
                guardadas += bool(campos)
        except Exception as e:  # sin conexión: se reintenta en el próximo ciclo
            logger.warning("No se pudieron leer las respuestas de %s: %s", cuenta, e)
    return guardadas


# ── Propuestas ─────────────────────────────────────────────────────────────────

def _con_datos_personales(texto: str) -> bool:
    limpio = agente_saber.anonimo(texto)
    return any(m in limpio for m in ("[correo]", "[enlace de la reunión]", "[número]"))


def proponer(tipo: str, pregunta: str, respuesta: str, categoria: str = "", motivo: str = "", faq_id: str = "",
             veces: int = 1, correo_ids: list[str] | None = None, origen: str = "aprendizaje") -> str | None:
    """Deja una propuesta para el equipo. None si no procede (ya se propuso, se descartó o trae datos de alguien)."""
    pregunta, respuesta = (pregunta or "").strip()[:500], (respuesta or "").strip()[:4000]
    if tipo not in TIPOS or not pregunta or (tipo != "vacio" and not respuesta):
        return None
    if _con_datos_personales(pregunta + "\n" + respuesta):
        return None
    actual = None
    if tipo == "mejora":
        actual = db.faqs.find_one({"_id": ObjectId(faq_id), "active": True}) if _RE_OID.fullmatch(faq_id or "") else None
        if not actual or (actual.get("answer") or "").strip() == respuesta:
            return None
    clave = f"{tipo}:{faq_id}" if tipo == "mejora" else f"tema:{_clave(pregunta)}"
    previa = propuestas_col.find_one({"clave": clave}, sort=[("created_at", -1)])
    if previa and previa["estado"] == "descartada" and (tipo != "mejora" or previa.get("respuesta") == respuesta):
        return None
    if tipo != "mejora" and any(_clave(f.get("question")) == _clave(pregunta) for f in db.faqs.find({"active": True}, {"question": 1})):
        return None
    campos = {"clave": clave, "tipo": tipo, "faq_id": faq_id if actual else None, "pregunta": pregunta,
              "respuesta": respuesta, "categoria": (categoria or (actual or {}).get("category") or "Correos").strip()[:60],
              "motivo": (motivo or "").strip()[:400], "veces": veces, "correo_ids": (correo_ids or [])[:20],
              "origen": origen, "estado": "pendiente", "updated_at": _ahora()}
    if previa and previa["estado"] == "pendiente":
        propuestas_col.update_one({"_id": previa["_id"]}, {"$set": campos})
        return str(previa["_id"])
    return str(propuestas_col.insert_one({**campos, "created_at": _ahora()}).inserted_id)


def mejorar_sola(faq_id: str, pregunta: str, respuesta: str, motivo: str = "") -> bool:
    """Aplica la mejora de una FAQ de «solo borradores». False = no procede: queda como propuesta."""
    from webapp import db as pdb
    pregunta, respuesta = (pregunta or "").strip()[:500], (respuesta or "").strip()[:4000]
    faq = db.faqs.find_one({"_id": ObjectId(faq_id), "active": True}) if _RE_OID.fullmatch(faq_id or "") else None
    if not faq or faq.get("autorizada") or faq.get("sin_automejora") or not pregunta or not respuesta:
        return False
    antes, editada = (faq.get("answer") or "").strip(), faq.get("editada_equipo_at")
    if antes == respuesta or _con_datos_personales(pregunta + "\n" + respuesta):
        return False
    if editada and _ahora() - (editada if editada.tzinfo else editada.replace(tzinfo=timezone.utc)) < timedelta(days=DIAS_RESPETO):
        return False
    # Ni pierde los datos que se completan solos ni recorta la respuesta a la mitad.
    marcas = lambda t: set(re.findall(r"\{[a-z_]+\}", t))
    if marcas(antes) - marcas(respuesta) or len(respuesta) < len(antes) * 0.5:
        return False
    if not pdb.update_faq(faq_id, pregunta, respuesta, faq.get("category") or "Correos", False, "agente", (motivo or "").strip()[:400], agente=True):
        return False
    propuestas_col.update_many({"faq_id": faq_id, "estado": "pendiente"}, {"$set": {
        "estado": "aprobada", "resuelta_por": "agente", "resuelta_at": _ahora()}})
    return True


def pendientes() -> list[dict]:
    """Propuestas por revisar, primero lo que más preguntan. Cada mejora trae el texto que la FAQ tiene hoy."""
    filas = list(propuestas_col.find({"estado": "pendiente"}).sort([("veces", -1), ("created_at", -1)]).limit(60))
    ids = [ObjectId(f["faq_id"]) for f in filas if f.get("faq_id")]
    actuales = {str(f["_id"]): f for f in db.faqs.find({"_id": {"$in": ids}, "active": True})} if ids else {}
    vivas = []
    for f in filas:
        f["_id"] = str(f["_id"])
        f["actual"] = actuales.get(f.get("faq_id") or "")
        if f["tipo"] != "mejora" or f["actual"]:
            vivas.append(f)
    return vivas


def aprobar(propuesta_id: str, pregunta: str, respuesta: str, categoria: str, autorizada: bool, usuario: str) -> str:
    """Pasa la propuesta (con los cambios del equipo) a las FAQs. Devuelve el id de la FAQ."""
    from webapp import db as pdb
    pregunta, respuesta = (pregunta or "").strip(), (respuesta or "").strip()
    if not pregunta or not respuesta:
        raise ValueError("La pregunta y la respuesta son obligatorias.")
    oid = ObjectId(propuesta_id) if _RE_OID.fullmatch(propuesta_id or "") else None
    # Se reclama primero: dos clics no crean dos FAQs.
    p = propuestas_col.find_one_and_update({"_id": oid, "estado": "pendiente"}, {"$set": {
        "estado": "aprobada", "resuelta_por": usuario, "resuelta_at": _ahora()}}) if oid else None
    if not p:
        raise ValueError("Esa propuesta ya fue atendida.")
    categoria = (categoria or "").strip() or p.get("categoria") or "Correos"
    if p.get("faq_id") and db.faqs.find_one({"_id": ObjectId(p["faq_id"]), "active": True}, {"_id": 1}):
        pdb.update_faq(p["faq_id"], pregunta, respuesta, categoria, autorizada, usuario, "Propuesta del agente, aprobada")
        return p["faq_id"]
    return pdb.save_faq(pregunta, respuesta, categoria, autorizada)


def descartar(propuesta_id: str, usuario: str) -> bool:
    if not _RE_OID.fullmatch(propuesta_id or ""):
        return False
    return propuestas_col.update_one({"_id": ObjectId(propuesta_id), "estado": "pendiente"}, {"$set": {
        "estado": "descartada", "resuelta_por": usuario, "resuelta_at": _ahora()}}).modified_count == 1


# ── Aprender ───────────────────────────────────────────────────────────────────

_POR_APRENDER = {"estado": {"$in": ["enviado", "respondido_gmail"]}, "respuesta_enviada": {"$nin": ["", None]},
                 "aprendido_at": {"$exists": False}, "categoria": {"$in": list(agente_saber.CATEGORIAS_CON_EJEMPLOS)}}


def por_aprender() -> int:
    return agente_db.correos_col.count_documents(_POR_APRENDER)


def aprender() -> dict:
    """Una llamada con las respuestas nuevas del equipo y los datos que faltaron. {leidas, propuestas, mejoradas}."""
    docs = list(agente_db.correos_col.find(_POR_APRENDER, {
        "asunto": 1, "cuerpo": 1, "respuesta_enviada": 1, "categoria": 1, "contacto": 1, "de_nombre": 1}
    ).sort("fecha", -1).limit(MAX_RESPUESTAS))
    if not docs:
        return {"leidas": 0, "propuestas": 0, "mejoradas": 0}
    faltantes = list(agente_db.correos_col.find(
        {"datos_faltantes.0": {"$exists": True}, "fecha": {"$gte": _ahora() - timedelta(days=30)}},
        {"datos_faltantes": 1, "contacto": 1, "de_nombre": 1}).sort("fecha", -1).limit(40))
    casos, ids = [], {}
    for n, d in enumerate(docs, 1):
        nombres = agente_saber.nombres_de(d)
        montos = d.get("categoria") in ("consulta_socio", "pago")
        ids[n] = str(d["_id"])
        casos.append({"n": n, "tipo": d.get("categoria"), "asunto": agente_saber.anonimo(d.get("asunto"), nombres),
                      "consulta": agente_saber.anonimo(d.get("cuerpo"), nombres, montos)[:700],
                      "respondio_el_equipo": agente_saber.anonimo(d.get("respuesta_enviada"), nombres, montos)[:1500]})
    huecos = []
    for d in faltantes:
        n = len(ids) + 1
        ids[n] = str(d["_id"])
        huecos.append({"n": n, "falto": [agente_saber.anonimo(x, agente_saber.nombres_de(d), True)[:200]
                                         for x in d["datos_faltantes"][:4]]})
    valores = agente_saber.marcadores()
    faqs = [{"id": str(f["_id"]), "categoria": f.get("category"), "pregunta": f.get("question"),
             "respuesta": (f.get("answer") or "")[:1500]} for f in db.faqs.find({"active": True}).limit(80)]
    ya_vistas = [p["pregunta"] for p in propuestas_col.find({}, {"pregunta": 1}).sort("created_at", -1).limit(60)]
    datos, uso = agente_ia.proponer_faqs(casos, huecos, faqs, agente_saber.vigente(valores), valores, ya_vistas)
    creadas = mejoradas = 0
    automejora = catalogos.get_agente_config().get("automejorar_faqs", True)
    for p in datos.get("propuestas") or []:
        correos = sorted({n for n in p.get("correos") or [] if n in ids})
        tipo = p.get("tipo")
        # Un caso suelto no es una pregunta frecuente: solo una mejora vale con un correo.
        if len(correos) < (1 if tipo == "mejora" else 2):
            continue
        if tipo == "mejora" and automejora and mejorar_sola(p.get("faq_id") or "", p.get("pregunta", ""), p.get("respuesta", ""), p.get("motivo", "")):
            mejoradas += 1
            continue
        if proponer(tipo, p.get("pregunta", ""), p.get("respuesta", ""), p.get("categoria", ""), p.get("motivo", ""),
                    p.get("faq_id") or "", len(correos), [ids[n] for n in correos]):
            creadas += 1
    agente_db.correos_col.update_many({"_id": {"$in": [d["_id"] for d in docs]}}, {"$set": {"aprendido_at": _ahora()}})
    agente_db.set_estado(ultimo_aprendizaje=_ahora(), ultimo_aprendizaje_resumen={
        "leidas": len(docs), "propuestas": creadas, "mejoradas": mejoradas, "costo_usd": uso["costo_usd"]})
    return {"leidas": len(docs), "propuestas": creadas, "mejoradas": mejoradas}


def aprender_si_toca(cfg: dict | None = None) -> dict | None:
    """Desde el ciclo del agente: como mucho una vez al día y solo si hay suficientes respuestas nuevas."""
    cfg = cfg or catalogos.get_agente_config()
    if not cfg.get("aprender_de_respuestas", True):
        return None
    ultimo = agente_db.get_estado().get("ultimo_aprendizaje")
    if ultimo and _ahora() - ultimo < timedelta(hours=20):
        return None
    if por_aprender() < MIN_RESPUESTAS:
        return None
    return aprender()
