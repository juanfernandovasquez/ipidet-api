"""
Agente de correos en la computadora (opcional).

En producción el agente corre dentro de la web (webapp/scheduler.py → agente_correo.ciclo)
y se configura en /inbox/configuracion. Este script ejecuta el mismo ciclo en local, por
ejemplo para probar cambios; el candado en MongoDB impide que choque con la web.
Los recordatorios de cuotas de fraccionamiento se envían desde la web (Fraccionamientos).
"""
import io
import os
import sys
import threading
import time


def _stdin_watchdog():
    """Muere cuando el launcher cierra el pipe de stdin (ventana cerrada)."""
    try:
        sys.stdin.read()
    except Exception:
        pass
    os._exit(0)


if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

from config import catalogos


def run():
    from webapp import agente_correo
    print("=" * 50)
    print("  IPIDET — agente de correos (local)")
    print("=" * 50)
    while True:
        cfg = catalogos.get_agente_config()
        resumen = agente_correo.ciclo(forzar="--forzar" in sys.argv)
        print(f"[{time.strftime('%H:%M:%S')}] {resumen}")
        time.sleep(max(1, int(cfg.get("intervalo_min") or 3)) * 60)


if __name__ == "__main__":
    if not sys.stdin.isatty():
        threading.Thread(target=_stdin_watchdog, daemon=True).start()
    run()
