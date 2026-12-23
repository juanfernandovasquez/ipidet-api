"""Imagen de vista previa (Open Graph) que muestran WhatsApp, LinkedIn y Facebook al compartir un enlace de la página web.

Esos servicios no aceptan SVG, así que las portadas prediseñadas (portadas.py) no sirven: aquí se dibuja un JPEG de
1200 × 630 con el título, el tipo y la fecha. Si el equipo subió una imagen propia del evento o de la publicación, se usa
esa. Las tipografías son las de la página (licencia OFL, en `fuentes/`): el servidor no tiene ninguna instalada.
"""
import io
import re
from functools import lru_cache
from pathlib import Path

from webapp.sitio import imagenes, portadas

ANCHO, ALTO, MARGEN = 1200, 630, 80
_AQUI = Path(__file__).parent
_CLARO, _LATON = (255, 255, 255), (232, 211, 166)


@lru_cache(maxsize=24)
def _fuente(nombre: str, tam: int, peso: int):
    from PIL import ImageFont
    f = ImageFont.truetype(str(_AQUI / "fuentes" / f"{nombre}.ttf"), tam)
    f.set_variation_by_axes([peso])
    return f


def _lineas(dibujo, texto: str, fuente, ancho: int) -> list[str]:
    lineas, actual = [], ""
    for p in texto.split():
        prueba = f"{actual} {p}".strip()
        if actual and dibujo.textlength(prueba, font=fuente) > ancho:
            lineas.append(actual)
            actual = p
        else:
            actual = prueba
    return lineas + ([actual] if actual else [])


@lru_cache(maxsize=1)
def _fondo():
    from PIL import Image
    alto = Image.linear_gradient("L")                                  # de oscuro (arriba a la izquierda) a claro
    base = Image.blend(alto, alto.rotate(90), 0.6).resize((ANCHO, ALTO), Image.BICUBIC)
    return Image.composite(Image.new("RGB", (ANCHO, ALTO), (20, 108, 59)), Image.new("RGB", (ANCHO, ALTO), (6, 35, 26)), base)


@lru_cache(maxsize=48)
def dibujar(titulo: str, rotulo: str, pie: str) -> bytes:
    from PIL import Image, ImageDraw
    im = _fondo().copy()
    d = ImageDraw.Draw(im)
    d.ellipse((ANCHO - 330, -210, ANCHO + 170, 290), outline=(70, 122, 88), width=2)
    with Image.open(_AQUI / "estatico" / "img" / "logo-blanco.png") as logo:
        logo = logo.convert("RGBA")
        logo.thumbnail((230, 78))
        im.paste(logo, (MARGEN, 58), logo)
    titulo = portadas.titulo_legible(titulo) or "IPIDET"
    for tam in (78, 68, 58, 50, 44):   # la letra más grande con la que el título entra en cuatro líneas
        fuente = _fuente("PlayfairDisplay", tam, 700)
        lineas = _lineas(d, titulo, fuente, ANCHO - 2 * MARGEN)
        if len(lineas) * tam * 1.2 <= 285:
            break
    else:
        lineas = lineas[:5]
        lineas[-1] = lineas[-1].rstrip(" ,.;:") + "…"
    y = 340 - len(lineas) * tam * 0.6
    if rotulo:
        d.rectangle((MARGEN, y - 28, MARGEN + 44, y - 25), fill=(180, 137, 58))
        d.text((MARGEN + 60, y - 27), rotulo.upper()[:44], font=_fuente("SourceSans3", 26, 700), fill=_LATON, anchor="lm")
    for i, linea in enumerate(lineas):
        d.text((MARGEN, y + i * tam * 1.2), linea, font=fuente, fill=_CLARO)
    if pie:
        d.text((MARGEN, ALTO - 62), pie[:80], font=_fuente("SourceSans3", 32, 600), fill=_CLARO, anchor="lm")
    salida = io.BytesIO()
    im.save(salida, "JPEG", quality=88, optimize=True)
    return salida.getvalue()


def _del_evento(ev: dict) -> tuple[str, str, str]:
    titulo = re.sub(r"(?i)^(conversatorio institucional|conversatorio|presentaci[oó]n( de libro)?)\s*[:|]\s*", "", ev.get("titulo") or "")
    pie = " · ".join(x for x in (portadas._fecha_larga(ev.get("fecha", "")), ev.get("hora") or "") if x)
    return titulo, (ev.get("tipo_evento") or "Evento").strip(), pie


def _de_publicacion(item: dict) -> tuple[str, str, str]:
    return item.get("titulo", ""), "Biblioteca IPIDET", (item.get("autores") or "")[:80]


def _del_sitio(cfg: dict) -> tuple[str, str, str]:
    return cfg.get("portada_titulo", ""), "", "Instituto Peruano de Investigación y Desarrollo Tributario"


def evento_jpg(ev: dict) -> bytes:
    return dibujar(*_del_evento(ev))


def publicacion_jpg(item: dict) -> bytes:
    return dibujar(*_de_publicacion(item))


def sitio_jpg(cfg: dict) -> bytes:
    return dibujar(*_del_sitio(cfg))


# `?v=` = huella de lo que dice la imagen: si cambia el título o la fecha, WhatsApp vuelve a pedirla.
def imagen_evento(ev: dict) -> str:
    return (imagenes.url(ev["portada_web_id"]) if ev.get("portada_web_id")
            else f"/web/compartir/evento/{ev['_id']}.jpg?v={portadas._version(*_del_evento(ev))}")


def imagen_publicacion(item: dict) -> str:
    return (item["portada"] if item.get("portada")   # `item` como lo entrega biblioteca.ver
            else f"/web/compartir/biblioteca/{item['_id']}.jpg?v={portadas._version(*_de_publicacion(item))}")


def imagen_sitio(cfg: dict) -> str:
    return f"/web/compartir/ipidet.jpg?v={portadas._version(*_del_sitio(cfg))}"


def resumen(texto: str, largo: int = 180) -> str:
    t = re.sub(r"\s+", " ", texto or "").strip()
    return t if len(t) <= largo else t[:largo].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"
