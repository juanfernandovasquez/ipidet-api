"""
Tareas periódicas de la web (envíos programados, agente de correos). Se lanzan con asyncio.create_task() al arrancar.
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
    try:
        pendientes = pdb.get_envios_programados_pendientes()
    except Exception as exc:
        logger.error("Programados: error consultando pendientes — %s", exc)
        return

    if not pendientes:
        return

    for envio in pendientes:
        envio_id = envio["_id"]
        logger.info("Programados: ejecutando envío %s — '%s'", envio_id, envio.get("asunto", ""))

        # Marcar como enviando para evitar doble ejecución en caso de restart
        try:
            pdb.update_envio_programado_estado(envio_id, "enviando")
        except Exception as exc:
            logger.error("Programados: no se pudo marcar como enviando %s — %s", envio_id, exc)
            continue

        try:
            from webapp import envios
            r = await envios.ejecutar_programado(envio)
            pdb.update_envio_programado_estado(envio_id, "fallido" if r.get("error") else "enviado", resultado=r)
            logger.info("Programados: %s completado — %d enviados, %d fallidos", envio_id, r["enviados"], r["fallidos"])

        except Exception as exc:
            logger.error("Programados: error ejecutando %s — %s", envio_id, exc)
            try:
                pdb.update_envio_programado_estado(envio_id, "fallido",
                                                    resultado={"error": str(exc)})
            except Exception:
                pass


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
            cfg = catalogos.get_agente_config()
            if cfg.get("activo"):
                ultima = agente_db.get_estado().get("ultima_revision")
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
