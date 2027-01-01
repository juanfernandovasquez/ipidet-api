"""Estilos de Tailwind ya preparados, para que el navegador no los fabrique en cada pantalla.

Antes cada página cargaba el compilador (400 KB de JavaScript) y armaba sus estilos en el equipo de quien la abría. Ahora
`static/tailwind.css` trae lo que usan todas las plantillas; lo genera `python construir_css.py` con ese mismo compilador.

Si alguien cambia una plantilla y olvida generarlo, la huella no coincide y `_head.html` vuelve solo al compilador: se ve igual,
solo más lento. `tests/test_tailwind.py` avisa antes de publicar."""
import hashlib
import os
import re
import threading
import time
from pathlib import Path

AQUI = Path(__file__).parent
CSS = AQUI / "static" / "tailwind.css"
_RE_CLASES_PY = re.compile(r"class=\\?[\"']([^\"']*)")
_visto: tuple[float, bool] | None = None


def fuentes() -> list[str]:
    """Todo texto de donde sale una clase: plantillas, los scripts propios y el HTML que arman los módulos."""
    textos = [f.read_text(encoding="utf-8") for f in sorted((AQUI / "templates").rglob("*.html"))]
    textos += [f.read_text(encoding="utf-8") for f in sorted((AQUI / "static").glob("*.js"))]
    textos.append("\n".join(" ".join(_RE_CLASES_PY.findall(f.read_text(encoding="utf-8"))) for f in sorted(AQUI.glob("*.py")) if f.name != "tailwind.py"))
    return [t.replace("\r\n", "\n") for t in textos]


def candidatas() -> list[str]:
    """Palabras que podrían ser una clase. Sobran muchas: el compilador ignora las que no conoce."""
    salida: set[str] = set()
    for t in fuentes():
        for corte in (r"[\s\"'`<>{}=;\\]+", r"[\s\"'`<>{}=;\\(),|?]+"):
            salida.update(w.strip(":.,") for w in re.split(corte, t) if 1 < len(w) < 90)
        for atributo in re.findall(r'class="([^"]*)"', t):          # clases con signos dentro: [&>*]:shrink-0
            salida.update(w for w in atributo.split() if 1 < len(w) < 90)
        for antes, tono in re.findall(r"([a-z:\-]*(?:bg|text|border|ring))-\{\{[^}]*\}\}(-\d+)?", t):   # bg-{{ color }}-100
            salida.update(f"{antes}-{x}{tono}" for x in (_COLORES if tono else ("left", "center", "right")))
    return sorted(w for w in salida if re.match(r"^[!a-z@\-\[]", w) and "{{" not in w and re.search(r"[a-z]", w))


_COLORES = ("slate gray red orange amber yellow lime green emerald teal cyan sky blue indigo violet purple fuchsia pink rose brand").split()


def huella() -> str:
    """De lo que decide los estilos: las clases posibles y la configuración. Un cambio de texto no obliga a regenerar."""
    conocidas = [w for w in candidatas() if re.search(r"[-:\[]", w) or w in _SUELTAS]
    return hashlib.sha256("\n".join([*conocidas, configuracion()]).encode()).hexdigest()[:16]


# Clases de Tailwind de una sola palabra: con ellas la huella no depende de las palabras de los textos.
_SUELTAS = set("absolute antialiased block border capitalize container contents fixed flex flow-root grid grow hidden inline invisible "
               "isolate italic lowercase outline relative resize ring rounded shadow shrink static sticky table transition truncate "
               "underline uppercase visible blur filter transform collapse".split())


def configuracion() -> str:
    cabeza = (AQUI / "templates" / "_head.html").read_text(encoding="utf-8").replace("\r\n", "\n")
    return re.search(r"tailwind\.config = (\{.*?\n  \});", cabeza, re.S).group(1)


def al_dia() -> bool:
    """¿El CSS preparado corresponde a las plantillas de hoy? En Render se mira una vez; en local, cada pocos segundos."""
    global _visto
    if os.getenv("RENDER"):
        if _visto is None:                       # leer todas las plantillas tarda en un servidor pequeño: nadie lo espera
            _visto = (0.0, True)
            threading.Thread(target=_revisar, daemon=True).start()
        return _visto[1]
    if _visto and time.monotonic() - _visto[0] < 5:
        return _visto[1]
    return _revisar()


def _revisar() -> bool:
    global _visto
    try:
        with CSS.open(encoding="utf-8") as f:
            ok = f"huella {huella()} " in f.readline()
    except OSError:
        ok = False
    _visto = (time.monotonic(), ok)
    return ok
