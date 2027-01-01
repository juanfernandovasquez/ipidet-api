"""Pruebas de la plataforma. NUNCA usan la base real: levantan un MongoDB local en una carpeta temporal, que se borra al
terminar, y reemplazan `config.mongo_client` antes de importar cualquier módulo de la plataforma. Tampoco salen a
internet (SUNAT, Brevo, Gmail, WooCommerce): toda conexión HTTP queda bloqueada.

    python -m unittest discover -s tests -t .

Necesitan MongoDB instalado en la computadora (mongod en el PATH o en Archivos de programa). Datos siempre inventados."""
import atexit
import glob
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import types

os.environ["MONGODB_URI"] = "mongodb://127.0.0.1:1"   # si algo se saltara el reemplazo, no encuentra ninguna base
if "config.mongo_client" in sys.modules or "webapp.db" in sys.modules:
    raise RuntimeError("La plataforma ya estaba importada: las pruebas deben arrancar en un proceso propio.")


def _mongod() -> str:
    ruta = shutil.which("mongod") or next(iter(sorted(glob.glob(r"C:\Program Files\MongoDB\Server\*\bin\mongod.exe"), reverse=True)), "")
    if not ruta:
        raise RuntimeError("Falta MongoDB en esta computadora (mongod) para correr las pruebas.")
    return ruta


with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    _PUERTO = _s.getsockname()[1]
_carpeta = tempfile.mkdtemp(prefix="ipidet_pruebas_")
_proceso = subprocess.Popen([_mongod(), "--dbpath", _carpeta, "--port", str(_PUERTO), "--bind_ip", "127.0.0.1"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

from pymongo import MongoClient  # noqa: E402

cliente = MongoClient("127.0.0.1", _PUERTO, serverSelectionTimeoutMS=20_000)


def _cerrar():
    cliente.close()
    _proceso.terminate()
    _proceso.wait(20)
    shutil.rmtree(_carpeta, ignore_errors=True)


atexit.register(_cerrar)
cliente.admin.command("ping")
from config.coleccion import Base  # noqa: E402 — la misma forma de leer que en producción
db = Base(cliente, "ipidet_pruebas")
_modulo = types.ModuleType("config.mongo_client")
_modulo.db, _modulo._client = db, cliente
sys.modules["config.mongo_client"] = _modulo

import httpx  # noqa: E402
import requests  # noqa: E402


def _sin_internet(*_a, **_k):
    raise ConnectionError("Las pruebas no salen a internet.")


httpx.HTTPTransport.handle_request = _sin_internet
httpx.AsyncHTTPTransport.handle_async_request = _sin_internet
requests.adapters.HTTPAdapter.send = _sin_internet


def limpiar():
    """Base vacía entre pruebas. Se niega si no es la base temporal."""
    assert db.client.address == ("127.0.0.1", _PUERTO) and db.name == "ipidet_pruebas"
    for nombre in db.list_collection_names():
        db[nombre].delete_many({})
    from config import catalogos
    catalogos.invalidar()
