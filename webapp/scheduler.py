"""
Tareas periódicas de la web (envíos programados, agente de correos). Corren en el bucle de guardado (webapp/bucle.py).
No hay recordatorios de cobranza automáticos: todo aviso de cobro lo revisa y aprueba una persona en Comunicaciones
o en Fraccionamientos (decisión del usuario, 2026-12-22).
"""
import asyncio
import logging
from datetime import datetime, timezone

from config import catalogos
import webapp.db as pdb

logger = logging.getLogger("scheduler")

# Estado en memoria para el panel de control
_estado = {
    "ultimo_envio": None,   # datetime UTC del último ciclo completado
    "enviados":     0,
    "fallidos":     0,
    "activo":       False,
}


def get_estado() -> dict:
    return dict(_estado)


# ── Envíos programados ─────────────────────────────────────────────────────────

PROGRAMADOS_INTERVAL = 300  # 5 minutos


async def run_programados_scheduler():
    """Chequea cada 5 minutos si hay envíos masivos programados listos para enviarse."""
    logger.info("Scheduler de envíos programados iniciado")

    # Ejecutar inmediatamente al arrancar por si quedó algo pendiente del pasado
    await _ejecutar_programados()

    while True:
        await asyncio.sleep(PROGRAMADOS_INTERVAL)
        await _ejecutar_programados()


async def _ejecutar_programados():
    from webapp import envios
    try:
        cortados = await asyncio.to_thread(envios.cerrar_interrumpidos)
        if cortados:
            logger.warning("Programados: %d envío(s) se habían cortado a la mitad", cortados)
        pendientes = await asyncio.to_thread(pdb.get_envios_programados_pendientes)
    except Exception as exc:
        logger.error("Programados: error consultando pendientes — %s", exc)
        return

    if not pendientes:
        return

    for envio in pendientes:
        envio_id = envio["_id"]
        logger.info("Programados: ejecutando envío %s — '%s'", envio_id, envio.get("asunto", ""))

        try:
            if not await asyncio.to_thread(pdb.tomar_envio_programado, envio_id):
                continue   # se canceló o ya lo tomó otro servidor (durante una publicación hay dos)
            r = await envios.ejecutar(envio)
            logger.info("Programados: %s completado — %d enviados, %d fallidos", envio_id, r["enviados"], r["fallidos"])
        except Exception as exc:
            logger.error("Programados: error con %s — %s", envio_id, exc)


# ── Agente de correos ──────────────────────────────────────────────────────────

REBOTES_TICK = 1800  # segundos; Brevo se consulta una vez al día (webapp/brevo_rebotes.py)


async def run_rebotes_brevo_scheduler():
    """Pregunta a Brevo, una vez al día, qué correos rebotaron."""
    from webapp import brevo_rebotes
    await asyncio.sleep(90)  # deja terminar el arranque
    while True:
        try:
            res = await asyncio.to_thread(brevo_rebotes.revisar_si_toca)
            if res:
                logger.info("Rebotes de Brevo: %s", res)
        except Exception as exc:
            logger.error("Rebotes de Brevo: error en el scheduler — %s", exc)
        await asyncio.sleep(REBOTES_TICK)


AGENTE_TICK = 60  # segundos; la frecuencia real (intervalo_min) se edita en /inbox/configuracion


async def run_agente_correo_scheduler():
    """Revisa el correo cada `intervalo_min` minutos mientras el agente esté activo.

    El último UID leído y el candado viven en MongoDB: un reinicio no pierde ni repite correos.
    """
    from webapp import agente_correo, agente_db
    loop = asyncio.get_running_loop()
    await asyncio.sleep(20)  # deja terminar el arranque
    while True:
        try:
            cfg = await asyncio.to_thread(catalogos.get_agente_config)
            if cfg.get("activo"):
                ultima = (await asyncio.to_thread(agente_db.get_estado)).get("ultima_revision")
                intervalo = max(1, int(cfg.get("intervalo_min") or 20)) * 60
                if ultima and ultima.tzinfo is None:
                    ultima = ultima.replace(tzinfo=timezone.utc)
                if not ultima or (datetime.now(timezone.utc) - ultima).total_seconds() >= intervalo - 5:
                    resumen = await loop.run_in_executor(None, agente_correo.ciclo)
                    if resumen.get("nuevos") or resumen.get("error"):
                        logger.info("Agente de correos: %s", resumen)
        except Exception as exc:
            logger.error("Agente de correos: error en el scheduler — %s", exc)
        await asyncio.sleep(AGENTE_TICK)
