"""Conversar con el agente para ajustar las FAQs (pedido del usuario, 2026-12-31).

- La IA propone cambios (crear, mejorar o quitar una FAQ) y muestra el texto exacto. Nada se guarda hasta que la persona
  pulsa «Aplicar»: se aplica lo que quedó guardado en el turno, no lo que mande el navegador.
- Conoce las FAQs, lo vigente hoy y lo pendiente por revisar; puede consultar la plataforma solo en las secciones que
  ve quien conversa (`asistente.Panel`).
- Cada turno queda en `faqs_chat`; tope diario por persona en `config.asistente_config.max_dia_faqs`.
"""
import logging
import re
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from config import catalogos
from config.mongo_client import db
from webapp import agente_aprendizaje as ap, agente_ia, agente_saber, asistente, auth, db as pdb

logger = logging.getLogger(__name__)
router = APIRouter()
turnos_col = db.faqs_chat

MAX_TEXTO = 3000
MEMORIA = 8               # turnos anteriores que recuerda
MAX_DIA = 60              # por persona
ACCIONES = {"crear": "FAQ nueva", "mejorar": "Cambio en una FAQ", "quitar": "Quitar una FAQ"}
_CONSULTAS = {"productos_y_precios", "datos_de_ipidet", "buscar_biblioteca", "buscar_eventos", "ver_evento", "buscar_correos"}


class Panel(asistente.Panel):
    """Solo lo que sirve para escribir una FAQ, y según las secciones de quien conversa."""

    def permitida(self, nombre: str) -> bool:
        return nombre in _CONSULTAS and super().permitida(nombre)


def _oid(valor) -> ObjectId | None:
    return ObjectId(valor) if re.fullmatch(r"[0-9a-f]{24}", str(valor or "")) else None


def _faq(faq_id) -> dict | None:
    oid = _oid(faq_id)
    return db.faqs.find_one({"_id": oid, "active": True}) if oid else None


def _propuesta(propuesta_id) -> dict | None:
    oid = _oid(propuesta_id)
    return ap.propuestas_col.find_one({"_id": oid, "estado": "pendiente"}) if oid else None


def _previos(usuario: str, conversacion: str) -> list[dict]:
    filas = turnos_col.find({"usuario": usuario, "conversacion": conversacion, "estado": "ok"}).sort("fecha", -1).limit(MEMORIA)
    return [{"equipo": t["texto"], "agente": t["mensaje"], "cambios": [
        {k: c.get(k) for k in ("accion", "faq_id", "pregunta", "respuesta", "estado")} for c in t.get("cambios") or []]}
        for t in list(filas)[::-1]]


def conversar(acc: dict, texto: str, conversacion: str, faq: dict | None, propuesta: dict | None) -> tuple[str, list[dict], dict]:
    """(mensaje, cambios propuestos ya validados, uso). No guarda nada en las FAQs."""
    valores = agente_saber.marcadores()
    faqs = {str(f["_id"]): f for f in db.faqs.find({"active": True}).limit(150)}
    tema = None
    if faq:
        tema = {"faq_id": str(faq["_id"]), "pregunta": faq.get("question"), "respuesta": faq.get("answer")}
    elif propuesta:
        tema = {"propuesta_por_revisar": {k: propuesta.get(k) for k in ("tipo", "faq_id", "pregunta", "respuesta", "categoria", "motivo")}}
    datos, uso = agente_ia.conversar_faqs(
        texto, _previos(acc["email"], conversacion), tema,
        [{"id": i, "categoria": f.get("category"), "pregunta": f.get("question"), "respuesta": f.get("answer"),
          "responde_sola": bool(f.get("autorizada")), "veces_usada": f.get("times_used", 0)} for i, f in faqs.items()],
        [{k: p.get(k) for k in ("tipo", "pregunta", "motivo")} for p in ap.pendientes()[:30]],
        agente_saber.vigente(valores), valores, consultas=Panel(acc))
    cambios = []
    for c in (datos.get("cambios") or [])[:8]:
        accion, actual = c.get("accion"), faqs.get(c.get("faq_id") or "")
        pregunta, respuesta = (c.get("pregunta") or "").strip()[:500], (c.get("respuesta") or "").strip()[:4000]
        if accion not in ACCIONES or (accion != "crear" and not actual) or (accion != "quitar" and not (pregunta and respuesta)):
            continue
        if accion == "mejorar" and (pregunta, respuesta) == (actual.get("question"), actual.get("answer")):
            continue
        cambios.append({
            "accion": accion, "faq_id": str(actual["_id"]) if accion != "crear" else None,
            "pregunta": actual.get("question") if accion == "quitar" else pregunta, "respuesta": "" if accion == "quitar" else respuesta,
            "categoria": (c.get("categoria") or (actual or {}).get("category") or "Correos").strip()[:60],
            "motivo": (c.get("motivo") or "").strip()[:400], "estado": "pendiente",
            "antes": {"pregunta": actual.get("question"), "respuesta": actual.get("answer")} if accion != "crear" else None})
    return (datos.get("mensaje") or "").strip() or "Listo.", cambios, uso


def _publico(turno: dict) -> dict:
    valores, cambios = agente_saber.marcadores(), []
    autorizadas = {str(f["_id"]) for f in db.faqs.find({"active": True, "autorizada": True}, {"_id": 1})}
    for c in turno.get("cambios") or []:
        antes = c.get("antes")
        cambios.append({"accion": c["accion"], "titulo": ACCIONES[c["accion"]], "pregunta": c["pregunta"], "motivo": c["motivo"],
                        "respuesta": agente_saber.rellenar(c["respuesta"], valores)[0], "categoria": c["categoria"], "estado": c["estado"],
                        "antes": agente_saber.rellenar(antes["respuesta"], valores)[0] if antes else "",
                        "pregunta_antes": antes["pregunta"] if antes and antes["pregunta"] != c["pregunta"] else "",
                        "responde_sola": c.get("faq_id") in autorizadas})
    return {"turno": str(turno["_id"]), "mensaje": turno["mensaje"], "cambios": cambios}


