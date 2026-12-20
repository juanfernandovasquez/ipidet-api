"""Imágenes prediseñadas de la página web: portadas de eventos y de publicaciones (SVG, 16:9).

Se dibujan con los datos de la ficha (título, tipo, fecha, expositores o autores), así que nunca quedan
recuadros vacíos. El equipo puede reemplazarlas por una imagen propia:
  - eventos: «Imagen de la web» en la ficha del evento (`portada_web_id`, en web_imagenes)
  - biblioteca: «Portada» en Sitio web → Biblioteca (`portada_id`)

El SVG se usa dentro de <img>: el navegador no carga nada externo ni ejecuta nada desde ahí. Todo texto se escapa.
"""
import base64
import hashlib
import re
from functools import lru_cache
from pathlib import Path
from xml.sax.saxutils import escape

from webapp.sitio import imagenes

ANCHO, ALTO = 1200, 675
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "setiembre", "octubre",
          "noviembre", "diciembre")

# Fondo por tipo: (color oscuro, color claro). Los tipos salen del catálogo; lo que no esté aquí usa «otros».
_PALETAS = {
    "conversatorio": ("#06231a", "#146c3b"),
    "presentacion":  ("#2a1d08", "#8a6420"),
    "foro":          ("#071f2b", "#1d5c6b"),
    "asamblea":      ("#0f1a14", "#3b5246"),
    "revistas":      ("#06231a", "#0f4a2c"),
    "libros":        ("#2a1d08", "#6f5019"),
    "articulos":     ("#0a2a1e", "#1f6b45"),
    "documentos-institucionales": ("#111c17", "#36493f"),
    "foros":         ("#071f2b", "#1d5c6b"),
    "otros":         ("#0a3020", "#18884a"),
}


@lru_cache(maxsize=1)
def _isotipo() -> str:
    datos = (Path(__file__).parent / "estatico" / "img" / "isotipo.png").read_bytes()
    return "data:image/png;base64," + base64.b64encode(datos).decode()


def _slug(texto: str) -> str:
    t = (texto or "").lower()
    for a, b in (("áàä", "a"), ("éèë", "e"), ("íìï", "i"), ("óòö", "o"), ("úùü", "u"), ("ñ", "n")):
        t = re.sub(f"[{a}]", b, t)
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-") or "otros"


def titulo_legible(t: str) -> str:
    """Un título escrito todo en mayúsculas se pasa a oración; las siglas (NIIF, SUNAT, IGV…) se conservan."""
    t = re.sub(r"\s+", " ", (t or "")).strip()
    letras = [c for c in t if c.isalpha()]
    if not letras or sum(c.isupper() for c in letras) / len(letras) < .8:
        return t
    # Tipo título (los nombres propios de los títulos en mayúsculas no se pierden); artículos y preposiciones en minúscula.
    palabras = []
    for i, p in enumerate(t.split(" ")):
        limpia = re.sub(r"[^\wÁÉÍÓÚÑÜ]", "", p)
        if limpia in _SIGLAS or re.fullmatch(r"[IVXLC]{1,6}", limpia) or re.fullmatch(r"\d.*", limpia):
            palabras.append(p)
        elif i and limpia.lower() in _MENORES:
            palabras.append(p.lower())
        else:
            palabras.append(re.sub(r"[A-Za-zÁÉÍÓÚÑÜáéíóúñü].*", lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), p, count=1))
    return " ".join(palabras)


_MENORES = {"a", "al", "de", "del", "el", "la", "las", "los", "en", "y", "e", "o", "u", "con", "para", "por", "sin",
            "sobre", "entre", "que", "su", "sus", "un", "una", "lo", "se", "desde", "hacia", "ante"}


