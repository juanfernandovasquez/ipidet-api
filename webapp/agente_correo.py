"""
Agente de correos: corre dentro de la web (scheduler.run_agente_correo_scheduler).

Lee dos buzones (GMAIL_ADDRESS, la principal, y GMAIL_ADDRESS_2, administración). Cada correo
guarda la cuenta a la que llegó (`cuenta`) y la cuenta desde la que se responde
(`cuenta_respuesta`), que se elige por categoría: lo delicado (config `categorias_cuenta_2`)
sale desde administración y nunca solo; el resto, desde la principal.

Ciclo (`ciclo()`):
  1. Lee los correos nuevos del INBOX de cada cuenta desde el último UID guardado en la base.
  2. Filtra sin gastar API: remitentes bloqueados, correos automáticos y remitentes internos.
  3. Analiza el resto con Claude (agente_ia) usando el conocimiento de la plataforma y el hilo.
  4. Deja el borrador en la cola (/inbox). En modo automático envía solo lo que cumple
     todas las condiciones de `_motivos_para_no_enviar_solo`.
  5. Reintenta los análisis fallidos y marca los pendientes que el equipo ya respondió en Gmail.

Un candado en la base (agente_db.reservar_ciclo) garantiza un solo ciclo a la vez, aunque
corran la web y main.py en paralelo.
"""
import hashlib
import html as _html
import json
import logging
import os
import re
import smtplib
import time
import urllib.error
import urllib.request
import base64
import threading
from datetime import datetime, timedelta, timezone
from email.utils import formataddr, getaddresses

import requests
from bson import ObjectId

from config import catalogos
from config.settings import (
    ADMIN_FORWARD_EMAIL, BREVO_API_KEY, BREVO_FROM_EMAIL, BREVO_FROM_NAME,
    GMAIL_ADDRESS, GMAIL_ADDRESS_2, GMAIL_APP_PASSWORD, GMAIL_APP_PASSWORD_2, PORTAL_API_BASE, SECRET_KEY,
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
)
from gmail.client import GmailClient, detectar_automatico, email_de, parsear
from webapp import (agente_aprendizaje, agente_consultas, agente_contexto, agente_db, agente_ia, agente_saber,
                    firmas_correo, formato_correo, mailer)

logger = logging.getLogger("agente_correo")

_PRIORIDAD_ORDEN = {"alta": 0, "media": 1, "baja": 2}
_MARCADOR = re.compile(r"\[\s*COMPLETAR", re.I)
_LIMA = timezone(timedelta(hours=-5))


# ── Cuentas ────────────────────────────────────────────────────────────────────

def cuentas() -> dict[str, str]:
    """{correo: contraseña de aplicación} de los buzones que lee el agente; el primero es el principal."""
    pares = [(GMAIL_ADDRESS, GMAIL_APP_PASSWORD), (GMAIL_ADDRESS_2, GMAIL_APP_PASSWORD_2)]
    return {e.strip().lower(): p for e, p in pares if e and p}


def cuenta_principal() -> str:
    return (GMAIL_ADDRESS or "").strip().lower()


def cuenta_2() -> str:
    """La cuenta de administración (temas delicados), si está configurada."""
    c = (GMAIL_ADDRESS_2 or "").strip().lower()
    return c if c in cuentas() else ""


def cuenta_de(doc: dict) -> str:
    """Buzón al que llegó el correo (los anteriores a la multicuenta llegaron a la principal)."""
    return (doc.get("cuenta") or cuenta_principal()).lower()


def cuenta_respuesta(doc: dict) -> str:
    """Cuenta desde la que sale la respuesta; si no está configurada, la que lo recibió."""
    c = (doc.get("cuenta_respuesta") or "").lower()
    return c if c in cuentas() else cuenta_de(doc)


def elegir_cuenta_respuesta(cfg: dict, categoria: str, recibida: str) -> str:
    if cuenta_2() and categoria in (cfg.get("categorias_cuenta_2") or []):
        return cuenta_2()
    if categoria in ("interno", "automatico"):
        return recibida
    return cuenta_principal() or recibida


def _gmail(cuenta: str = "") -> GmailClient:
    todas = cuentas()
    if not todas:
        raise RuntimeError("Faltan GMAIL_ADDRESS y GMAIL_APP_PASSWORD en el entorno del servidor.")
    cuenta = (cuenta or cuenta_principal()).lower()
    if cuenta not in todas:
        raise RuntimeError(f"La cuenta {cuenta} no está configurada en el servidor.")
    return GmailClient(cuenta, todas[cuenta])


def direcciones_propias() -> set[str]:
    org = catalogos.get_organizacion()
    return {e.strip().lower() for e in (*cuentas(), GMAIL_ADDRESS, GMAIL_ADDRESS_2, BREVO_FROM_EMAIL,
                                        org.get("email"), ADMIN_FORWARD_EMAIL) if e}


def retroceder(recientes: int) -> None:
    """«Probar con correos recientes»: vuelve a leer los últimos N de cada buzón (los ya registrados no se repiten)."""
    for cuenta, clave in cuentas().items():
        max_uid, validez = GmailClient(cuenta, clave).max_uid()
        agente_db.set_estado_cuenta(cuenta, ultimo_uid=max(0, max_uid - min(recientes, 50)), uidvalidity=validez)


def url_plataforma() -> str:
    return (os.getenv("RENDER_EXTERNAL_URL") or PORTAL_API_BASE or "").rstrip("/")


# ── Ciclo ──────────────────────────────────────────────────────────────────────

def ciclo(forzar: bool = False) -> dict:
    cfg = catalogos.get_agente_config()
    if not cfg.get("activo") and not forzar:
        return {"omitido": "El agente está apagado."}
    if not agente_db.reservar_ciclo():
        return {"omitido": "Ya hay una revisión en curso."}

    resumen = {"nuevos": 0, "analizados": 0, "sin_respuesta": 0, "enviados_solos": 0, "errores": 0}
    ahora = datetime.now(timezone.utc)
    try:
        agente_db.asegurar_indices()
        agente_db.liberar_envios_trabados()
        agente_db.liberar_analisis_trabados()
        if not cuentas():
            raise RuntimeError("Faltan GMAIL_ADDRESS y GMAIL_APP_PASSWORD en el entorno del servidor.")
        clientes = {c: GmailClient(c, p) for c, p in cuentas().items()}
        cache: dict = {}
        errores, pendientes = [], 0
        for cuenta, gmail in clientes.items():
            try:
                pendientes += _leer_cuenta(gmail, cfg, cache, resumen)
            except Exception as e:
                # Un buzón caído (contraseña cambiada, Gmail no responde) no detiene al otro.
                logger.exception("Agente de correos: no se pudo leer %s", cuenta)
                agente_db.set_estado_cuenta(cuenta, ultimo_error=str(e)[:300])
                errores.append(f"{cuenta}: {e}")

        for doc in agente_db.para_reintentar():
            if cache.get("api_no_disponible"):
                break
            gmail = clientes.get(cuenta_de(doc))
            if gmail:
                resultado = reprocesar(str(doc["_id"]), gmail=gmail, cache=cache)
                resumen[resultado] = resumen.get(resultado, 0) + 1

        try:  # avisos de no entrega que quedaron sin aplicar (llegaron antes o falló la revisión)
            rebotes = revisar_rebotes_anteriores(limite=40, clientes=clientes)
            if rebotes["procesados"]:
                resumen["rebotes_aplicados"] = rebotes["procesados"]
        except Exception:
            logger.exception("Agente de correos: no se pudieron revisar los avisos de no entrega")

        try:  # avisos de abono de Niubiz que no pasaron por la cola: una búsqueda al día
            from webapp import bancos_niubiz
            niubiz = bancos_niubiz.revisar_si_toca(clientes=clientes)
            if niubiz and niubiz["nuevos"]:
                resumen["avisos_niubiz"] = niubiz["nuevos"]
        except Exception:
            logger.exception("Agente de correos: no se pudieron revisar los avisos de Niubiz")

        try:  # borradores que se pidió rehacer y quedaron a medias (reinicio del servidor)
            rehechos = rehacer_marcados(limite=10, clientes=clientes, cache=cache)
            if rehechos:
                resumen["rehechos"] = rehechos
        except Exception:
            logger.exception("Agente de correos: no se pudieron rehacer los borradores marcados")

        for cuenta, gmail in clientes.items():
            _verificar_respondidos_en_gmail(gmail, cuenta == cuenta_principal())
            try:
                resumen["postulantes_al_dia"] = resumen.get("postulantes_al_dia", 0) + _anotar_enviados(gmail)
            except Exception:
                logger.exception("Agente de correos: no se pudieron leer los enviados de %s", cuenta)
        try:  # lo que el equipo contestó en Gmail: ejemplos y materia prima de las FAQs
            agente_aprendizaje.recuperar_respuestas(clientes, direcciones_propias(), cuenta_de)
            aprendido = agente_aprendizaje.aprender_si_toca(cfg)
            if aprendido and aprendido["propuestas"]:
                resumen["faqs_propuestas"] = aprendido["propuestas"]
        except Exception:
            logger.exception("Agente de correos: no se pudo aprender de las respuestas del equipo")
        try:  # lo que falta en varios borradores, en una sola pregunta para el equipo; y el resumen del día
            if not cache.get("api_no_disponible"):
                preguntas = agente_aprendizaje.preguntar_al_equipo()
                if preguntas["preguntas"]:
                    resumen["preguntas"] = preguntas["preguntas"]
        except Exception:
            logger.exception("Agente de correos: no se pudieron agrupar los datos que faltan")
        try:
            from webapp import agente_telegram
            agente_telegram.resumen_si_toca(cfg)
        except Exception:
            logger.exception("Agente de correos: no se pudo enviar el resumen de Telegram")
        error = "; ".join(filter(None, [cache.get("api_no_disponible"), *errores]))[:500] or None
        agente_db.liberar_ciclo(ultima_revision=ahora, ultimo_error=error, ultimo_resumen=resumen,
                                pendientes_en_inbox=pendientes)
    except Exception as e:
        logger.exception("Agente de correos: ciclo fallido")
        agente_db.liberar_ciclo(ultima_revision=ahora, ultimo_error=str(e)[:500], ultimo_resumen=resumen)
        resumen["error"] = str(e)
    return resumen


