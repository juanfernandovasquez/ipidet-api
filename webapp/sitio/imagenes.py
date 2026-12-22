"""Imágenes públicas de la página web guardadas en la base: flyers, portadas de la biblioteca y fotos de eventos.

Se traen una vez (por ejemplo, desde WordPress) para que la página web no dependa de otro servidor. Toda imagen se
vuelve a dibujar como JPEG (sin metadatos) con un lado máximo; las repetidas se guardan una sola vez (huella del
original). Se sirven en /web/img/{id}.jpg con caché larga: el contenido de un id nunca cambia.
"""
import hashlib
import io
import warnings
from collections import OrderedDict
from datetime import datetime, timezone

from bson import Binary, ObjectId
from fastapi.responses import Response

from config.mongo_client import db

imagenes_col = db.web_imagenes
MAX_ORIGINAL = 12_000_000
_MAX_PIXELES = 60_000_000


def asegurar_indices() -> None:
    try:
        imagenes_col.create_index("huella", unique=True)
    except Exception as e:  # noqa: BLE001
        print(f"[sitio] Aviso: índice web_imagenes.huella: {e}")


def url(img_id: str) -> str:
    return f"/web/img/{img_id}.jpg" if img_id else ""


def procesar(datos: bytes, lado: int = 1400, calidad: int = 82) -> tuple[bytes, int, int]:
    from PIL import Image, ImageOps
    if not datos or len(datos) > MAX_ORIGINAL:
        raise ValueError("La imagen está vacía o pesa demasiado.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(datos)) as im:
            if im.format not in ("JPEG", "PNG", "WEBP", "GIF"):
                raise ValueError("Formato de imagen no admitido.")
            if im.size[0] * im.size[1] > _MAX_PIXELES:
                raise ValueError("La imagen es demasiado grande.")
            im.load()
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                fondo = Image.new("RGB", im.size, (255, 255, 255))
                fondo.paste(im, mask=im.getchannel("A"))
                im = fondo
            im = im.convert("RGB")
            im.thumbnail((lado, lado), Image.LANCZOS)
            salida = io.BytesIO()
            im.save(salida, "JPEG", quality=calidad, optimize=True, progressive=True)
            return salida.getvalue(), im.size[0], im.size[1]


def guardar(datos: bytes, origen: str = "", lado: int = 1400) -> str:
    """Id de la imagen guardada (la misma imagen original devuelve el mismo id)."""
    huella = hashlib.sha256(datos).hexdigest()
    ya = imagenes_col.find_one({"huella": huella}, {"_id": 1})
    if ya:
        return str(ya["_id"])
    jpeg, ancho, alto = procesar(datos, lado)
    try:
        return str(imagenes_col.insert_one({
            "huella": huella, "datos": Binary(jpeg), "ancho": ancho, "alto": alto, "origen": origen[:500],
            "bytes": len(jpeg), "created_at": datetime.now(timezone.utc)}).inserted_id)
    except Exception:  # noqa: BLE001  (otra copia la guardó al mismo tiempo)
        ya = imagenes_col.find_one({"huella": huella}, {"_id": 1})
        if ya:
            return str(ya["_id"])
        raise


def desde_url(direccion: str, lado: int = 1400) -> str:
    """Descarga una imagen https y la guarda. ValueError si no se pudo."""
    import httpx
    if not direccion.startswith("https://"):
        raise ValueError("Solo enlaces https.")
    try:
        with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "IPIDET-migracion"}) as c:
            with c.stream("GET", direccion) as r:
                if r.status_code != 200:
                    raise ValueError(f"HTTP {r.status_code}")
                buf = bytearray()
                for parte in r.iter_bytes():
                    buf += parte
                    if len(buf) > MAX_ORIGINAL:
                        raise ValueError("Imagen demasiado grande.")
    except httpx.HTTPError as e:
        raise ValueError(f"No se pudo descargar: {e}") from e
    return guardar(bytes(buf), origen=direccion, lado=lado)


# Versión reducida para tarjetas (?w=640): la guardada mide hasta 1400 px y una tarjeta muestra ~400 px.
ANCHOS = (640,)
_MINIATURAS: "OrderedDict[str, bytes]" = OrderedDict()
_MAX_MINIATURAS = 400          # ~60 KB cada una: unos 25 MB en memoria como mucho


def url_chica(direccion: str) -> str:
    """La misma imagen en tamaño de tarjeta, solo si es de /web/img (las demás quedan igual)."""
    return f"{direccion}?w={ANCHOS[0]}" if direccion.startswith("/web/img/") and "?" not in direccion else direccion


def _miniatura(img_id: str, datos: bytes, ancho: int) -> bytes:
    clave = f"{img_id}:{ancho}"
    if clave in _MINIATURAS:
        _MINIATURAS.move_to_end(clave)
        return _MINIATURAS[clave]
    from PIL import Image
    with Image.open(io.BytesIO(datos)) as im:
        if im.size[0] <= ancho:
            chica = datos
        else:
            im = im.convert("RGB")
            im.thumbnail((ancho, ancho * 4), Image.LANCZOS)
            salida = io.BytesIO()
            im.save(salida, "JPEG", quality=80, optimize=True, progressive=True)
            chica = salida.getvalue()
    _MINIATURAS[clave] = chica
    while len(_MINIATURAS) > _MAX_MINIATURAS:
        _MINIATURAS.popitem(last=False)
    return chica


def respuesta(img_id: str, ancho: int = 0) -> Response:
    if not ObjectId.is_valid(img_id or "") or img_id != img_id.lower():
        return Response(status_code=404)
    cabeceras = {"Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"}
    if ancho in ANCHOS and f"{img_id}:{ancho}" in _MINIATURAS:
        return Response(_miniatura(img_id, b"", ancho), media_type="image/jpeg", headers=cabeceras)
    doc = imagenes_col.find_one({"_id": ObjectId(img_id)}, {"datos": 1})
    if not doc:
        return Response(status_code=404)
    datos = bytes(doc["datos"])
    if ancho in ANCHOS:
        datos = _miniatura(img_id, datos, ancho)
    return Response(datos, media_type="image/jpeg", headers=cabeceras)
