"""Las acciones que guardan corren en su propio hilo, para que la pantalla de los demás no se detenga.

Toda ruta `async def` usa MongoDB de forma síncrona. Antes corrían en el bucle del servidor: mientras una guardaba (cada
consulta a Atlas tarda 0,1–0,2 s), nadie más recibía respuesta, ni siquiera un archivo. Ahora corren en un segundo bucle:

- El bucle del servidor solo recibe y entrega. Las rutas `def` (lecturas) siguen en sus hilos, en paralelo.
- Las `async def` y las tareas periódicas comparten ESTE bucle, uno solo: entre un `await` y el siguiente no se cruzan. Es la
  misma garantía de antes, y protege a las que revisan y luego escriben («¿ya tiene comprobante?» → crear) del doble clic.
- Lo que tarde de verdad (Gmail, Zoom, archivos) sigue yendo a un hilo con `await`, o a `webapp/trabajos.py`.

`instalar()` cambia el punto único por el que FastAPI llama a las rutas. Si una versión nueva de FastAPI lo moviera, todo
seguiría funcionando como antes; lo vigila `tests/test_no_bloquea.py`.
"""
import asyncio
import threading

import fastapi.routing as _fr
from starlette.requests import Request

_candado = threading.Lock()
_bucle: asyncio.AbstractEventLoop | None = None


def bucle() -> asyncio.AbstractEventLoop:
    global _bucle
    with _candado:
        if _bucle is None or _bucle.is_closed():
            _bucle = asyncio.new_event_loop()
            threading.Thread(target=_bucle.run_forever, name="guardado", daemon=True).start()
        return _bucle


def aqui() -> bool:
    try:
        return asyncio.get_running_loop() is _bucle
    except RuntimeError:
        return False


def lanzar(coro):
    """Deja una tarea corriendo en el bucle de guardado, desde cualquier hilo. Devuelve su Future."""
    return asyncio.run_coroutine_threadsafe(coro, bucle())


async def correr(coro):
    """Espera el resultado sin ocupar este bucle. Si quien espera se va, lo que se estaba guardando termina igual."""
    if aqui():
        return await coro
    return await asyncio.shield(asyncio.wrap_future(lanzar(coro)))


async def _leer_cuerpo(valores: dict) -> None:
    """El cuerpo llega por el bucle del servidor: se lee antes de cambiar de hilo (queda guardado en la solicitud)."""
    for req in valores.values():
        if not isinstance(req, Request) or req.method in ("GET", "HEAD") or req._stream_consumed:
            continue
        if "multipart" in (req.headers.get("content-type") or "").lower():
            await req.form()
        else:
            await req.body()


_original = _fr.run_endpoint_function


async def _correr_ruta(*, dependant, values, is_coroutine):
    if not is_coroutine:
        return await _original(dependant=dependant, values=values, is_coroutine=False)
    await _leer_cuerpo(values)
    return await correr(dependant.call(**values))


def instalar() -> None:
    _fr.run_endpoint_function = _correr_ruta