def _leer_cuenta(gmail: GmailClient, cfg: dict, cache: dict, resumen: dict) -> int:
    """Procesa los correos nuevos de un buzón. Devuelve cuántos quedan sin leer (tope por ciclo)."""
    cuenta = gmail.address
    estado = agente_db.get_estado_cuenta(cuenta, principal=cuenta == cuenta_principal())
    max_uid, validez = gmail.max_uid()
    ultimo = estado.get("ultimo_uid")
    if ultimo is None or (estado.get("uidvalidity") and estado.get("uidvalidity") != validez):
        # Primera vez (o Gmail renumeró): se empieza desde ahora, sin procesar el histórico.
        ultimo = max_uid
        agente_db.set_estado_cuenta(cuenta, ultimo_uid=max_uid, uidvalidity=validez)

    mensajes, _ = gmail.nuevos(int(ultimo), int(cfg.get("max_por_ciclo") or 15))
    agente_db.set_estado_cuenta(cuenta, ultimo_uid=int(ultimo))
    for msg in mensajes:
        msg["cuenta"] = cuenta
        resultado = procesar_mensaje(gmail, msg, cfg, cache)
        if resultado:
            resumen["nuevos"] += 1
            resumen[resultado] = resumen.get(resultado, 0) + 1
        agente_db.set_estado_cuenta(cuenta, ultimo_uid=msg["uid"])
    agente_db.set_estado_cuenta(cuenta, uidvalidity=validez, ultima_revision=datetime.now(timezone.utc), ultimo_error=None)
    return max(0, max_uid - int(ultimo) - len(mensajes))


def _filtro_previo(msg: dict, cfg: dict) -> tuple[str, str] | None:
    """(categoría, motivo) si el correo no necesita análisis ni respuesta."""
    de = msg.get("de_email", "")
    if agente_db.coincide(de, agente_db.patrones_bloqueados() + list(cfg.get("remitentes_ignorar") or [])):
        return "automatico", "Remitente bloqueado o en la lista para ignorar"
    if not agente_db.coincide(de, list(cfg.get("remitentes_permitidos") or [])):
        motivo = detectar_automatico(msg)
        if motivo:
            return "automatico", motivo
    if agente_db.coincide(de, list(cfg.get("remitentes_internos") or [])):
        return "interno", "Remitente interno: el agente no responde conversaciones del equipo"
    return None


# ── Rebotes: avisos de no entrega que llegan a los buzones de Gmail ───────────
_Q_AVISOS_REBOTE = {"$or": [
    {"de_email": {"$regex": r"^(mailer-daemon|postmaster|mail-?daemon)@", "$options": "i"}},
    {"asunto": {"$regex": r"^(undeliverable|undelivered|no se puede entregar|delivery status notification|"
                          r"mail delivery failed|returned mail|failure notice|delivery failure|"
                          r"no entregado|entrega fallida|mensaje no entregado)", "$options": "i"}},
]}


def aplicar_rebote(rebote: dict) -> dict:
    """Marca en socios y Público cada dirección que el aviso da por fallida (ver db.registrar_rebote).
    Los avisos de demora no tocan nada: el servidor todavía reintenta."""
    propias = direcciones_propias()
    original = (rebote or {}).get("original_de") or ""
    if original and original not in propias:
        return {"omitido": f"El correo devuelto no salió de IPIDET ({original})", "resultados": []}
    from webapp import db as pdb
    resultados = []
    for d in (rebote or {}).get("destinatarios") or []:
        if d.get("tipo") not in ("hard", "soft") or d.get("email") in propias:
            resultados.append({**d, "socios": [], "publico": []})
            continue
        r = pdb.registrar_rebote(d["email"], d["tipo"], d.get("motivo") or d.get("status") or "", origen="gmail")
        resultados.append({**d, **r})
    return {"resultados": resultados}


def resumen_rebote(res: dict) -> str:
    if res.get("omitido"):
        return f"Aviso de no entrega ignorado: {res['omitido']}"
    partes = []
    for r in res.get("resultados") or []:
        if r.get("tipo") == "delayed":
            partes.append(f"{r['email']}: entrega demorada (el servidor sigue intentando)")
            continue
        que = "no existe o no recibe correos" if r.get("tipo") == "hard" else "buzón lleno"
        destinos = []
        for s in r.get("socios") or []:
            if r.get("tipo") != "hard":
                destinos.append(f"socio {s['member_id']}: " + (
                    f"ahora usa {s['nuevo_principal']}" if s.get("era_principal") and s.get("nuevo_principal")
                    else "anotado; no tiene otro email" if s.get("era_principal") else "anotado"))
            elif s.get("nuevo_principal") and s.get("era_principal"):
                destinos.append(f"socio {s['member_id']}: inhabilitado; ahora usa {s['nuevo_principal']}")
            elif s.get("era_principal"):
                destinos.append(f"socio {s['member_id']}: inhabilitado; no le queda otro email")
            else:
                destinos.append(f"socio {s['member_id']}: email alternativo inhabilitado")
        if r.get("publico"):
            destinos.append("Público: " + ("ya no recibe comunicaciones" if r.get("tipo") == "hard" else "anotado"))
        partes.append(f"{r['email']} {que} → " + ("; ".join(destinos) if destinos else "no está en la base"))
    return "Rebote. " + " | ".join(partes) if partes else "Aviso de no entrega sin direcciones legibles"


def _registrar_aviso_rebote(correo_id: str, rebote: dict) -> None:
    res = aplicar_rebote(rebote)
    resumen = resumen_rebote(res)
    agente_db.guardar_analisis(correo_id, {
        "categoria": "automatico", "prioridad": "baja", "prioridad_orden": 2, "requiere_respuesta": False,
        "accion": "ignorar", "resumen": resumen, "motivo": resumen, "filtrado_sin_ia": True,
    }, "ignorado", detalle=resumen)
    agente_db.actualizar(correo_id, {"rebote": res, "rebote_revisado": True})


def revisar_rebotes_anteriores(limite: int = 20, clientes: dict | None = None) -> dict:
    """Relee de Gmail los avisos de no entrega que quedaron sin aplicar y los aplica (por tandas).
    Lo hace solo cada ciclo del agente; «Revisar avisos» en Rebotes lo adelanta. Una conexión por buzón."""
    q = {**_Q_AVISOS_REBOTE, "rebote_revisado": {"$ne": True}}
    procesados, aplicados, errores = 0, [], []
    por_cuenta: dict[str, list] = {}
    for doc in agente_db.correos_col.find(q, {"cuenta": 1, "gm_msgid": 1}).sort("fecha", 1).limit(limite):
        por_cuenta.setdefault(cuenta_de(doc), []).append(doc)
    for cuenta, docs in por_cuenta.items():
        try:
            gmail = (clientes or {}).get(cuenta) or _gmail(cuenta)
            crudos = gmail.originales([d.get("gm_msgid") or "" for d in docs])
        except Exception as e:
            logger.exception("Rebotes: no se pudo leer %s", cuenta)
            errores.append(f"{cuenta}: {e}")
            continue  # sin conexión o cuenta sin configurar: se reintenta en el próximo ciclo
        for doc in docs:
            cid, raw = str(doc["_id"]), crudos.get(doc.get("gm_msgid") or "")
            procesados += 1
            rebote = parsear(raw).get("rebote") if raw else None
            if not rebote:
                agente_db.actualizar(cid, {"rebote_revisado": True,
                                           "rebote": {"omitido": "No está en Gmail" if not raw else "Sin direcciones fallidas"}})
                continue
            _registrar_aviso_rebote(cid, rebote)
            aplicados.append(resumen_rebote(agente_db.get_correo(cid).get("rebote") or {}))
    return {"procesados": procesados, "pendientes": agente_db.correos_col.count_documents(q),
            "resumenes": aplicados, "error": "; ".join(errores)}


def procesar_mensaje(gmail: GmailClient, msg: dict, cfg: dict, cache: dict) -> str | None:
    if msg.get("de_email") in direcciones_propias():
        return None
    correo_id = agente_db.registrar_recibido(msg)
    if not correo_id:
        return None  # ya estaba en la cola

    if msg.get("rebote"):  # aviso de no entrega: se marca el email y no se responde
        try:
            _registrar_aviso_rebote(correo_id, msg["rebote"])
            return "sin_respuesta"
        except Exception:  # sigue como cualquier correo automático; «Revisar avisos» lo reintenta
            logger.exception("Agente de correos: no se pudo aplicar el rebote %s", correo_id)

    try:  # aviso de abono de Niubiz: va a Bancos y queda atendido (sin IA ni respuesta)
        from webapp import bancos_niubiz
        if bancos_niubiz.desde_la_cola(msg, correo_id):
            return "sin_respuesta"
    except Exception:  # sigue como cualquier correo; la revisión diaria lo vuelve a intentar
        logger.exception("Agente de correos: no se pudo registrar el aviso de Niubiz %s", correo_id)

    filtrado = _filtro_previo(msg, cfg)
    if filtrado:
        categoria, motivo = filtrado
        agente_db.guardar_analisis(correo_id, {
            "categoria": categoria, "prioridad": "baja", "prioridad_orden": 2,
            "requiere_respuesta": False, "accion": "ignorar", "resumen": motivo, "motivo": motivo,
            "filtrado_sin_ia": True,
        }, "ignorado", detalle=motivo)
        return "sin_respuesta"
    try:
        return _analizar(gmail, agente_db.get_correo(correo_id), msg.get("adjuntos", []), cfg, cache)
    except Exception as e:
        logger.exception("Agente de correos: error analizando %s", msg.get("asunto"))
        agente_db.marcar_error(correo_id, f"Error inesperado: {e}")
        return "errores"


def _conocimiento(cache: dict) -> tuple[str, dict]:
    """(texto del prompt, fuentes autorizadas). Se arma una vez por ciclo."""
    if "conocimiento" not in cache:
        cache["conocimiento"] = agente_contexto.conocimiento()
    return cache["conocimiento"]


def _agregar_ejemplos(contexto: dict, doc: dict, cache: dict) -> None:
    """Cómo respondió el equipo consultas parecidas. Si falla, el correo se analiza igual."""
    try:
        if "ejemplos" not in cache:
            cache["ejemplos"] = agente_saber.Ejemplos()
        parecidos = cache["ejemplos"].parecidos(doc)
    except Exception:
        logger.exception("Agente de correos: no se pudieron leer los ejemplos")
        return
    if parecidos:
        contexto["ejemplos_de_respuestas_del_equipo"] = parecidos


def _hilo(gmail: GmailClient, doc: dict) -> list[dict]:
    try:
        return gmail.hilo(doc.get("gm_thrid", ""), excluir_msgid=doc.get("gm_msgid", ""))
    except Exception as e:
        logger.warning("No se pudo leer el hilo de %s: %s", doc.get("asunto"), e)
        return []


