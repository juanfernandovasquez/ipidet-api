"""Telegram del agente de correos: un resumen al día y decisiones de un toque.

Los mensajes de cada correo (borrador, Enviar, pedir cambios respondiendo) viven en `agente_correo`. Aquí está lo que
evita interrumpir por cada correo (pedido del usuario, 2026-12-31):

- `resumen_si_toca`: una vez al día, qué espera respuesta, con un botón por correo.
- Preguntas para el equipo: se contestan respondiendo al mensaje; queda la FAQ y se rehacen los borradores que esperaban.
- Propuestas de FAQs: se guardan o descartan de una en una.

El chat es solo el del administrador (`TELEGRAM_CHAT_ID`), que `agente_correo.procesar_update_telegram` ya comprobó.
"""
import logging
from datetime import timedelta

from bson import ObjectId

from config import catalogos
from webapp import agente_aprendizaje as ap, agente_contexto, agente_correo as ac, agente_db

logger = logging.getLogger(__name__)
MAX_LISTA = 8
COMANDOS = {"/correos": "Correos por responder", "/preguntas": "Preguntas que destraban borradores", "/faqs": "FAQs por revisar"}
_ESPERA = {"estado": {"$in": ["pendiente", "error"]}, "$expr": {"$not": [catalogos.CORREO_INFORMATIVO]}}


def _enviar(texto: str, botones: list | None = None) -> int | None:
    datos = {"chat_id": ac.TELEGRAM_CHAT_ID, "text": texto[:4000], "disable_web_page_preview": "true"}
    if botones:
        datos["reply_markup"] = {"inline_keyboard": botones}
    r = ac._tg("sendMessage", **datos)
    return r["result"]["message_id"] if r.get("ok") else None


def _boton(texto: str, dato: str) -> dict:
    return {"text": texto, "callback_data": dato}


# ── Resumen ────────────────────────────────────────────────────────────────────

def por_responder() -> tuple[list[dict], int]:
    """(correos que se atienden desde Telegram, cuántas consultas del público quedan solo en la cola)."""
    cfg, hoy = catalogos.get_agente_config(), f"{agente_contexto.hoy_lima():%Y-%m-%d}"
    docs = list(agente_db.correos_col.find(_ESPERA, {
        "de_nombre": 1, "de_email": 1, "asunto": 1, "resumen": 1, "prioridad": 1, "categoria": 1, "fecha": 1, "recordar_el": 1,
        "member_id": 1, "posible_member_id": 1, "datos_sensibles": 1, "datos_faltantes": 1, "respuesta_borrador": 1}))
    mios = [d for d in docs if ac.va_a_telegram(d, cfg)]
    for d in mios:
        d["recordado"] = bool(d.get("recordar_el") and d["recordar_el"] <= hoy)
    mios.sort(key=lambda d: d["fecha"], reverse=True)
    mios.sort(key=lambda d: (not d["recordado"], d.get("prioridad") != "alta", bool(d.get("recordar_el") and not d["recordado"])))
    return mios, len(docs) - len(mios)


def enviar_resumen(desde: int = 0, saludo: str = "") -> bool:
    docs, publico = por_responder()
    grupo = docs[desde:desde + MAX_LISTA]
    propuestas = ap.pendientes()
    preguntas = [p for p in propuestas if p["tipo"] == "vacio"]
    otras = len(propuestas) - len(preguntas)
    if not (docs or preguntas or otras or publico):
        if not saludo:
            _enviar("Todo al día: no hay correos por responder.")
        return False
    lineas = [f"{saludo}📬 {len(docs)} correo{'s' if len(docs) != 1 else ''} por responder" if docs else f"{saludo}📬 Sin correos por responder aquí"]
    for n, d in enumerate(grupo, desde + 1):
        marca = "⏰ " if d["recordado"] else "🔴 " if d.get("prioridad") == "alta" else ""
        listo = "falta un dato" if d.get("datos_faltantes") else "borrador listo" if d.get("respuesta_borrador") else "sin borrador"
        lineas.append(f"\n{n}. {marca}{d.get('de_nombre') or d.get('de_email')} · {d['fecha']:%d/%m} · {listo}\n{(d.get('resumen') or d.get('asunto') or '')[:170]}")
    if publico:
        lineas.append(f"\nEn la cola hay además {publico} consulta{'s' if publico != 1 else ''} del público.")
    numeros = [_boton(str(n), f"ag:ver:{d['_id']}") for n, d in enumerate(grupo, desde + 1)]
    botones = [numeros[i:i + 4] for i in range(0, len(numeros), 4)]
    if len(docs) > desde + MAX_LISTA:
        botones.append([_boton(f"Ver más ({len(docs) - desde - MAX_LISTA})", f"fq:lista:{desde + MAX_LISTA}")])
    if preguntas and not desde:
        botones.append([_boton(f"❓ Responder {len(preguntas)} pregunta{'s' if len(preguntas) != 1 else ''}", "fq:preguntas:")])
    if otras and not desde:
        botones.append([_boton(f"📚 Revisar {otras} FAQ{'s' if otras != 1 else ''}", "fq:faqs:")])
    if grupo:
        lineas.append("\nToca un número para ver el correo con su borrador.")
    return bool(_enviar("\n".join(lineas), botones))


