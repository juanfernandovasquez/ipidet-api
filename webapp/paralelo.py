"""Varias lecturas a la vez. Cada consulta a Atlas tarda 0,1–0,2 s y casi todo es espera: diez en fila son dos segundos;
en paralelo, lo que tarde la más lenta. Solo lecturas que no dependan una de otra. Dentro de una pantalla no se anida sin
necesidad: cada grupo abre sus propios hilos."""
import contextvars
from concurrent.futures import ThreadPoolExecutor


def a_la_vez(tareas: dict, hilos: int = 8) -> dict:
    """{nombre: función sin argumentos} → {nombre: resultado}. Un error se lanza igual que si corrieran en fila."""
    if len(tareas) < 2:
        return {k: f() for k, f in tareas.items()}
    with ThreadPoolExecutor(max_workers=min(hilos, len(tareas)), thread_name_prefix="lectura") as grupo:
        futuros = {k: grupo.submit(contextvars.copy_context().run, f) for k, f in tareas.items()}
        return {k: f.result() for k, f in futuros.items()}