def _analizar(gmail: GmailClient, doc: dict, adjuntos: list[dict], cfg: dict, cache: dict, rehacer: bool = False) -> str:
    """`rehacer`: solo pone al día el borrador de un pendiente: ni avisa por Telegram ni sale solo."""
    correo_id = str(doc["_id"])
    # Si Gmail no contesta, vale la conversación que ya se había leído.
    hilo = _hilo(gmail, doc) or [{"de": m.get("de"), "fecha": m.get("fecha"), "cuerpo": m.get("texto")} for m in doc.get("hilo_previo") or []]
    contexto, vinculos = agente_contexto.remitente(doc, hilo)
    _agregar_ejemplos(contexto, doc, cache)
    texto_conocimiento, fuentes = _conocimiento(cache)
    consultas = agente_consultas.Consultas(doc)
    try:
        analisis, uso = agente_ia.analizar(doc, contexto, adjuntos, texto_conocimiento, cuenta_de(doc), consultas=consultas)
    except agente_ia.AgenteIAError as e:
        agente_db.marcar_error(correo_id, str(e), contar_intento=not e.transitorio)
        if e.transitorio:
            cache["api_no_disponible"] = str(e)
        return "errores"

    respuesta = (analisis.get("respuesta") or "").strip()
    estado = "pendiente" if analisis.get("requiere_respuesta") and analisis.get("accion") != "ignorar" else "ignorado"
    if estado == "ignorado" and analisis.get("categoria") == "critico":
        estado = "pendiente"        # un reclamo nunca se da por cerrado sin que lo vea una persona
    evento_id = analisis.get("evento_id")
    if evento_id and not re.fullmatch(r"[0-9a-f]{24}", evento_id):
        evento_id = None
    propias = direcciones_propias()
    # A veces cita como fuente algo que no lo es («VIGENTE HOY»): se quita, y ya no cuenta como respaldado del todo.
    citadas = analisis.get("fuentes_usadas") or []
    titulos = _titulos_de_fuentes(citadas, fuentes)
    if len(titulos) < len(set(citadas)):
        analisis["fuentes_usadas"], analisis["solo_fuentes_autorizadas"] = list(titulos), False
    campos = {
        **{k: analisis.get(k) for k in ("categoria", "prioridad", "requiere_respuesta", "accion",
                                         "fuentes_usadas", "solo_fuentes_autorizadas", "datos_sensibles",
                                         "puede_enviarse_sin_revision", "confianza", "resumen", "motivo",
                                         "datos_faltantes")},
        # Usó la cuenta del socio (solo lectura): siempre sensible y nunca sale sola.
        "uso_cuenta_del_remitente": bool(vinculos.get("uso_cuenta_socio") and analisis.get("uso_cuenta_del_remitente")),
        "exasociado": bool(vinculos.get("exasociado")),
        "tramites_propios": bool(vinculos.get("tramites_propios")),
        "fuentes_titulos": titulos,
        # Consultas de solo lectura a la plataforma: lo que salga de ahí siempre lo revisa el equipo.
        "consultas_usadas": consultas.usadas,
        "prioridad_orden": _PRIORIDAD_ORDEN.get(analisis.get("prioridad"), 1),
        "respuesta_borrador": respuesta,
        "borrador_original": respuesta,
        "evento_id": evento_id,
        "member_id": vinculos.get("member_id"),
        "posible_member_id": vinculos.get("posible_member_id"),
        "prospecto_id": vinculos.get("prospecto_id"),
        "asistente_de": vinculos.get("asistente_de") or [],
        "contacto": {k: (v or "").strip()[:120] for k, v in (analisis.get("contacto") or {}).items()},
        "hilo_previo": [{"de": m.get("de"), "fecha": m.get("fecha"), "texto": (m.get("cuerpo") or "")[:1500]} for m in hilo],
        "hilo_con_equipo": any(email_de(m.get("de", "")) in propias for m in hilo),
        "uso": uso,
        "analizado_at": datetime.now(timezone.utc),
        "error": None,
    }
    if not doc.get("respuesta_cc"):     # la asistente del socio, ya puesta en CC: el equipo la ve y la puede quitar
        from webapp import asistentes
        copias = asistentes.sumar_copias(doc.get("de_email") or "", None)
        if copias:
            campos["respuesta_cc"] = copias
    if campos["uso_cuenta_del_remitente"]:
        campos["datos_sensibles"] = True
    if not doc.get("cuenta_respuesta_manual"):
        campos["cuenta_respuesta"] = elegir_cuenta_respuesta(cfg, analisis.get("categoria"), cuenta_de(doc))
    motivos: list[str] = []
    if rehacer:
        motivos = ["Se rehízo el borrador de un correo que ya esperaba al equipo"]
    elif estado == "pendiente":
        motivos, verificacion, uso_verificacion = evaluar_envio_auto(cfg, {**doc, **campos}, fuentes)
        campos["verificacion"] = verificacion
        if uso_verificacion:
            uso["costo_usd"] = round(uso["costo_usd"] + uso_verificacion["costo_usd"], 5)
    campos["envio_auto_bloqueado_por"] = motivos
    agente_db.guardar_analisis(correo_id, campos, estado, detalle=analisis.get("resumen") or "")
    matricular(correo_id, cfg)
    _novedad_de_postulante(correo_id, analisis)

    if estado == "pendiente" and not motivos:
        ok, _ = enviar_respuesta(correo_id, respuesta, usuario="agente", automatico=True, gmail=gmail)
        if ok:
            doc = agente_db.get_correo(correo_id)
            if va_a_telegram(doc, cfg):
                avisar_telegram_enviado_solo(doc)
            return "enviados_solos"
    if estado == "pendiente" and not rehacer:
        doc = agente_db.get_correo(correo_id)
        if se_avisa_al_momento(doc, cfg):
            avisar_telegram(doc)
    return "analizados" if estado == "pendiente" else "sin_respuesta"


def _titulos_de_fuentes(ids: list[str], autorizadas: dict) -> dict:
    """{id: título} de lo que usó: fuentes autorizadas y FAQs de «solo borradores»."""
    titulos = {f: autorizadas[f]["titulo"] for f in ids if f in autorizadas}
    otras = [ObjectId(f[4:]) for f in ids if f not in titulos and re.fullmatch(r"faq:[0-9a-f]{24}", f)]
    if otras:
        titulos.update({f"faq:{f['_id']}": f.get("question", "") for f in agente_db.db.faqs.find({"_id": {"$in": otras}}, {"question": 1})})
    return titulos


# ── Público y Postulantes ──────────────────────────────────────────────────────

def _sin_tildes(texto: str) -> str:
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFD", (texto or "").strip().lower())
                   if unicodedata.category(ch) != "Mn")


def datos_para_publico(doc: dict, titulo_evento: str = "") -> dict:
    """Ficha de Público a partir de lo que el agente leyó en el correo o la firma.
    Los correos analizados antes de que el agente extrajera el contacto usan el nombre visible."""
    from webapp import db as pdb
    contacto = doc.get("contacto") or {}
    nombre, apellido = contacto.get("nombre", ""), contacto.get("apellido", "")
    if not nombre and not apellido:
        visible = (doc.get("de_nombre") or "").strip().strip('"')
        if visible and "@" not in visible:
            partes = visible.split()
            nombre, apellido = " ".join(partes[:1]), " ".join(partes[1:])
    # Vocabulario del padrón: «Contadora» o «Abogada» se reconocen como «Contador», «Abogado».
    raiz = lambda t: re.sub(r"[ao]$", "", _sin_tildes(t))   # quita la vocal de género final
    titulos = {raiz(t): t for t in pdb.get_member_titulos() if len(t) > 4}
    profesion = contacto.get("profesion", "")
    return {
        "nombre": nombre.title() if nombre.isupper() else nombre,
        "apellido": apellido.title() if apellido.isupper() else apellido,
        "celular": contacto.get("celular", ""), "empresa": contacto.get("empresa", ""),
        "ciudad": contacto.get("ciudad", ""),
        "titulo": titulos.get(raiz(profesion), profesion) if len(profesion) > 4 else profesion,
        "notas": f"Cargo: {contacto['cargo']}" if contacto.get("cargo") else "",
        "estado": catalogos.ESTADO_PUBLICO_POR_CATEGORIA.get(doc.get("categoria"), "nuevo"),
        "tags": [titulo_evento] if titulo_evento else [],
    }


def _titulo_evento(doc: dict) -> str:
    from webapp import db as pdb
    if doc.get("evento_id") and re.fullmatch(r"[0-9a-f]{24}", doc["evento_id"]):
        ev = pdb.eventos_col.find_one({"_id": pdb.ObjectId(doc["evento_id"])}, {"titulo": 1})
        return (ev or {}).get("titulo", "")
    return ""


def registrar_remitente(correo_id: str, *, usuario: str = "agente", datos: dict | None = None,
                        estado: str = "", tags: list | None = None, postular: bool = False) -> dict:
    """ÚNICO camino para pasar a quien escribió a Público y, si quiere asociarse, a Postulantes.
    Lo usan el agente (`matricular`, automático) y los botones de la cola («Agregar a Público», «Pasar a
    Postulantes»); antes cada uno lo hacía a su manera.

    Orden: 1) quien es socio (o una dirección de IPIDET) no entra; 2) ficha de Público: se crea o se completa
    (nunca se pisa lo que cargó el equipo); 3) se le unen todos sus correos; 4) si quiere asociarse, se abre su
    postulación en la convocatoria que corresponde, o se le suma el correo a la que ya tiene abierta.
    El estado «postulante» de Público lo pone SOLO una postulación abierta (`crear_postulacion`), así nunca
    queda alguien «postulante» sin postulación. Lanza ValueError con un mensaje para el equipo."""
    from webapp import db as pdb
    doc = agente_db.get_correo(correo_id)
    if not doc:
        raise ValueError("No se encontró el correo")
    email = (doc.get("de_email") or "").strip().lower()
    if not email:
        raise ValueError("El correo no tiene la dirección del remitente")
    if email in direcciones_propias():
        raise ValueError("Es una dirección de IPIDET")
    socio = pdb._socio_con_email(email)
    if doc.get("member_id") or socio:
        raise ValueError(f"Quien escribió ya es socio ({(socio or {}).get('member_id') or doc.get('member_id')}): "
                         "su ficha está en el padrón, no en Público")
    if estado == "postulante":
        postular, estado = True, ""
    existente = (pdb.publico_col.find_one({"_id": pdb.ObjectId(doc["prospecto_id"])}, {"estado": 1})
                 if pdb.ObjectId.is_valid(doc.get("prospecto_id") or "") else None) \
        or pdb.ficha_publico_de(email, {"estado": 1})
    if existente and existente.get("estado") == "convertido":
        raise ValueError("Esta persona ya se convirtió en socio")
    if existente and estado and pdb.postulacion_abierta(str(existente["_id"])):
        estado = ""   # con una postulación abierta, su estado en Público lo manda la postulación
    datos = datos or datos_para_publico(doc, _titulo_evento(doc))
    if not existente and not estado:
        estado = "nuevo" if postular else datos.get("estado", "nuevo")
        if estado == "postulante":
            estado = "nuevo"
    prospecto_id, creado = pdb.guardar_prospecto_desde_correo(
        email, datos, estado, datos.get("tags", []) if tags is None else tags,
        fuente_detalle=f"«{doc.get('asunto') or 'sin asunto'}»", prospecto_id=doc.get("prospecto_id") or "")
    agente_db.vincular_prospecto(email, prospecto_id, usuario)
    res = {"prospecto_id": prospecto_id, "publico_creado": creado, "por": usuario,
           "fecha": datetime.now(timezone.utc)}
    if postular:
        postulante_id, creada = pdb.crear_postulacion(
            prospecto_id, origen="correo", usuario=usuario, correo_id=correo_id,
            detalle=f"Correo: {doc.get('asunto') or ''}".strip())
        res.update({"postulante_id": postulante_id, "postulacion_creada": creada})
    agente_db.actualizar(correo_id, {"matriculado": res})
    return res