def resumen_si_toca(cfg: dict | None = None) -> bool:
    """Desde el ciclo del agente: una vez al día, a partir de la hora elegida."""
    cfg = cfg or catalogos.get_agente_config()
    ahora = agente_contexto.hoy_lima()
    if cfg.get("telegram_avisos") == "cada_correo" or ahora.hour < int(cfg.get("telegram_hora") or 0):
        return False
    if not (ac.TELEGRAM_BOT_TOKEN and ac.TELEGRAM_CHAT_ID) or not agente_db.tomar_turno_resumen(f"{ahora:%Y-%m-%d}"):
        return False
    ac._tg("setMyCommands", commands=[{"command": k[1:], "description": v} for k, v in COMANDOS.items()])
    return enviar_resumen(saludo="Buenos días. " if ahora.hour < 12 else "Resumen de hoy. ")


# ── Botones de un correo ───────────────────────────────────────────────────────

def boton_correo(accion: str, doc: dict, usuario: str) -> str:
    cid = str(doc["_id"])
    if doc.get("estado") not in ("pendiente", "error"):
        return "Ese correo ya fue atendido."
    if accion == "ver":
        ac.avisar_telegram(doc)
        return ""
    if accion == "manana":
        dia = agente_contexto.hoy_lima() + timedelta(days=1)
        agente_db.actualizar(cid, {"recordar_el": f"{dia:%Y-%m-%d}"}, accion="recordar mañana", usuario=usuario)
        return "Saldrá primero en el resumen de mañana."
    if accion == "breve":
        ok, detalle, _ = ac.reescribir(cid, "Hazlo más breve: solo lo indispensable, sin perder ningún dato, enlace ni pedido.", usuario, ensena=False)
        if not ok:
            return f"No se pudo: {detalle}"
        ac._cerrar_telegram(doc, "✂️ Hay una versión más breve abajo")
        ac.avisar_telegram(agente_db.get_correo(cid))
    return ""


# ── Preguntas y propuestas de FAQs ─────────────────────────────────────────────

def _con_mensaje(p: dict, texto: str, botones: list) -> None:
    msg_id = _enviar(texto, botones)
    if msg_id:
        ap.propuestas_col.update_one({"_id": ObjectId(p["_id"])}, {"$set": {"telegram_msg_id": msg_id}})


def _cerrar(msg_id: int | None, texto: str) -> None:
    if msg_id:
        ac._tg("editMessageReplyMarkup", chat_id=ac.TELEGRAM_CHAT_ID, message_id=msg_id, reply_markup={"inline_keyboard": [[_boton(texto, "noop")]]})


