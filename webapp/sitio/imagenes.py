"""Imágenes públicas de la página web guardadas en la base: flyers, portadas de la biblioteca y fotos de eventos.

Se traen una vez (por ejemplo, desde WordPress) para que la página web no dependa de otro servidor. Toda imagen se
vuelve a dibujar como JPEG (sin metadatos) con un lado máximo; las repetidas se guardan una sola vez (huella del
original). Se sirven en /web/img/{id}.jpg con caché larga: el contenido de un id nunca cambia.
"""
import hashlib
import io
import warnings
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


def respuesta(img_id: str) -> Response:
    if not ObjectId.is_valid(img_id or "") or img_id != img_id.lower():
        return Response(status_code=404)
    doc = imagenes_col.find_one({"_id": ObjectId(img_id)}, {"datos": 1})
    if not doc:
        return Response(status_code=404)
    return Response(bytes(doc["datos"]), media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"})