def matricular(correo_id: str, cfg: dict | None = None) -> dict:
    """Paso automático tras analizar un correo: si es una consulta (evento, admisión o general) de alguien que no
    es socio, lo registra con `registrar_remitente`; si es de admisión, también abre su postulación.
    Nunca baja de etapa a nadie ni pisa lo que cargó el equipo. No interrumpe el ciclo."""
    cfg = cfg or catalogos.get_agente_config()
    doc = agente_db.get_correo(correo_id)
    if (not doc or not cfg.get("matricular_publico", True) or doc.get("member_id")
            or doc.get("posible_member_id") or doc.get("filtrado_sin_ia") or doc.get("asistente_de")
            or doc.get("categoria") not in catalogos.CATEGORIAS_PUBLICO_AUTO):
        return {}
    try:
        return registrar_remitente(correo_id, usuario="agente", postular=doc.get("categoria") == "admision")
    except ValueError:
        return {}      # socio, dirección propia o ya convertido: no corresponde
    except Exception as e:  # noqa: BLE001  la ficha es un extra: el correo sigue su curso
        logger.warning("No se pudo pasar a Público el correo %s: %s", correo_id, e)
        return {}


def _novedad_de_postulante(correo_id: str, analisis: dict) -> None:
    """Con el mismo análisis del correo, pone al día la postulación de quien escribe (también si pagó o pide factura).
    Solo con el remitente verificado por Gmail. No interrumpe el ciclo."""
    from webapp import db as pdb
    try:
        doc = agente_db.get_correo(correo_id) or {}
        dato = analisis.get("postulacion") or {}
        if doc.get("remitente_verificado") and not doc.get("member_id"):
            pdb.anotar_novedad_postulante(doc.get("de_email") or "", correo_id, doc["fecha"], dato.get("novedad") or "",
                                          dato.get("requisitos_enviados") or [])
    except Exception:
        logger.exception("No se pudo anotar en Postulantes el correo %s", correo_id)


def _anotar_enviados(gmail: GmailClient) -> int:
    """Lo que el equipo escribió desde Gmail en este buzón desde la revisión anterior → última comunicación en Postulantes."""
    from webapp import db as pdb
    estado = agente_db.get_estado_cuenta(gmail.address)
    mensajes, ultimo = gmail.enviados(estado.get("enviados_uid"))
    n = pdb.anotar_enviados_a_postulantes(mensajes)
    if ultimo:
        agente_db.set_estado_cuenta(gmail.address, enviados_uid=ultimo)
    return n


def _motivos_para_no_enviar_solo(cfg: dict, doc: dict, fuentes: dict) -> list[str]:
    """Condiciones del envío automático, sin costo. Lista vacía = pasa a la verificación final.

    La regla de fondo: solo sale sola una respuesta que se apoya únicamente en FAQs autorizadas,
    eventos habilitados o los datos de contacto. Todo lo demás queda en borrador.
    """
    motivos = []
    if cfg.get("modo") != "automatico":
        motivos.append("El agente está en modo solo borradores")
    if doc.get("categoria") not in catalogos.CATEGORIAS_CORREO_AUTO:
        etiqueta = catalogos.CATEGORIAS_CORREO.get(doc.get("categoria"), (doc.get("categoria"),))[0]
        motivos.append(f"Los correos de tipo «{etiqueta}» siempre los revisa el equipo")
    desde = doc.get("cuenta_respuesta") or cuenta_de(doc)
    if desde != cuenta_principal():
        motivos.append(f"Se responde desde {desde}: lo de esa cuenta siempre lo revisa el equipo")
    if doc.get("accion") != "responder":
        motivos.append("El agente sugiere revisarlo antes")
    usadas = doc.get("fuentes_usadas") or []
    sin_autorizar = [f for f in usadas if f not in fuentes]
    if not [f for f in usadas if f != "org"]:
        motivos.append("No se apoya en ninguna FAQ ni evento autorizado")
    if sin_autorizar:
        motivos.append("Cita fuentes que no están autorizadas")
    if not doc.get("solo_fuentes_autorizadas"):
        motivos.append("Usa información que no está en FAQs ni eventos autorizados")
    if doc.get("datos_sensibles"):
        motivos.append("Toca datos personales, dinero o temas internos")
    if doc.get("uso_cuenta_del_remitente"):
        motivos.append("Usa datos de la cuenta del socio: siempre lo revisa el equipo")
    if doc.get("exasociado"):
        motivos.append("Fue asociado y ya no lo es: lo revisa el equipo")
    if doc.get("tramites_propios"):
        motivos.append("Tiene una postulación o una inscripción: lo revisa el equipo")
    if doc.get("consultas_usadas"):
        motivos.append("Consultó la plataforma para responder: lo revisa el equipo")
    if not doc.get("puede_enviarse_sin_revision"):
        motivos.append("El agente indicó que necesita revisión")
    if float(doc.get("confianza") or 0) < float(cfg.get("umbral_auto") or 0.9):
        motivos.append(f"Confianza {int(float(doc.get('confianza') or 0) * 100)} % por debajo del mínimo")
    if doc.get("datos_faltantes") or _MARCADOR.search(doc.get("respuesta_borrador") or ""):
        motivos.append("Faltan datos por completar")
    if not (doc.get("respuesta_borrador") or "").strip():
        motivos.append("No hay borrador")
    if doc.get("adjuntos"):
        motivos.append("El correo trae adjuntos")
    if doc.get("prioridad") == "alta":
        motivos.append("Prioridad alta")
    if doc.get("hilo_con_equipo"):
        motivos.append("El equipo ya conversa con esta persona en el hilo")
    if agente_db.auto_enviados_recientes(doc.get("de_email", "")) >= int(cfg.get("max_auto_por_remitente_dia") or 2):
        motivos.append("Ya se le respondió automáticamente varias veces hoy")
    if agente_db.auto_enviados_hoy() >= int(cfg.get("max_auto_dia") or 30):
        motivos.append("Se alcanzó el tope diario de respuestas automáticas")
    return motivos


def evaluar_envio_auto(cfg: dict, doc: dict, fuentes: dict) -> tuple[list[str], dict | None, dict | None]:
    """(motivos para no enviar solo, verificación, uso de la verificación).

    Si pasan todas las reglas, una segunda llamada revisa la respuesta contra el texto de las
    fuentes citadas y nada más. Si encuentra algo sin respaldo, queda en borrador.
    """
    motivos = _motivos_para_no_enviar_solo(cfg, doc, fuentes)
    if motivos:
        return motivos, None, None
    citadas = {f: fuentes[f] for f in doc.get("fuentes_usadas") or [] if f in fuentes}
    try:
        verificacion, uso = agente_ia.verificar(doc.get("respuesta_borrador") or "", doc.get("cuerpo") or "", citadas)
    except agente_ia.AgenteIAError as e:
        return [f"No se pudo hacer la verificación final: {e}"], None, None
    if not verificacion.get("respaldada"):
        problemas = "; ".join((verificacion.get("problemas") or [])[:3]) or "sin detalle"
        return [f"La verificación encontró datos sin respaldo: {problemas}"], verificacion, uso
    return [], verificacion, uso


def probar(texto: str, asunto: str = "", de_email: str = "") -> dict:
    """Simula un correo y muestra qué haría el agente, sin guardar ni enviar nada (página de FAQs)."""
    doc = {
        "de": de_email or "prueba@ejemplo.com", "de_email": (de_email or "prueba@ejemplo.com").lower(),
        "de_nombre": "", "asunto": asunto or "Consulta", "cuerpo": texto, "fecha": datetime.now(timezone.utc),
        "para": [GMAIL_ADDRESS], "adjuntos": [],
    }
    contexto, _ = agente_contexto.remitente(doc, [])
    _agregar_ejemplos(contexto, doc, {})
    texto_conocimiento, fuentes = agente_contexto.conocimiento()
    consultas = agente_consultas.Consultas(doc)
    analisis, uso = agente_ia.analizar(doc, contexto, [], texto_conocimiento, GMAIL_ADDRESS, consultas=consultas)
    cfg = {**catalogos.get_agente_config(), "modo": "automatico"}
    doc.update({k: analisis.get(k) for k in analisis}, respuesta_borrador=(analisis.get("respuesta") or "").strip(),
               consultas_usadas=consultas.usadas,
               cuenta_respuesta=elegir_cuenta_respuesta(cfg, analisis.get("categoria"), cuenta_principal()))
    motivos, verificacion, uso_v = evaluar_envio_auto(cfg, doc, fuentes) if analisis.get("requiere_respuesta") else (
        ["El agente considera que este correo no necesita respuesta"], None, None)
    return {
        "categoria": catalogos.CATEGORIAS_CORREO.get(analisis.get("categoria"), ("",))[0],
        "respuesta": doc["respuesta_borrador"],
        "resumen": analisis.get("resumen"),
        "fuentes": [fuentes[f]["titulo"] if f in fuentes else f"{f} (no autorizada)" for f in analisis.get("fuentes_usadas") or []],
        "saldria_solo": not motivos,
        "responderia_desde": doc["cuenta_respuesta"],
        "motivos": motivos,
        "verificacion": verificacion,
        "consultas": [c["herramienta"] for c in consultas.usadas],
        "costo_usd": round(uso["costo_usd"] + (uso_v or {}).get("costo_usd", 0), 4),
    }