def siguiente(preguntas: bool, saltadas: int = 0) -> None:
    """Manda la siguiente pregunta (o propuesta de FAQ) por decidir."""
    filas = [p for p in ap.pendientes() if (p["tipo"] == "vacio") == preguntas]
    if saltadas >= len(filas):
        _enviar(("No quedan preguntas por responder." if preguntas else "No quedan FAQs por revisar.") if not filas else "Esas eran todas.")
        return
    p, cual = filas[saltadas], "preguntas" if preguntas else "faqs"
    saltar = [_boton("Siguiente", f"fq:{cual}:{saltadas + 1}")] if len(filas) > saltadas + 1 else []
    if preguntas:
        n = len(p["esperan"])
        _con_mensaje(p, f"❓ {p['pregunta']}\n\n{p.get('motivo') or ''}\n"
                     + (f"\n{n} correo{'s' if n != 1 else ''} espera{'n' if n != 1 else ''} esta respuesta.\n" if n else "")
                     + "\n✏️ Responde a este mensaje: queda como FAQ y rehago esos borradores.",
                     [[_boton("Descartar", f"fq:no:{p['_id']}"), *saltar]])
        return
    titulo = "📚 Mejora de una FAQ" if p["tipo"] == "mejora" else "📚 FAQ nueva"
    if (p.get("actual") or {}).get("autorizada"):
        titulo += " que responde sola"
    _con_mensaje(p, f"{titulo}\n\n{p['pregunta']}\n\n{p['respuesta'][:3000]}\n\nPor qué: {p.get('motivo') or '—'}\n\n"
                 "✏️ Si quieres cambiarla, responde a este mensaje con el texto corregido y lo guardo así.",
                 [[_boton("✅ Guardar", f"fq:si:{p['_id']}"), _boton("Descartar", f"fq:no:{p['_id']}"), *saltar]])


def _guardar(p: dict, respuesta: str, usuario: str) -> str:
    """Guarda la FAQ (una que ya respondía sola lo sigue haciendo; una nueva, nunca) y rehace lo que esperaba."""
    pid = str(p["_id"])
    actual = agente_db.db.faqs.find_one({"_id": ObjectId(p["faq_id"]), "active": True}, {"autorizada": 1}) if p.get("faq_id") else None
    ap.aprobar(pid, p["pregunta"], respuesta, p.get("categoria") or "", bool((actual or {}).get("autorizada")), usuario)
    catalogos.invalidar()
    _cerrar(p.get("telegram_msg_id"), "✅ Guardada")
    hechos = ac.destrabar(pid, usuario)
    if hechos:
        numeros = [_boton(f"Ver {n}", f"ag:ver:{cid}") for n, cid in enumerate(hechos[:8], 1)]
        _enviar(f"FAQ guardada y {len(hechos)} borrador{'es rehechos' if len(hechos) != 1 else ' rehecho'}. Revísalos antes de enviar.",
                [numeros[i:i + 4] for i in range(0, len(numeros), 4)])
    return "FAQ guardada."


def boton_faqs(datos: str, usuario: str) -> str:
    _, accion, valor = (datos.split(":", 2) + ["", ""])[:3]
    if accion == "lista":
        enviar_resumen(int(valor) if valor.isdigit() else 0)
        return ""
    if accion in ("preguntas", "faqs"):
        siguiente(accion == "preguntas", int(valor) if valor.isdigit() else 0)
        return ""
    p = ap.propuestas_col.find_one({"_id": ObjectId(valor), "estado": "pendiente"}) if ObjectId.is_valid(valor) else None
    if not p:
        return "Eso ya fue atendido."
    if accion == "no":
        ap.descartar(valor, usuario)
        catalogos.invalidar()
        _cerrar(p.get("telegram_msg_id"), "Descartada")
        aviso = "Descartada."
    elif accion == "si" and p["tipo"] != "vacio":
        aviso = _guardar(p, p["respuesta"], usuario)
    else:
        return ""
    if any((x["tipo"] == "vacio") == (p["tipo"] == "vacio") for x in ap.pendientes()):
        siguiente(p["tipo"] == "vacio")
    return aviso


def respuesta_a_pregunta(msg_id: int, texto: str) -> bool:
    """True si el mensaje al que se respondió era una pregunta o una propuesta de FAQ."""
    p = ap.propuestas_col.find_one({"telegram_msg_id": msg_id})
    if not p:
        return False
    if p["estado"] != "pendiente":
        _enviar("Eso ya fue atendido.")
        return True
    try:
        aviso = _guardar(p, texto.strip(), "Telegram")
    except ValueError as e:
        aviso = str(e)
    _enviar(aviso)
    return True


def comando(texto: str) -> bool:
    cmd = (texto.strip().split() or [""])[0].lower().split("@")[0]
    if cmd not in COMANDOS:
        return False
    if cmd == "/correos":
        enviar_resumen()
    else:
        siguiente(cmd == "/preguntas")
    return True