def aplicar(turno_id, indice, usuario: str) -> dict:
    """Guarda un cambio propuesto en un turno de esta persona, una sola vez. ValueError si ya no procede."""
    oid = _oid(turno_id)
    turno = turnos_col.find_one({"_id": oid, "usuario": usuario, "estado": "ok"}) if oid else None
    cambios = (turno or {}).get("cambios") or []
    if not isinstance(indice, int) or isinstance(indice, bool) or not 0 <= indice < len(cambios):
        raise ValueError("Ese cambio ya no está disponible.")
    c, campo = cambios[indice], f"cambios.{indice}.estado"
    if c["accion"] != "quitar" and ap._con_datos_personales(c["pregunta"] + "\n" + c["respuesta"]):
        raise ValueError("El texto parece llevar un dato de una persona (correo o número). Pide que lo quite o edítala a mano.")
    # Se reclama primero: dos clics no guardan dos veces.
    if not turnos_col.update_one({"_id": oid, campo: "pendiente"}, {"$set": {campo: "aplicado"}}).modified_count:
        raise ValueError("Ese cambio ya se aplicó.")
    try:
        faq = _faq(c["faq_id"]) if c["faq_id"] else None
        if c["accion"] != "crear" and (not faq or (faq.get("question"), faq.get("answer")) != (c["antes"]["pregunta"], c["antes"]["respuesta"])):
            raise ValueError("Esa FAQ cambió después de esta propuesta. Pide el ajuste otra vez para no perder lo nuevo.")
        if c["accion"] == "quitar":
            pdb.delete_faq(c["faq_id"])
            faq_id = c["faq_id"]
        else:
            autorizada = bool(faq and faq.get("autorizada"))
            propuesta = _propuesta(turno.get("propuesta_id"))
            if propuesta and (propuesta.get("faq_id") or None) == c["faq_id"]:
                faq_id = ap.aprobar(str(propuesta["_id"]), c["pregunta"], c["respuesta"], c["categoria"], autorizada, usuario)
            elif faq:
                faq_id = c["faq_id"]
                pdb.update_faq(faq_id, c["pregunta"], c["respuesta"], c["categoria"], autorizada, usuario, "Ajustada conversando con el agente")
            else:
                faq_id = pdb.save_faq(c["pregunta"], c["respuesta"], c["categoria"])
    except Exception:
        turnos_col.update_one({"_id": oid}, {"$set": {campo: "pendiente"}})
        raise
    catalogos.invalidar()
    return {"faq_id": faq_id}


def _error(texto: str, codigo: int):
    return JSONResponse({"ok": False, "error": texto}, status_code=codigo)


@router.post("/faqs/chat")
def chat(request: Request, datos: dict = Body(...)):
    acc = auth.acceso(request.session.get("user_email"))
    if not acc:
        return _error("Vuelve a ingresar al panel.", 401)
    texto = str(datos.get("texto") or "").strip()
    if not texto:
        return _error("Escribe qué quieres ajustar.", 400)
    if len(texto) > MAX_TEXTO:
        return _error(f"El mensaje es muy largo (máximo {MAX_TEXTO} caracteres).", 400)
    conversacion = str(_oid(datos.get("conversacion")) or ObjectId())
    faq, propuesta = _faq(datos.get("faq_id")), _propuesta(datos.get("propuesta_id"))
    turno = {"usuario": acc["email"], "conversacion": conversacion, "texto": texto, "mensaje": "", "cambios": [], "estado": "procesando",
             "fecha": datetime.now(timezone.utc), "propuesta_id": str(propuesta["_id"]) if propuesta else None}
    turno["_id"] = turnos_col.insert_one(turno).inserted_id
    tope = (db.config.find_one({"_id": "asistente_config"}) or {}).get("max_dia_faqs", MAX_DIA)
    if turnos_col.count_documents({"usuario": acc["email"], "fecha": {"$gte": asistente._inicio_del_dia()},
                                   "estado": {"$nin": ["error", "tope"]}}) > tope:
        turnos_col.update_one({"_id": turno["_id"]}, {"$set": {"estado": "tope"}})
        return _error("Se llegó al máximo de mensajes de hoy. Mañana puedes seguir; editar a mano no tiene límite.", 429)
    try:
        mensaje, cambios, uso = conversar(acc, texto, conversacion, faq, propuesta)
    except Exception as e:  # noqa: BLE001
        logger.exception("FAQs: no se pudo conversar")
        turnos_col.update_one({"_id": turno["_id"]}, {"$set": {"estado": "error", "error": str(e)[:500]}})
        return _error("La IA no tiene saldo: avisa al administrador." if "saldo" in str(e).lower()
                      else "No pude responder esta vez. Inténtalo de nuevo.", 502)
    turno.update(mensaje=mensaje, cambios=cambios, estado="ok", uso=uso)
    turnos_col.update_one({"_id": turno["_id"]}, {"$set": {"mensaje": mensaje, "cambios": cambios, "estado": "ok", "uso": uso}})
    return {"ok": True, "conversacion": conversacion, **_publico(turno)}


@router.post("/faqs/chat/aplicar")
def aplicar_cambio(request: Request, datos: dict = Body(...)):
    try:
        return {"ok": True, **aplicar(datos.get("turno"), datos.get("indice"), request.session.get("user_email", ""))}
    except ValueError as e:
        return _error(str(e), 409)