def rehacer_marcados(limite: int = 200, clientes: dict | None = None, cache: dict | None = None) -> int:
    """Vuelve a redactar los pendientes marcados (`agente_db.marcar_para_rehacer`) con lo que el agente sabe hoy.

    Si algo falla, el correo conserva el borrador que tenía. Nunca envía ni avisa."""
    cache, clientes, hechos = cache if cache is not None else {}, clientes or {}, 0
    for _ in range(limite):
        doc = agente_db.tomar_para_rehacer()
        if not doc:
            break
        cid, cuenta = str(doc["_id"]), cuenta_de(doc)
        if cuenta not in clientes:
            clientes[cuenta] = _gmail(cuenta)
        if reprocesar(cid, gmail=clientes[cuenta], cache=cache, rehacer=True) != "errores":
            hechos += 1
            continue
        sin_api = bool(cache.get("api_no_disponible"))
        agente_db.actualizar(cid, {"estado": "pendiente", "error": None, **({"rehacer": True} if sin_api else {})})
        if sin_api:
            break
    return hechos


def destrabar(propuesta_id: str, usuario: str) -> list[str]:
    """La respuesta del equipo a una pregunta rehace los borradores que la esperaban. Devuelve los correos rehechos."""
    p = agente_aprendizaje.propuestas_col.find_one({"_id": ObjectId(propuesta_id), "estado": "aprobada"}) or {}
    respuesta, _ = agente_saber.rellenar(p.get("respuesta_final") or "", agente_saber.marcadores())
    hechos = []
    for cid in (p.get("correo_ids") or []) if respuesta else []:
        doc = agente_db.get_correo(cid)
        if not doc or doc.get("estado") != "pendiente":
            continue
        ok, detalle, _ = reescribir(cid, "", usuario, [{"dato": p.get("pregunta_final") or p["pregunta"], "respuesta": respuesta}], ensena=False)
        if ok:
            hechos.append(cid)
        else:
            logger.warning("No se pudo rehacer %s con la respuesta del equipo: %s", cid, detalle)
    return hechos


def destrabar_en_segundo_plano(propuesta_id: str, usuario: str) -> None:
    threading.Thread(target=destrabar, args=(propuesta_id, usuario), daemon=True).start()


def reprocesar(correo_id: str, gmail: GmailClient | None = None, cache: dict | None = None, rehacer: bool = False) -> str:
    """Vuelve a analizar un correo (tras un error o a pedido del equipo)."""
    doc = agente_db.get_correo(correo_id)
    if not doc:
        return "errores"
    gmail = gmail or _gmail(cuenta_de(doc))
    adjuntos = []
    if doc.get("gm_msgid"):
        try:
            raw = gmail.original(doc["gm_msgid"])
            if raw:
                leido = parsear(raw)
                adjuntos = leido["adjuntos"]
                agente_db.actualizar(correo_id, {"remitente_verificado": leido["remitente_verificado"]})
        except Exception as e:
            logger.warning("No se pudieron releer los adjuntos: %s", e)
    agente_db.actualizar(correo_id, {"estado": "procesando"}, accion="reanálisis")
    try:
        return _analizar(gmail, agente_db.get_correo(correo_id), adjuntos, catalogos.get_agente_config(),
                         cache if cache is not None else {}, rehacer)
    except Exception as e:
        logger.exception("Agente de correos: error reanalizando %s", correo_id)
        agente_db.marcar_error(correo_id, f"Error inesperado: {e}")
        return "errores"


def respondido_fuera(doc: dict) -> str:
    """Cuenta desde la que alguien respondió este correo en Gmail (fuera de la plataforma), o "".

    Mira el hilo en el buzón que lo recibió y, en cada buzón configurado, las respuestas a su Message-ID
    (alguien pudo contestar desde la otra cuenta). Si Gmail no responde, devuelve "" y no bloquea."""
    if not doc.get("fecha"):
        return ""
    propias, recibida = direcciones_propias(), cuenta_de(doc)
    for cuenta in cuentas():
        try:
            g = _gmail(cuenta)
            if cuenta == recibida and g.respondido_despues(doc.get("gm_thrid", ""), doc["fecha"], propias):
                return cuenta
            if g.respondido_a(doc.get("message_id", ""), doc["fecha"], propias):
                return cuenta
        except Exception as e:  # noqa: BLE001
            logger.warning("No se pudo revisar en %s si %s ya fue respondido: %s", cuenta, doc.get("asunto"), e)
    return ""


def marcar_respondido_fuera(correo_id: str, cuenta: str, usuario: str = "agente") -> None:
    """El texto de esa respuesta lo guarda el ciclo (`agente_aprendizaje.recuperar_respuestas`)."""
    agente_db.actualizar(correo_id, {"estado": "respondido_gmail", "respondido_desde": cuenta},
                         accion="respondido desde Gmail", usuario=usuario,
                         detalle=f"Alguien respondió desde {cuenta} fuera de la plataforma")
    _cerrar_telegram(agente_db.get_correo(correo_id), "✔ Respondido en Gmail")


def _verificar_respondidos_en_gmail(gmail: GmailClient, principal: bool) -> None:
    propias = direcciones_propias()
    for doc in agente_db.pendientes_para_verificar(gmail.address, principal):
        try:
            if gmail.respondido_despues(doc["gm_thrid"], doc["fecha"], propias):
                marcar_respondido_fuera(str(doc["_id"]), gmail.address)
        except Exception as e:
            logger.warning("No se pudo verificar el hilo %s: %s", doc.get("gm_thrid"), e)


# ── Acciones sobre un correo ───────────────────────────────────────────────────

# Marca que deja la plataforma donde va una imagen del texto: [imagen: nombre.png]
MARCA_IMAGEN = re.compile(r"\[\s*imagen\s*:\s*([^\]\n]+?)\s*\]", re.I)


def imagenes_faltantes(texto: str, archivos: list[dict]) -> list[str]:
    """Marcas [imagen: …] del texto sin una imagen cargada (se borró o se escribió a mano)."""
    nombres = {a["nombre"].lower() for a in archivos if a["tipo"] == "imagen"}
    return [m.group(1).strip() for m in MARCA_IMAGEN.finditer(texto) if m.group(1).strip().lower() not in nombres]


def _html_respuesta(texto: str, doc: dict, imagenes: dict[str, str] | None = None, firma: str = "") -> str:
    """El mismo marco de las Comunicaciones. El logo va una sola vez: arriba o, si la firma ya lo trae, en la firma."""
    fecha = agente_contexto.fecha_lima(doc.get("fecha"), "%d/%m/%Y %H:%M")
    original = _html.escape((doc.get("cuerpo") or "")[:4000]).replace("\n", "<br>\n")
    cita = (f'<div class="gmail_quote" style="font-family:Arial,sans-serif;font-size:13px;color:#6b7280;padding:16px 8px 0;word-break:break-word;overflow-wrap:anywhere">'
            f'El {fecha}, {_html.escape(doc.get("de", ""))} escribió:'
            f'<blockquote class="gmail_quote" style="margin:4px 0 0 4px;padding-left:10px;border-left:2px solid #d1d5db">{original}</blockquote></div>')
    return mailer._base_html(
        f'<div style="font-size:15px;line-height:1.6;color:#1e293b">{formato_correo.a_html(texto, imagenes)}</div>{firma}',
        logo=bool(logo_firma()) and "<img" not in firma, despues=cita)


def vista_respuesta(correo_id: str, texto: str, firma: str) -> str:
    """Cómo llegará la respuesta que se está escribiendo. No guarda ni envía nada."""
    doc = agente_db.get_correo(correo_id)
    if not doc:
        return ""
    firmas = firmas_correo.listar()
    firmado = firmas_correo.aplicar(texto, firma if firmas_correo.valida(firma, firmas) else firmas_correo.EQUIPO, firmas, logo_firma())
    imagenes = {a["nombre"].lower(): a["url"] for a in agente_db.archivos_de(correo_id) if a["tipo"] == "imagen"}
    return _html_respuesta(firmado["cuerpo"], doc, imagenes, firmado["html"])


def logo_firma() -> str:
    """Logo de la firma por dirección pública (Brevo no admite imágenes incrustadas); sin https, sin logo."""
    src = mailer.logo_src()
    return src if src.startswith("https://") else ""


def _texto_respuesta(texto: str, doc: dict, firma: str = "") -> str:
    fecha = agente_contexto.fecha_lima(doc.get("fecha"), "%d/%m/%Y %H:%M")
    cita = "\n".join(f"> {l}" for l in (doc.get("cuerpo") or "")[:4000].splitlines())
    cierre = f"\n\n{firma}" if firma else ""
    return f"{formato_correo.a_texto(texto).rstrip()}{cierre}\n\nEl {fecha}, {doc.get('de', '')} escribió:\n{cita}\n"


def _enviar_por_brevo(msg, html: str, texto: str, adjuntos: list[dict] | None = None) -> str:
    """Respaldo si el SMTP de Gmail no está disponible (Render bloquea el puerto 587 en planes gratuitos).

    Envía como la cuenta del mensaje (el dominio está autenticado en Brevo). Si Brevo no acepta ese
    remitente, reintenta como BREVO_FROM_EMAIL con «responder a» la cuenta original. Devuelve el
    remitente con el que salió.
    """
    if not BREVO_API_KEY:
        raise RuntimeError("Sin BREVO_API_KEY para el respaldo")
    desde = email_de(msg["From"])
    try:
        _llamar_brevo(msg, html, texto, adjuntos, desde)
        return desde
    except RuntimeError as e:
        if not BREVO_FROM_EMAIL or desde == BREVO_FROM_EMAIL.lower() or "sender" not in str(e).lower():
            raise
        logger.warning("Brevo no aceptó %s como remitente; se envía como %s", desde, BREVO_FROM_EMAIL)
        _llamar_brevo(msg, html, texto, adjuntos, BREVO_FROM_EMAIL)
        return BREVO_FROM_EMAIL.lower()


def _llamar_brevo(msg, html: str, texto: str, adjuntos: list[dict] | None, remitente: str) -> None:
    cabeceras = {k: msg[k] for k in ("In-Reply-To", "References") if msg[k]}
    payload = {
        "sender": {"name": BREVO_FROM_NAME, "email": remitente},
        "to": [{"email": email_de(msg["To"])}],
        "replyTo": {"email": email_de(msg["From"])},
        "subject": str(msg["Subject"]),
        "htmlContent": html or f"<pre>{_html.escape(texto)}</pre>",
        "textContent": texto,
    }
    if cabeceras:
        payload["headers"] = cabeceras
    for cabecera, clave in (("Cc", "cc"), ("Bcc", "bcc")):
        if msg[cabecera]:
            payload[clave] = [{"email": e} for _, e in getaddresses([str(msg[cabecera])]) if e]
    if adjuntos:
        payload["attachment"] = [{"name": a["nombre"], "content": base64.b64encode(a["datos"]).decode()} for a in adjuntos]
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email", data=json.dumps(payload).encode("utf-8"),
        headers={"api-key": BREVO_API_KEY, "Content-Type": "application/json"}, method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Brevo {exc.code}: {exc.read().decode('utf-8', errors='replace')[:300]}") from exc


