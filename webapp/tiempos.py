"""Cuánto tarda cada pantalla y si el servidor se detuvo (Salud → Servicios). En memoria, desde el último arranque: sirve
para ver qué mejorar sin adivinar. No guarda quién entró ni qué buscó: solo la ruta, sin sus números ni identificadores."""
import asyncio
import re
import threading
import time
from collections import deque

_ID = re.compile(r"/(?:[0-9a-fA-F]{12,}|IPIDET-[^/]+|\d+)(?=/|\.|$)")
_MAX_RUTAS, _MUESTRAS = 400, 60
_candado = threading.Lock()
_rutas: dict[str, deque] = {}
_pausas: deque = deque(maxlen=500)      # (momento, segundos) en que el servidor no pudo atender a nadie


def anotar(metodo: str, ruta: str, segundos: float) -> None:
    clave = ("" if metodo == "GET" else "Guardar · ") + _ID.sub("/…", ruta)[:90]
    with _candado:
        if clave not in _rutas:
            if len(_rutas) >= _MAX_RUTAS:
                return
            _rutas[clave] = deque(maxlen=_MUESTRAS)
        _rutas[clave].append(segundos)


def mas_lentas(n: int = 6, minimo: int = 2) -> list[tuple[str, float, int]]:
    """[(ruta, segundos habituales (mediana), visitas)], de la más lenta a la más rápida."""
    with _candado:
        datos = [(k, sorted(v)) for k, v in _rutas.items() if len(v) >= minimo]
    return sorted(((k, v[len(v) // 2], len(v)) for k, v in datos), key=lambda x: -x[1])[:n]


def habitual() -> float | None:
    with _candado:
        todos = sorted(s for v in _rutas.values() for s in v)
    return todos[len(todos) // 2] if todos else None


def pausas(horas: int = 24) -> list[float]:
    desde = time.time() - horas * 3600
    return [s for t, s in list(_pausas) if t >= desde]


async def vigilar() -> None:
    """Corre en el bucle del servidor: si al despertar pasó de más, en ese rato nadie recibió respuesta."""
    while True:
        antes = time.perf_counter()
        await asyncio.sleep(0.5)
        retraso = time.perf_counter() - antes - 0.5
        if retraso > 0.3:
            _pausas.append((time.time(), retraso))


class Medidor:
    def __init__(self, app, omitir: tuple = ()):
        self.app, self.omitir = app, omitir

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith(self.omitir):
            return await self.app(scope, receive, send)
        antes, codigo = time.perf_counter(), 0

        async def enviar(msg):
            nonlocal codigo
            if msg["type"] == "http.response.start":
                codigo = msg["status"]
            await send(msg)

        await self.app(scope, receive, enviar)
        if 200 <= codigo < 400:
            anotar(scope.get("method", "GET"), scope["path"], time.perf_counter() - antes)
