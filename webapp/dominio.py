"""Dominio propio (ipidet.org) y direcciones antiguas: ningún enlace ya enviado se pierde (2026-12-27).

Tres direcciones del mismo servicio o ligadas a él:
- **Dominio propio** (el de «Página web» en IPIDET y consejo): solo la página web. La raíz abre /web, las direcciones
  de WordPress llevan a su página equivalente y sus archivos (/wp-content/…) a `archivo_url`. El panel no se abre aquí.
- **Dirección de Render** (RENDER_EXTERNAL_URL): panel, webhooks e imágenes de correos. Sus enlaces /web/… pasan al
  dominio propio SOLO cuando «Dirección de la web» (`sitio_config.url_base`) ya es la del dominio propio: ese es el
  interruptor, y volver a poner la de Render lo apaga.
- **archivo_url**: WordPress, que queda como archivo de documentos.

Las redirecciones son 302 a propósito: un 301 queda guardado en el navegador y no se podría volver atrás.
"""
import os
import re
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from config import catalogos
from config.mongo_client import db
from webapp.sitio import config

# Lo que el dominio propio sirve tal cual; el resto son direcciones de WordPress o del panel.
_PROPIAS = ("/web/", "/api/web/", "/org/", "/correo-img/")
# De la dirección de Render nunca se mueve: recursos, API y el aviso de Niubiz (una página abierta sigue funcionando).
_QUEDAN = ("/web/api/", "/web/estatico/", "/web/img/", "/web/pagos/", "/web/compartir/", "/web/portada/")
_ARCHIVO = ("/wp-content/", "/wp-admin", "/wp-login.php", "/wp-json/", "/wp-includes/")
# Primer tramo de la dirección de WordPress → página web
_ANTIGUAS = {
    "admision": "/tramites", "registro": "/registro", "contacto": "/contacto", "politica-privacidad": "/privacidad",
    "quienes-somos": "/nosotros", "consejo-directivo": "/nosotros",
    "asociados": "/cuenta", "mi-cuenta": "/cuenta",
    "pagos": "/cuenta#cuotas", "producto": "/cuenta#cuotas", "categoria": "/cuenta#cuotas",
    "categoria-producto": "/cuenta#cuotas", "carrito": "/cuenta#cuotas", "finalizar-compra": "/cuenta#cuotas",
    "articulos": "/biblioteca", "biblioteca-ipidet": "/biblioteca", "ipidet-te-informa": "/biblioteca",
    "eventos": "/eventos", "conversatorio": "/eventos", "asamblea": "/eventos", "asambleas": "/eventos", "foro": "/eventos",
    "foros": "/eventos", "portafolio-eventos": "/eventos", "videos": "/grabaciones",
}


def _host(url: str) -> str:
    url = str(url or "").strip()
    return (urlsplit(url if "//" in url else f"//{url}").hostname or "").lower()


def render_host() -> str:
    return _host(os.getenv("RENDER_EXTERNAL_URL", ""))


def propio() -> str:
    """Dominio de la página web sin «www.» ("" si no está cargado o es el de Render)."""
    h = _host(catalogos.get_organizacion().get("web")).removeprefix("www.")
    return "" if h == render_host() else h


def activo() -> bool:
    """La página web ya vive en el dominio propio."""
    p = propio()
    return bool(p) and _host(config.cargar().get("url_base")).removeprefix("www.") == p


def _ficha_antigua(ruta: str) -> str:
    """Página del evento o la publicación que se trajo de esa dirección exacta de WordPress."""
    from webapp.sitio import eventos
    exacta = re.compile(r"^https?://(www\.)?" + re.escape(propio()) + re.escape(ruta.rstrip("/")) + r"/?$")
    for e in db.eventos_ipidet.find({"origen.wp_link": exacta, "publicar_web": {"$ne": False}, "estado": {"$ne": "cancelado"}},
                                    {"zoom_registrants": 0, "inscritos": 0}):
        if eventos.publicable(e):   # la misma regla de la página: nunca lleva a una ficha que no se muestra
            return f"/web/eventos/{e['_id']}"
    b = db.biblioteca.find_one({"origen.wp_link": exacta, "publicado": True}, {"_id": 1})
    return f"/web/biblioteca/{b['_id']}" if b else ""


def destino_antiguo(ruta: str, consulta: str = "") -> str:
    """A dónde va una dirección de WordPress. Siempre hay destino: lo desconocido abre el inicio."""
    if ruta.startswith(_ARCHIVO):
        archivo = str(config.cargar().get("archivo_url") or "").rstrip("/")
        if archivo and _host(archivo) != propio():
            return archivo + quote(ruta, safe="/%") + (f"?{consulta}" if consulta else "")
        return "/web"
    partes = [p for p in ruta.split("/") if p]
    if not partes:
        return "/web"
    if len(partes) > 1:
        ficha = _ficha_antigua(ruta)
        if ficha:
            return ficha
    pagina = _ANTIGUAS.get(partes[0].lower())
    return f"/web{pagina}" if pagina else "/web"


def robots() -> str:
    base = f"https://{propio()}"
    return ("User-agent: *\nDisallow: /web/api/\nDisallow: /web/cuenta\nDisallow: /web/pagar/\nDisallow: /web/empresa\n"
            f"Disallow: /web/firmas/\nDisallow: /web/directorio\n\nSitemap: {base}/sitemap.xml\n")


def mapa() -> str:
    from webapp.sitio import biblioteca, eventos
    ag = eventos.agenda(todos=True)
    rutas = ["", "/nosotros", "/eventos", "/grabaciones", "/biblioteca", "/tramites", "/contacto", "/registro"]
    rutas += [f"/eventos/{e['_id']}" for e in ag["proximos"] + ag["pasados"]]
    rutas += [f"/biblioteca/{b['_id']}" for b in biblioteca.listado(None)]
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"<url><loc>{escape(f'https://{propio()}/web{r}')}</loc></url>\n" for r in rutas) + "</urlset>\n")


def _responder(host: str, ruta: str, metodo: str, consulta: str) -> Response | None:
    """Respuesta para esta dirección, o None si la atiende la aplicación."""
    lee = metodo in ("GET", "HEAD")
    if host == render_host():
        if (lee and (ruta == "/web" or ruta.startswith("/web/")) and not ruta.startswith(_QUEDAN) and activo()):
            return RedirectResponse(f"https://{propio()}{quote(ruta, safe='/%')}" + (f"?{consulta}" if consulta else ""), 302)
        return None
    if not propio() or host.removeprefix("www.") != propio():
        return None
    if ruta == "/web" or ruta.startswith(_PROPIAS):
        return None
    if not lee:   # ni el panel ni los webhooks se atienden en el dominio público
        return PlainTextResponse("No encontrado", 404)
    if ruta == "/robots.txt":
        return PlainTextResponse(robots())
    if ruta == "/sitemap.xml":
        return Response(catalogos._cached("mapa_sitio", mapa) if config.publicada() else "", media_type="application/xml")
    return RedirectResponse(destino_antiguo(ruta, consulta), 302, headers={"Cache-Control": "no-store"})


class Dominio:
    """Middleware ASGI. Decide por la cabecera Host y scope["path"] (R13)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            host = next((v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"host"), "").split(":")[0].lower()
            resp = await run_in_threadpool(_responder, host, scope.get("path", ""), scope.get("method", "GET"),
                                           scope.get("query_string", b"").decode("latin-1"))
            if resp is not None:
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)