# Render bloquea el SMTP: cada intento esperaba 20 s para nada. Tras un fallo de conexión se va directo a Brevo un rato.
_SMTP = {"cerrado_hasta": 0.0}


def _despachar(gmail: GmailClient, msg, html: str, texto: str, adjuntos: list[dict] | None = None) -> tuple[str, str]:
    """Envía por Gmail; si falla, por Brevo y guarda copia en Enviados. Devuelve (canal, remitente real).

    `adjuntos` ([{nombre, datos}]) ya van dentro de `msg` para Gmail; a Brevo se le pasan aparte.
    """
    try:
        if time.monotonic() < _SMTP["cerrado_hasta"]:
            raise ConnectionError("sin conexión con el SMTP de Gmail hace poco")
        gmail.enviar(msg)
        return "gmail", gmail.address
    except Exception as error_gmail:
        if isinstance(error_gmail, OSError) and not isinstance(error_gmail, smtplib.SMTPException) and time.monotonic() >= _SMTP["cerrado_hasta"]:
            _SMTP["cerrado_hasta"] = time.monotonic() + 6 * 3600
        logger.warning("SMTP de Gmail no disponible (%s); se usa Brevo", error_gmail)
        try:
            remitente = _enviar_por_brevo(msg, html, texto, adjuntos)
        except Exception as error_brevo:
            raise RuntimeError(f"No salió por Gmail ({error_gmail}) ni por Brevo ({error_brevo})") from error_brevo
        try:
            gmail.guardar_en_enviados(msg)
        except Exception as e:
            logger.warning("No se pudo guardar la copia en Enviados: %s", e)
        return "brevo", remitente


_EMAIL_VALIDO = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
MAX_COPIAS = 20


def leer_copias(valor) -> tuple[list[str], list[str]]:
    """Texto con correos separados por coma, punto y coma o línea (o una lista) → (válidos, inválidos)."""
    partes = valor if isinstance(valor, list) else re.split(r"[,;\s]+", valor or "")
    validos, invalidos = [], []
    for p in partes:
        e = email_de(p) or p.strip().strip("<>").lower()
        if not e:
            continue
        (validos if _EMAIL_VALIDO.match(e) else invalidos).append(e)
    return list(dict.fromkeys(validos)), invalidos


def copias_del_original(doc: dict) -> list[str]:
    """Quienes estaban en el correo original (Para y CC), sin IPIDET ni quien escribió: «responder a todos»."""
    excluir = direcciones_propias() | {email_de(doc.get("reply_to") or doc.get("de") or ""), doc.get("de_email", "")}
    return [e for e in dict.fromkeys((doc.get("para") or []) + (doc.get("cc") or [])) if e and e not in excluir]


YA_ATENDIDO = "Este correo ya fue atendido por otra persona."


def no_se_puede_enviar(correo_id: str, texto: str, cc: list[str], cco: list[str]) -> str:
    """Lo que la persona debe corregir antes de enviar, o "". Es rápido: no consulta Gmail."""
    if not firmas_correo.sin_firma(texto):
        return "La respuesta está vacía."
    if _MARCADOR.search(texto):
        return "La respuesta todavía tiene marcadores [COMPLETAR …]."
    if len(cc) + len(cco) > MAX_COPIAS:
        return f"Son demasiadas copias: el máximo es {MAX_COPIAS} entre CC y CCO."
    faltan = imagenes_faltantes(texto, agente_db.archivos_de(correo_id)) if MARCA_IMAGEN.search(texto) else []
    return f"Falta cargar la imagen: {', '.join(faltan)}. Insértala de nuevo o borra la marca [imagen: …]." if faltan else ""


def enviar_respuesta(correo_id: str, texto: str, usuario: str, automatico: bool = False,
                     gmail: GmailClient | None = None, cc: list[str] | None = None,
                     cco: list[str] | None = None, doc: dict | None = None) -> tuple[bool, str]:
    """`doc`: el correo, si quien llama ya lo reclamó (la cola lo reclama y envía en segundo plano). `cc` / `cco`: copias y copias ocultas. Si no se pasan (Telegram), se usan las que el equipo
    guardó en el borrador. Las automáticas solo llevan la de la asistente del socio, si él lo pidió.
    La firma la pone `firmas_correo`: la elegida en el correo o la de la cuenta desde la que sale; lo automático,
    siempre la general."""
    texto = (texto or "").strip()
    firmas = firmas_correo.listar()
    if not automatico and (cc is None or cco is None):
        guardado = agente_db.get_correo(correo_id) or {}
        cc = (guardado.get("respuesta_cc") or []) if cc is None else cc
        cco = (guardado.get("respuesta_cco") or []) if cco is None else cco
    if automatico:      # sin copias, salvo la asistente del socio que lo pidió
        from webapp import asistentes
        cc, cco = asistentes.sumar_copias((agente_db.get_correo(correo_id) or {}).get("de_email") or "", None) or [], []
    else:
        cc, cco = list(cc or []), list(cco or [])
    if doc is None:
        motivo = no_se_puede_enviar(correo_id, texto, cc, cco)
        if motivo:
            return False, motivo
        doc = agente_db.reclamar_para_envio(correo_id, usuario)
        if not doc:
            return False, YA_ATENDIDO
    archivos = agente_db.archivos_de(correo_id, con_datos=True)
    # Última revisión antes de enviar: ¿alguien lo contestó directamente en Gmail? Entonces no sale dos veces.
    fuera = respondido_fuera(doc)
    if fuera:
        marcar_respondido_fuera(correo_id, fuera, usuario)
        return False, (f"No se envió: alguien ya respondió este correo desde Gmail ({fuera}). "
                       "Quedó como «Respondido en Gmail»; si hace falta, reábrelo.")
    # Imágenes: solo las que siguen en el texto. Adjuntos: todos los que el equipo cargó.
    usadas = {m.group(1).strip().lower() for m in MARCA_IMAGEN.finditer(texto)}
    imagenes = {a["nombre"].lower(): a["url"] for a in archivos if a["tipo"] == "imagen" and a["nombre"].lower() in usadas}
    adjuntos = [a for a in archivos if a["tipo"] == "adjunto"]
    try:
        # Se lee del buzón que lo recibió y se responde desde la cuenta elegida para el tema.
        recibida = gmail if gmail and gmail.address == cuenta_de(doc) else _gmail(cuenta_de(doc))
        desde = cuenta_respuesta(doc)
        emisor = recibida if desde == recibida.address else _gmail(desde)
        clave_firma = firmas_correo.EQUIPO if automatico else firmas_correo.de_correo(doc, desde, firmas)
        firmado = firmas_correo.aplicar(texto, clave_firma, firmas, logo_firma())
        texto = firmado["cuerpo"]
        html = _html_respuesta(texto, doc, imagenes, firmado["html"])
        plano = _texto_respuesta(texto, doc, firmado["texto"])
        msg = emisor.construir_respuesta(doc, plano, html, remitente=formataddr((BREVO_FROM_NAME, desde)))
        # Nadie recibe dos veces: fuera de las copias el destinatario y quien ya va en CC.
        principal_para = email_de(msg["To"])
        cc = [e for e in cc if e != principal_para]
        cco = [e for e in cco if e != principal_para and e not in cc]
        if cc:
            msg["Cc"] = ", ".join(cc)
        if cco:
            msg["Bcc"] = ", ".join(cco)  # smtplib lo quita de la cabecera al enviar
        for a in adjuntos:
            principal, _, secundario = (a["mime"] or "application/octet-stream").partition("/")
            msg.add_attachment(a["datos"], maintype=principal, subtype=secundario or "octet-stream", filename=a["nombre"])
        canal, desde = _despachar(emisor, msg, html, plano, adjuntos)
    except Exception as e:
        agente_db.actualizar(correo_id, {"estado": "pendiente", "error": f"No se envió: {e}"[:600]},
                             accion="envío fallido", usuario=usuario, detalle=str(e))
        return False, f"No se pudo enviar: {e}"

    estado = "enviado_auto" if automatico else "enviado"
    agente_db.actualizar(correo_id, {
        "estado": estado, "respuesta_enviada": texto, "enviado_at": datetime.now(timezone.utc),
        "enviado_por": usuario, "enviado_message_id": msg["Message-ID"], "canal_envio": canal, "enviado_desde": desde,
        "firma_enviada": firmas_correo.nombre_de(clave_firma, firmas) if firmado["html"] else "",
        "editado_por_equipo": (firmas_correo.sin_firma(texto, firmas)
                               != firmas_correo.sin_firma(doc.get("borrador_original") or "", firmas)), "error": None,
        "adjuntos_enviados": [{"nombre": a["nombre"], "tipo": a["tipo"], "tamano": a["tamano"], "url": a["url"]}
                              for a in archivos if a["tipo"] == "adjunto" or a["nombre"].lower() in imagenes],
        "enviado_cc": cc, "enviado_cco": cco,
    }, accion="enviado automáticamente" if automatico else "enviado", usuario=usuario, detalle=f"desde {desde} vía {canal}")
    recibida.marcar_leido(doc.get("gm_msgid", ""))
    agente_db.contar_uso_faqs(doc.get("fuentes_usadas") or [])
    sugerira = not automatico and bool(aportes_del_equipo(agente_db.get_correo(correo_id) or {}))
    if sugerira:
        _sugerir_faq_en_segundo_plano(correo_id)
    _cerrar_telegram(agente_db.get_correo(correo_id),
                     "🤖 Respondido por el agente" if automatico else f"✅ Enviado por {usuario}")
    if sugerira:
        return True, "Respuesta enviada. Con lo que aportaste, el agente prepara una FAQ: revísala en FAQs."
    return True, "Respuesta enviada."


