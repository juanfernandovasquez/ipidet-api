"""Archivos estáticos propios (CSS, JS, imágenes) con caché larga y versión automática.

Las plantillas piden `archivo?v={{ v_estatico('archivo') }}`: la versión es una huella del contenido, así que
cambia sola cuando cambia el archivo (no hay que acordarse de subir un número). Lo que llega con `?v=` se
guarda en el navegador un año; sin `?v=` se sigue preguntando al servidor cada vez, como antes.
"""
import hashlib
import os
from pathlib import Path
from urllib.parse import parse_qs

from fastapi.staticfiles import StaticFiles

_huellas: dict[str, tuple[float, str]] = {}


def version(carpeta, nombre: str) -> str:
    """Huella corta del archivo; se recalcula solo si cambió su fecha de modificación."""
    ruta = Path(carpeta) / nombre
    try:
        mtime = os.stat(ruta).st_mtime
    except OSError:
        return "0"
    clave = str(ruta)
    hit = _huellas.get(clave)
    if hit and hit[0] == mtime:
        return hit[1]
    huella = hashlib.md5(ruta.read_bytes()).hexdigest()[:10]
    _huellas[clave] = (mtime, huella)
    return huella


class EstaticosConVersion(StaticFiles):
    async def get_response(self, path: str, scope):
        respuesta = await super().get_response(path, scope)
        if respuesta.status_code in (200, 304) and "v" in parse_qs(scope.get("query_string", b"").decode("latin-1")):
            respuesta.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return respuesta