_SIGLAS = {"NIIF", "NIC", "IGV", "IVA", "ISC", "ITF", "IR", "SUNAT", "IFA", "OCDE", "OMC", "IPIDET", "ILADT", "PUCP",
           "ESAN", "MEF", "BEPS", "LATAM", "EY", "KPMG", "BDO", "TF", "MYPE", "MYPES", "RUC", "CDI", "SIRE", "PLE", "IA",
           "SAC", "EIRL", "BCRP", "SBS", "SMV", "INEI", "CIAT", "ONU", "UIT", "ESG", "IGA", "CBCR", "TIC"}


def _envolver(texto: str, por_linea: int, max_lineas: int) -> list[str]:
    palabras, lineas, actual = texto.split(), [], ""
    for p in palabras:
        prueba = f"{actual} {p}".strip()
        if len(prueba) <= por_linea or not actual:
            actual = prueba
        else:
            lineas.append(actual)
            actual = p
    if actual:
        lineas.append(actual)
    if len(lineas) > max_lineas:
        lineas = lineas[:max_lineas]
        lineas[-1] = lineas[-1].rstrip(" ,.;:") + "…"
    return lineas


def _fecha_larga(valor: str) -> str:
    m = re.match(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", str(valor or ""))
    if not m:
        return ""
    a, mes, d = m.group(1), m.group(2), m.group(3)
    if mes and d and 1 <= int(mes) <= 12:
        return f"{int(d)} de {_MESES[int(mes) - 1]} de {a}"
    if mes and 1 <= int(mes) <= 12:
        return f"{_MESES[int(mes) - 1].capitalize()} de {a}"
    return a


def svg(titulo: str, rotulo: str, clave_tipo: str, linea_baja: str = "", detalle: str = "", marca_agua: str = "") -> str:
    oscuro, claro = _PALETAS.get(clave_tipo, _PALETAS["otros"])
    titulo = titulo_legible(titulo) or "IPIDET"
    n = len(titulo)
    tam, por_linea = (80, 23) if n <= 34 else (66, 28) if n <= 64 else (56, 33) if n <= 100 else (48, 39)
    lineas = _envolver(titulo, por_linea, 4)
    alto_titulo = len(lineas) * tam * 1.12
    y0 = 330 - alto_titulo / 2 + tam * .8
    textos = "".join(f'<tspan x="90" y="{y0 + i * tam * 1.12:.0f}">{escape(l)}</tspan>' for i, l in enumerate(lineas))
    renglones = "".join(f'<line x1="0" x2="{ANCHO}" y1="{y}" y2="{y}"/>' for y in range(40, ALTO, 40))
    agua = (f'<text x="{ANCHO - 40}" y="{ALTO + 40}" text-anchor="end" font-family="Georgia, \'Times New Roman\', serif" '
            f'font-size="300" fill="none" stroke="#e8d3a6" stroke-opacity=".16" stroke-width="2">{escape(marca_agua)}</text>'
            if marca_agua else "")
    abajo = ""
    if linea_baja:
        abajo += (f'<text x="90" y="{ALTO - 92}" font-family="\'Segoe UI\', Arial, sans-serif" font-size="30" '
                  f'font-weight="600" fill="#ffffff" fill-opacity=".92">{escape(linea_baja[:70])}</text>')
    if detalle:
        abajo += (f'<text x="90" y="{ALTO - 52}" font-family="\'Segoe UI\', Arial, sans-serif" font-size="24" '
                  f'fill="#e8d3a6">{escape(detalle[:80])}</text>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 {ANCHO} {ALTO}" '
        f'width="{ANCHO}" height="{ALTO}" role="img" aria-label="{escape(titulo, {chr(34): "&quot;"})}">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{oscuro}"/>'
        f'<stop offset="1" stop-color="{claro}"/></linearGradient>'
        f'<radialGradient id="r" cx=".85" cy="0" r=".9"><stop offset="0" stop-color="#4cc27c" stop-opacity=".28"/>'
        f'<stop offset="1" stop-color="#4cc27c" stop-opacity="0"/></radialGradient></defs>'
        f'<rect width="{ANCHO}" height="{ALTO}" fill="url(#g)"/><rect width="{ANCHO}" height="{ALTO}" fill="url(#r)"/>'
        f'<g stroke="#e8d3a6" stroke-opacity=".07" stroke-width="1">{renglones}</g>'
        f'<circle cx="{ANCHO - 120}" cy="110" r="230" fill="none" stroke="#e8d3a6" stroke-opacity=".22" stroke-width="2"/>'
        f'<circle cx="{ANCHO - 120}" cy="110" r="160" fill="none" stroke="#e8d3a6" stroke-opacity=".12" stroke-width="2"/>'
        f'{agua}'
        f'<image x="90" y="62" width="54" height="54" href="{_isotipo()}" xlink:href="{_isotipo()}"/>'
        f'<text x="158" y="99" font-family="\'Segoe UI\', Arial, sans-serif" font-size="26" font-weight="700" '
        f'letter-spacing="5" fill="#ffffff">IPIDET</text>'
        f'<rect x="90" y="{y0 - tam - 46:.0f}" width="44" height="3" fill="#b4893a"/>'
        f'<text x="148" y="{y0 - tam - 36:.0f}" font-family="\'Segoe UI\', Arial, sans-serif" font-size="24" '
        f'font-weight="700" letter-spacing="4" fill="#e8d3a6">{escape(rotulo.upper()[:40])}</text>'
        f'<text font-family="Georgia, \'Times New Roman\', serif" font-size="{tam}" font-weight="700" fill="#ffffff">{textos}</text>'
        f'{abajo}</svg>'
    )


def _version(*partes) -> str:
    return hashlib.sha1("|".join(str(p) for p in partes).encode()).hexdigest()[:10]


# ── Eventos ───────────────────────────────────────────────────────────────────

def _expositores(ev: dict) -> str:
    nombres = [x.get("nombre", "").strip() for x in ev.get("expositores") or [] if x.get("nombre")]
    if not nombres:
        return ""
    return ("Con " + ", ".join(nombres[:2]) + (" y otros" if len(nombres) > 2 else ""))[:80]


def evento_svg(ev: dict) -> str:
    t = (ev.get("tipo_evento") or "").strip()
    titulo = re.sub(r"(?i)^(conversatorio institucional|conversatorio|presentaci[oó]n( de libro)?)\s*[:|]\s*", "",
                    ev.get("titulo") or "")
    return svg(titulo, t or "Evento", _slug(t) if t else "otros", _fecha_larga(ev.get("fecha", "")),
               _expositores(ev), (ev.get("fecha") or "")[:4])


def imagen_evento(ev: dict) -> str:
    """La imagen que la web muestra del evento: la que subió el equipo o la prediseñada."""
    if ev.get("portada_web_id"):
        return imagenes.url(ev["portada_web_id"])
    v = _version(ev.get("titulo"), ev.get("tipo_evento"), ev.get("fecha"), _expositores(ev))
    return f"/web/portada/evento/{ev['_id']}.svg?v={v}"


# ── Biblioteca ────────────────────────────────────────────────────────────────

def biblioteca_svg(item: dict) -> str:
    tipo = (item.get("tipo") or "Publicación").strip()
    rotulo = tipo[:-1] if tipo.endswith("s") and tipo not in ("Foros",) else tipo
    return svg(item.get("titulo", ""), rotulo, _slug(tipo), (item.get("autores") or "")[:70],
               _fecha_larga(item.get("fecha", "")), (item.get("fecha") or "")[:4])


def imagen_biblioteca(item: dict) -> str:
    if item.get("portada_id"):
        return imagenes.url(item["portada_id"])
    v = _version(item.get("titulo"), item.get("tipo"), item.get("autores"), item.get("fecha"))
    return f"/web/portada/biblioteca/{item['_id']}.svg?v={v}"