def reenviar(correo_id: str, destino: str, nota: str, usuario: str, doc: dict | None = None) -> tuple[bool, str]:
    """`doc`: el correo, si quien llama ya lo reclamó."""
    destino = (destino or ADMIN_FORWARD_EMAIL).strip()
    doc = doc or agente_db.reclamar_para_envio(correo_id, usuario)
    if not doc:
        return False, YA_ATENDIDO
    try:
        gmail = _gmail(cuenta_de(doc))
        raw = gmail.original(doc["gm_msgid"]) if doc.get("gm_msgid") else None
        if not raw:
            raise RuntimeError("No se encontró el correo original en Gmail")
        texto = nota or f"Reenviado desde la cola de correos por {usuario}.\n\nResumen del agente: {doc.get('resumen', '')}"
        msg = gmail.construir_reenvio(destino, raw, doc.get("asunto", ""), texto)
        canal, _ = _despachar(gmail, msg, "", texto, adjuntos=[{"nombre": "correo-original.eml", "datos": raw}])
    except Exception as e:
        agente_db.actualizar(correo_id, {"estado": "pendiente", "error": f"No se reenvió: {e}"[:600]},
                             accion="reenvío fallido", usuario=usuario, detalle=str(e))
        return False, f"No se pudo reenviar: {e}"
    agente_db.actualizar(correo_id, {"estado": "reenviado", "reenviado_a": destino, "enviado_at": datetime.now(timezone.utc),
                                     "enviado_por": usuario, "canal_envio": canal, "error": None},
                         accion="reenviado", usuario=usuario, detalle=destino)
    _cerrar_telegram(agente_db.get_correo(correo_id), f"📤 Reenviado a {destino}")
    return True, f"Reenviado a {destino}."


def descartar(correo_id: str, usuario: str, bloquear: bool = False) -> None:
    doc = agente_db.get_correo(correo_id)
    if not doc:
        return
    if bloquear:
        agente_db.bloquear_remitente(doc.get("de_email", ""))
    agente_db.actualizar(correo_id, {"estado": "descartado"},
                         accion="remitente bloqueado" if bloquear else "descartado", usuario=usuario)
    _cerrar_telegram(doc, "🚫 Remitente bloqueado" if bloquear else f"❌ Descartado por {usuario}")


def descartar_varios(ids: list[str], usuario: str) -> int:
    """Solo lo que sigue por responder: si alguien lo atendió mientras tanto, no se toca."""
    hechos = 0
    for cid in ids:
        if (agente_db.get_correo(cid) or {}).get("estado") in ("pendiente", "error"):
            descartar(cid, usuario)
            hechos += 1
    return hechos


def _texto_turno_equipo(instruccion: str, datos: list[dict]) -> str:
    partes = [f"{d['dato']}: {d['respuesta']}" for d in datos]
    if instruccion:
        partes.append(instruccion)
    return "\n".join(partes)


def reescribir(correo_id: str, instruccion: str, usuario: str,
               datos: list[dict] | None = None, ensena: bool = True) -> tuple[bool, str, str]:
    """Un turno del chat con el agente sobre el borrador. Devuelve (ok, borrador o error, nota del agente).

    `datos`: lo que el equipo completó ([{dato, respuesta}]). Se acumula en `datos_completados` y queda
    en `chat` para los turnos siguientes y para sugerir una FAQ al enviar. `ensena=False`: lo dicho ya está en una FAQ o
    es solo de forma («más breve»), así que no cuenta como aporte.
    """
    doc = agente_db.get_correo(correo_id)
    if not doc:
        return False, "No se encontró el correo.", ""
    instruccion = (instruccion or "").strip()
    datos = [{"dato": (d.get("dato") or "").strip()[:300], "respuesta": (d.get("respuesta") or "").strip()[:2000]}
             for d in (datos or []) if (d.get("respuesta") or "").strip()]
    if not instruccion and not datos:
        return False, "Escribe un dato o qué cambiar.", ""
    marca = {} if ensena else {"sin_aporte": True}
    completados = (doc.get("datos_completados") or []) + [{**d, **marca} for d in datos]
    try:
        contexto, _ = agente_contexto.remitente(doc, [])
        if doc.get("hilo_previo"):
            contexto["mensajes_anteriores_del_hilo"] = [
                {"de": m.get("de"), "texto": m.get("texto")} for m in doc["hilo_previo"]]
        consultas = agente_consultas.Consultas(doc, equipo=True, usuario=usuario)
        respuesta, uso = agente_ia.reescribir(
            doc, contexto, agente_contexto.conocimiento()[0], cuenta_respuesta(doc),
            doc.get("respuesta_borrador") or "", instruccion, completados, (doc.get("chat") or [])[-12:],
            consultas=consultas)
    except agente_ia.AgenteIAError as e:
        return False, str(e), ""
    nuevo = (respuesta.get("respuesta") or "").strip()
    nota = (respuesta.get("nota") or "").strip() or "Listo, revisa el borrador."
    for f in consultas.faqs:
        if f.get("estado") in ("creada", "actualizada"):
            agente_db.actualizar(correo_id, {}, accion=f"FAQ {f['estado']} por el agente (sin autorizar)",
                                 usuario=usuario, detalle=f.get("faq_id", ""))
    ahora = datetime.now(timezone.utc)
    agente_db.correos_col.update_one({"_id": doc["_id"]}, {
        "$inc": {"uso.costo_usd": uso["costo_usd"]},
        "$push": {"chat": {"$each": [
            {"rol": "equipo", "texto": _texto_turno_equipo(instruccion, datos), "usuario": usuario, "fecha": ahora, **marca},
            {"rol": "agente", "texto": nota, "fecha": ahora},
        ]}},
    })
    agente_db.actualizar(correo_id, {"respuesta_borrador": nuevo, "datos_faltantes": respuesta.get("datos_faltantes") or [],
                                     "datos_completados": completados},
                         accion="borrador reescrito", usuario=usuario, detalle=_texto_turno_equipo(instruccion, datos))
    return True, nuevo, nota


def aportes_del_equipo(doc: dict) -> list[str]:
    """Lo que el equipo agregó al borrador del agente: de ahí salen las FAQs sugeridas.

    Datos completados en los [COMPLETAR], indicaciones en el chat o una edición a mano. Si el
    equipo envió el borrador tal cual, no hay nada nuevo que aprender.
    """
    aportes = [f"{d['dato']}: {d['respuesta']}" for d in doc.get("datos_completados") or [] if not d.get("sin_aporte")]
    aportes += [t["texto"] for t in doc.get("chat") or [] if t.get("rol") == "equipo" and t.get("texto") and not t.get("sin_aporte")]
    if doc.get("editado_por_equipo") and not aportes:
        aportes.append("El equipo editó a mano el borrador antes de enviarlo (compara con la respuesta enviada).")
    return aportes


def sugerir_faq(correo_id: str) -> bool:
    """Tras enviar una respuesta en la que el equipo aportó datos, propone mejorar las FAQs.

    Una FAQ nueva o la mejora de una sin autorizar la guarda el agente (sin autorizar: solo sirve para borradores).
    La mejora de una FAQ autorizada va a la bandeja de propuestas (`agente_aprendizaje`) para que el equipo la apruebe.
    """
    doc = agente_db.get_correo(correo_id)
    if not doc or not doc.get("respuesta_enviada"):
        return False
    aportes = aportes_del_equipo(doc)
    if not aportes:
        return False
    faqs = [{"id": str(f["_id"]), "categoria": f.get("category"), "pregunta": f.get("question"),
             "respuesta": (f.get("answer") or "")[:800], "autorizada": bool(f.get("autorizada"))}
            for f in agente_db.db.faqs.find({"active": True}).limit(80)]
    try:
        datos, uso = agente_ia.sugerir_faq(doc.get("cuerpo") or "", formato_correo.a_texto(doc["respuesta_enviada"]), aportes, faqs)
    except agente_ia.AgenteIAError as e:
        logger.warning("No se pudo sugerir una FAQ para %s: %s", correo_id, e)
        return False
    agente_db.correos_col.update_one({"_id": doc["_id"]}, {"$inc": {"uso.costo_usd": uso["costo_usd"]}})
    if not datos.get("sugerir"):
        agente_db.actualizar(correo_id, {"faq_sugerida": {"estado": "no_aplica", "motivo": datos.get("motivo", "")}})
        return False
    existente = None
    if datos.get("faq_id") and re.fullmatch(r"[0-9a-f]{24}", datos["faq_id"]):
        existente = next((f for f in faqs if f["id"] == datos["faq_id"]), None)
    if not (existente and existente["autorizada"]):
        # El agente escribe FAQs sin autorizar (solo borradores): la guarda él. Una autorizada la aprueba el equipo.
        res = agente_consultas.guardar_faq(datos.get("pregunta", ""), datos.get("respuesta", ""),
                                           datos.get("categoria", "") or (existente or {}).get("categoria", ""),
                                           existente["id"] if existente else "", por="agente")
        if res.get("estado") in ("creada", "actualizada"):
            agente_db.actualizar(correo_id, {"faq_sugerida": {
                "estado": "guardada", "guardada_por": "agente", "faq_id": res["faq_id"],
                "pregunta": datos.get("pregunta", ""), "respuesta": datos.get("respuesta", ""),
                "categoria": datos.get("categoria", ""), "faq_autorizada": False, "motivo": datos.get("motivo", ""),
            }, "faq_creada": True}, accion=f"FAQ {res['estado']} por el agente (sin autorizar)", detalle=datos.get("pregunta", ""))
            return True
    propuesta = agente_aprendizaje.proponer(
        "mejora" if existente else "nueva", datos.get("pregunta", ""), datos.get("respuesta", ""), datos.get("categoria", ""),
        datos.get("motivo", ""), existente["id"] if existente else "", correo_ids=[correo_id], origen="correo")
    if not propuesta:
        return False
    agente_db.actualizar(correo_id, {"faq_sugerida": {"estado": "propuesta", "propuesta_id": propuesta,
                                                      "pregunta": datos.get("pregunta", "")}},
                         accion="FAQ propuesta", detalle=datos.get("pregunta", ""))
    return True


def _sugerir_faq_en_segundo_plano(correo_id: str) -> None:
    threading.Thread(target=sugerir_faq, args=(correo_id,), daemon=True).start()


# ── Telegram (avisos y aprobación desde el celular) ────────────────────────────

_TG = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"


def _tg(metodo: str, **datos) -> dict:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return {}
    try:
        for k, v in list(datos.items()):
            if isinstance(v, (dict, list)):
                datos[k] = json.dumps(v)
        return requests.post(f"{_TG}/{metodo}", data=datos, timeout=15).json()
    except Exception as e:
        logger.warning("Telegram %s falló: %s", metodo, e)
        return {}


def secreto_webhook() -> str:
    return hashlib.sha256(f"{TELEGRAM_BOT_TOKEN}:{SECRET_KEY}".encode()).hexdigest()[:48]


def _teclado(doc: dict, linea_estado: str = "") -> dict:
    filas = []
    if linea_estado:
        filas.append([{"text": linea_estado, "callback_data": "noop"}])
    else:
        botones = []
        borrador = doc.get("respuesta_borrador") or ""
        if borrador and not _MARCADOR.search(borrador):
            botones.append({"text": "✅ Enviar", "callback_data": f"ag:enviar:{doc['_id']}"})
        if borrador:
            botones.append({"text": "✂️ Más breve", "callback_data": f"ag:breve:{doc['_id']}"})
        if botones:
            filas.append(botones)
        filas.append([{"text": "⏰ Mañana", "callback_data": f"ag:manana:{doc['_id']}"},
                      {"text": "No necesita respuesta", "callback_data": f"ag:descartar:{doc['_id']}"}])
    base = url_plataforma()
    if base.startswith("https://"):
        filas.append([{"text": "Abrir en la plataforma", "url": f"{base}/inbox?ver={doc['_id']}"}])
    return {"inline_keyboard": filas}


def va_a_telegram(doc: dict | None, cfg: dict | None = None) -> bool:
    """Las consultas del público (evento, admisión o consulta general de quien no es socio, sin datos sensibles) se
    atienden desde la cola sin aviso por Telegram, salvo que se active en la configuración. Lo demás sí se avisa."""
    if not doc:
        return False
    cfg = cfg or catalogos.get_agente_config()
    publico = (doc.get("categoria") in catalogos.CATEGORIAS_PUBLICO_AUTO and not doc.get("member_id")
               and not doc.get("posible_member_id") and not doc.get("datos_sensibles"))
    return not publico or bool(cfg.get("telegram_consultas_publico"))


def se_avisa_al_momento(doc: dict | None, cfg: dict | None = None) -> bool:
    """Con «un resumen al día», solo lo urgente interrumpe; lo demás espera al resumen (`agente_telegram`)."""
    cfg = cfg or catalogos.get_agente_config()
    if not va_a_telegram(doc, cfg):
        return False
    return cfg.get("telegram_avisos") == "cada_correo" or doc.get("prioridad") == "alta" or doc.get("categoria") == "critico"


def avisar_telegram(doc: dict | None) -> None:
    if not doc:
        return
    categoria = catalogos.CATEGORIAS_CORREO.get(doc.get("categoria"), ("Correo",))[0]
    borrador = (doc.get("respuesta_borrador") or "").strip()
    firma = ""
    if borrador:
        firmas = firmas_correo.listar()
        clave = firmas_correo.de_correo(doc, cuenta_respuesta(doc), firmas)
        borrador = formato_correo.a_texto(firmas_correo.aplicar(borrador, clave, firmas)["cuerpo"])
        firma = f"\n🖋 Firma: {firmas_correo.nombre_de(clave, firmas)}"
    quien = ("Socio" if doc.get("member_id") else "Posible socio (por nombre, sin verificar)"
             if doc.get("posible_member_id") else "No es socio")
    avisos = []
    if doc.get("datos_sensibles"):
        avisos.append("⚠️ Toca información sensible: revísalo antes de aprobar.")
    if doc.get("uso_cuenta_del_remitente"):
        avisos.append("💳 Usa datos de la cuenta del socio (montos y estados): compáralos con Cobranzas antes de aprobar.")
    if doc.get("datos_faltantes"):
        avisos.append("✍️ Falta completar: " + "; ".join(doc["datos_faltantes"])[:300])
    mat = doc.get("matriculado") or {}
    if mat.get("postulacion_creada"):
        avisos.append("🧭 Quiere asociarse: quedó registrado en Postulantes.")
    elif mat.get("publico_creado"):
        avisos.append("📇 Quedó registrado en Público para su seguimiento.")
    buzones = (f"📥 Llegó a {cuenta_de(doc)} · responde desde {cuenta_respuesta(doc)}\n"
               if len(cuentas()) > 1 else "")
    texto = (
        f"📨 {categoria} · prioridad {doc.get('prioridad', 'media')} · {quien}\n"
        f"{buzones}De: {doc.get('de')}\nAsunto: {doc.get('asunto')}\n\n"
        f"{doc.get('resumen') or ''}\n"
        + ("\n" + "\n".join(avisos) + "\n" if avisos else "")
        + (f"\n💬 Borrador:\n{borrador[:2800]}{firma}" if borrador else "")
        + ("\n\n✏️ Responde a este mensaje para pedir cambios al borrador." if borrador else "")
    )
    r = _tg("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=texto[:4000], reply_markup=_teclado(doc),
            disable_web_page_preview="true")
    if r.get("ok"):
        agente_db.actualizar(str(doc["_id"]), {"telegram_msg_id": r["result"]["message_id"]})


def avisar_telegram_enviado_solo(doc: dict | None) -> None:
    """Aviso de supervisión: qué respondió el agente sin revisión y con qué fuentes."""
    if not doc:
        return
    fuentes = ", ".join((doc.get("fuentes_titulos") or {}).values()) or "—"
    texto = (
        f"🤖 Respondido por el agente\nDe: {doc.get('de')}\nAsunto: {doc.get('asunto')}\n"
        f"Fuentes: {fuentes}\n\n{formato_correo.a_texto(doc.get('respuesta_enviada') or '')[:3000]}"
    )
    _tg("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=texto[:4000], reply_markup=_teclado(doc, "🤖 Enviado solo"),
        disable_web_page_preview="true")


def _cerrar_telegram(doc: dict | None, linea: str) -> None:
    if doc and doc.get("telegram_msg_id"):
        _tg("editMessageReplyMarkup", chat_id=TELEGRAM_CHAT_ID, message_id=doc["telegram_msg_id"],
            reply_markup=_teclado(doc, linea))


def configurar_webhook() -> tuple[bool, str]:
    base = url_plataforma()
    if not base.startswith("https://"):
        return False, "Telegram exige una URL pública con https (RENDER_EXTERNAL_URL)."
    r = _tg("setWebhook", url=f"{base}/webhook/telegram", secret_token=secreto_webhook(),
            allowed_updates=["message", "callback_query"], drop_pending_updates="true")
    return bool(r.get("ok")), r.get("description", "Sin respuesta de Telegram")


def estado_webhook() -> dict:
    if not TELEGRAM_BOT_TOKEN:
        return {"configurado": False, "detalle": "Sin TELEGRAM_BOT_TOKEN"}
    try:
        info = requests.get(f"{_TG}/getWebhookInfo", timeout=10).json().get("result", {})
    except Exception as e:
        return {"configurado": False, "detalle": str(e)}
    url = info.get("url") or ""
    return {"configurado": bool(url) and url.startswith(url_plataforma()), "url": url,
            "ultimo_error": info.get("last_error_message") or "", "pendientes": info.get("pending_update_count", 0)}


def _descargar_foto_tg(file_id: str) -> bytes | None:
    try:
        ruta = requests.get(f"{_TG}/getFile", params={"file_id": file_id}, timeout=10).json()["result"]["file_path"]
        return requests.get(f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{ruta}", timeout=30).content
    except Exception:
        return None


def _comando_bloqueo(texto: str) -> bool:
    partes = texto.strip().split(None, 1)
    cmd, arg = (partes[0].lower() if partes else ""), (partes[1].strip() if len(partes) > 1 else "")
    if cmd == "/bloquear":
        if arg:
            agente_db.bloquear_remitente(arg)
        _tg("sendMessage", chat_id=TELEGRAM_CHAT_ID,
            text=f"Bloqueado: {arg}" if arg else "Uso: /bloquear correo@dominio.com o @dominio.com")
        return True
    if cmd == "/desbloquear":
        borrado = agente_db._blocked.delete_one({"pattern": arg.lower()}).deleted_count if arg else 0
        _tg("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=f"Desbloqueado: {arg}" if borrado else "No estaba en la lista.")
        return True
    if cmd == "/lista_bloqueados":
        lista = agente_db.patrones_bloqueados()
        _tg("sendMessage", chat_id=TELEGRAM_CHAT_ID, text="\n".join(lista) if lista else "No hay remitentes bloqueados.")
        return True
    return False


def procesar_update_telegram(update: dict) -> None:
    """Webhook de Telegram: botones de la cola, pedidos de cambio y comandos del bot."""
    callback = update.get("callback_query")
    if callback:
        if str(callback.get("message", {}).get("chat", {}).get("id")) != str(TELEGRAM_CHAT_ID):
            return
        datos = callback.get("data", "")
        aviso = ""
        lento = datos.startswith(("ag:breve:", "ag:enviar:", "fq:si:"))
        if lento:     # Telegram deja de esperar a los pocos segundos: se contesta ya y el resultado llega como mensaje
            _tg("answerCallbackQuery", callback_query_id=callback["id"], text="Un momento…")
        if datos.startswith("ag:"):
            _, accion, correo_id = (datos.split(":", 2) + ["", ""])[:3]
            usuario = f"Telegram ({callback.get('from', {}).get('first_name', 'admin')})"
            doc = agente_db.get_correo(correo_id)
            if accion == "enviar" and doc:
                _, aviso = enviar_respuesta(correo_id, doc.get("respuesta_borrador") or "", usuario)
            elif accion == "descartar" and doc:
                descartar(correo_id, usuario)
                aviso = "Listo: queda sin respuesta."
            elif doc:
                from webapp import agente_telegram
                aviso = agente_telegram.boton_correo(accion, doc, usuario)
        elif datos.startswith("fq:"):
            from webapp import agente_telegram
            aviso = agente_telegram.boton_faqs(datos, f"Telegram ({callback.get('from', {}).get('first_name', 'admin')})")
        if not lento:
            _tg("answerCallbackQuery", callback_query_id=callback["id"], text=aviso[:190])
        elif aviso:
            _tg("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=aviso[:1000])
        return

    msg = update.get("message") or {}
    if str(msg.get("chat", {}).get("id")) != str(TELEGRAM_CHAT_ID):
        return
    texto = msg.get("text") or msg.get("caption") or ""
    from workflows.event_manager import handle_command
    if msg.get("photo"):
        handle_command(texto, photo_data=_descargar_foto_tg(msg["photo"][-1]["file_id"]))
        return
    from webapp import agente_telegram
    respondido = (msg.get("reply_to_message") or {}).get("message_id")
    if texto.startswith("/"):
        respondido = None
    if respondido and texto and agente_telegram.respuesta_a_pregunta(respondido, texto):
        return
    doc = agente_db.get_correo_por_telegram(respondido) if respondido else None
    if not doc and (_comando_bloqueo(texto) or agente_telegram.comando(texto) or handle_command(texto)):
        return
    if doc and texto:
        ok, resultado, _ = reescribir(str(doc["_id"]), texto, usuario="Telegram")
        if ok:
            _cerrar_telegram(doc, "✏️ Hay una versión nueva abajo")
            avisar_telegram(agente_db.get_correo(str(doc["_id"])))
        else:
            _tg("sendMessage", chat_id=TELEGRAM_CHAT_ID, text=f"No se pudo reescribir: {resultado}")
