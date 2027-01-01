"""Páginas y API del sitio (/web).

Mientras `publicada` sea False solo lo ve el equipo con sesión del panel (vista previa).
Todas las rutas pasan por RutaSitio: publicación, mismo origen en los POST y cabeceras de seguridad.
La CSP solo admite scripts propios porque el sitio comparte dominio con el panel del equipo.
"""
import copy
import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Body, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from fastapi.templating import Jinja2Templates

from config import catalogos
from webapp import db as pdb
from webapp import fotos, organizacion, tributos
from webapp import seguridad
from webapp.sitio import compartir as compartir_img
from webapp.sitio import (admision, asistente, avisos, biblioteca, config, cuentas, empresas, eventos, identidad, imagenes, niubiz, ordenes,
                          pagos, portadas, registro, vitrina)
from webapp.web_publica import _TEMAS_CONTACTO, _ficha_publico, _ip, dato_persona, email_valido

logger = logging.getLogger(__name__)
AQUI = Path(__file__).parent
BASE = "/web"
MAX_CUERPO = ordenes.MAX_ARCHIVO + 200_000

plantillas = Jinja2Templates(directory=str(AQUI / "plantillas"))
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "setiembre", "octubre",
          "noviembre", "diciembre")


def _partes_fecha(valor) -> dict:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(valor or ""))
    solo_mes = re.fullmatch(r"(\d{4})-(\d{2})", str(valor or "").strip())
    if solo_mes and 1 <= int(solo_mes.group(2)) <= 12:   # publicaciones con mes y año: «setiembre de 2026»
        mes = _MESES[int(solo_mes.group(2)) - 1]
        return {"dia": "", "mes": mes[:3], "anio": solo_mes.group(1), "larga": f"{mes} de {solo_mes.group(1)}"}
    if not m or not 1 <= int(m.group(2)) <= 12:
        return {"dia": "", "mes": "", "anio": "", "larga": ""}
    a, mes, d = m.group(1), _MESES[int(m.group(2)) - 1], int(m.group(3))
    return {"dia": d, "mes": mes[:3], "anio": a, "larga": f"{d} de {mes} de {a}"}


def _titulo_corto(t: str) -> str:
    return re.sub(r"(?i)^(conversatorio( institucional)?|presentaci[oó]n( de libro)?)\s*[:|]\s*", "", t or "")


plantillas.env.filters.update(soles=config.soles, fecha=_partes_fecha, corto=_titulo_corto,
                              enlace=config.url_segura, legible=portadas.titulo_legible, chica=imagenes.url_chica)
plantillas.env.globals.update(B=BASE)
# ?v= con la huella del archivo: cambia sola al cambiar el CSS o el JS (webapp/estaticos.py)
from webapp import estaticos as _estaticos
plantillas.env.globals["v_estatico"] = lambda nombre: _estaticos.version(AQUI / "estatico", nombre)

_NIUBIZ_JS = "https://static-content.vnforapps.com https://static-content-qas.vnforapps.com"
_NIUBIZ_API = "https://*.vnforapps.com https://*.vnforappstest.com"
# La página de pago con tarjeta carga el formulario de Niubiz (su script, su ventana y sus llamadas).
_CSP_NIUBIZ = "; ".join((
    "default-src 'self'", f"script-src 'self' {_NIUBIZ_JS}", "object-src 'none'", "base-uri 'self'",
    f"form-action 'self' {_NIUBIZ_API}", "frame-ancestors 'self'", f"connect-src 'self' {_NIUBIZ_API}", "img-src 'self' https: data:",
    f"style-src 'self' 'unsafe-inline' https://fonts.googleapis.com {_NIUBIZ_JS}", f"font-src https://fonts.gstatic.com {_NIUBIZ_JS}",
    f"frame-src https://www.youtube-nocookie.com https://www.youtube.com {_NIUBIZ_API}",
))
_CSP = "; ".join((
    "default-src 'self'", "script-src 'self'", "object-src 'none'", "base-uri 'self'", "form-action 'self'",
    "frame-ancestors 'self'", "connect-src 'self'", "img-src 'self' https: data:",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com", "font-src https://fonts.gstatic.com",
    "frame-src https://www.youtube-nocookie.com https://www.youtube.com",
))


def visible(request: Request) -> bool:
    """Publicada, o vista previa de alguien del equipo con sesión del panel."""
    return bool(request.session.get("user_email")) or config.publicada()


def _mismo_origen(request: Request) -> bool:
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        return False
    origen = request.headers.get("origin")
    if not origen:
        return True
    propios = {request.headers.get("host", ""), request.headers.get("x-forwarded-host", "")} - {""}
    try:
        return urlsplit(origen).netloc in propios
    except ValueError:
        return False


def _asegurar(resp: Response, publicada: bool) -> Response:
    con_niubiz = "x-csp-niubiz" in resp.headers
    if con_niubiz:
        del resp.headers["x-csp-niubiz"]
    resp.headers["Content-Security-Policy"] = _CSP_NIUBIZ if con_niubiz else _CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    # YouTube necesita el origen: con no-referrer el reproductor da error 153.
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if "immutable" not in resp.headers.get("cache-control", ""):   # las imágenes de /web/img sí se guardan en caché
        resp.headers["Cache-Control"] = "private, no-store"
    if not publicada:
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


class RutaSitio(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def manejar(request: Request) -> Response:
            publicada = await run_in_threadpool(config.publicada)
            ruta = request.scope["path"]   # request.url.path se altera con la cabecera Host
            api = ruta.startswith(f"{BASE}/api/")
            if not publicada and not request.session.get("user_email"):
                if api:
                    return _asegurar(_error("La web todavía no está publicada.", 404), False)
                return _asegurar(HTMLResponse(
                    '<!doctype html><html lang="es"><meta charset="utf-8"><title>IPIDET</title>'
                    "<p>Esta página todavía no está publicada.</p>", status_code=404), False)
            # Aviso de Niubiz desde su ventana de pago: llega de otro origen y como formulario. Es seguro porque
            # solo confirma si NUESTRO servidor obtiene la autorización de Niubiz para esa compra y ese monto.
            aviso_niubiz = request.method == "POST" and re.fullmatch(rf"{BASE}/pagos/niubiz/[0-9a-f]{{24}}/\d{{1,12}}", ruta)
            if request.method != "GET" and not aviso_niubiz:
                foto = ruta == f"{BASE}/api/foto"
                archivo = ruta.endswith("/informar") or foto
                tipo = request.headers.get("content-type", "").split(";")[0].strip().lower()
                if not _mismo_origen(request) or tipo != ("multipart/form-data" if archivo else "application/json"):
                    return _asegurar(_error("Solicitud no válida.", 403), publicada)
                largo = request.headers.get("content-length", "")
                tope = fotos.MAX_ARCHIVO + 200_000 if foto else MAX_CUERPO if archivo else 50_000
                if not largo.isdigit() or int(largo) > tope:
                    return _asegurar(_error("El envío es demasiado grande. " + ("La foto admite hasta 8 MB." if foto
                                            else "La constancia admite hasta 4 MB."), 413), publicada)
            try:
                resp = await original(request)
            except ordenes.Invalido as e:
                resp = _error(str(e))
            except HTTPException as e:
                if api:
                    resp = _error("No encontrado." if e.status_code == 404 else str(e.detail), e.status_code)
                else:
                    resp = await run_in_threadpool(_pagina, request, "error.html", "", e.status_code)
            return _asegurar(resp, publicada)

        return manejar


router = APIRouter(prefix=BASE, route_class=RutaSitio)


def _error(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


def _bien(**datos) -> JSONResponse:
    return JSONResponse({"ok": True, **datos})


def _siguiente(valor: str) -> str:
    """Solo rutas de este sitio: ni otros dominios ni el panel."""
    v = str(valor or "")
    return v if re.fullmatch(r"/web(/[A-Za-z0-9_-]+)*", v) else f"{BASE}/cuenta"


def _og_evento(ev: dict) -> dict:
    fecha = _partes_fecha(ev.get("fecha"))["larga"]
    return {"imagen": compartir_img.imagen_evento(ev), "tipo": "article",
            "texto": compartir_img.resumen(". ".join(x for x in (fecha, ev.get("descripcion") or "") if x))}


def _og(request: Request, cfg: dict, og: dict | None) -> dict:
    """Vista previa al compartir (Open Graph). Las direcciones van completas: WhatsApp no acepta rutas relativas."""
    og, base = og or {}, (cfg.get("url_base") or "").rstrip("/")
    absoluta = lambda ruta: base + ruta.removeprefix(BASE) if base.startswith("https://") else ""  # noqa: E731
    return {"imagen": absoluta(og.get("imagen") or compartir_img.imagen_sitio(cfg)), "url": absoluta(request.scope["path"]),
            "texto": og.get("texto") or cfg.get("descripcion", ""), "tipo": og.get("tipo", "website")}


def _pagina(request: Request, plantilla: str, activa: str = "", codigo: int = 200, og: dict | None = None, **kw) -> HTMLResponse:
    cfg = config.cargar()
    kw["og"] = _og(request, cfg, og)
    return plantillas.TemplateResponse(request, plantilla, {
        "cfg": cfg, "c": config.contacto(), "persona": cuentas.persona(request), "activa": activa,
        "vista_previa": not cfg.get("publicada"), "hoy": config.hoy(),
        "anios": int(config.hoy()[:4]) - int(str(cfg.get("fundacion") or config.hoy())[:4]),
        **kw,
    }, status_code=codigo)


def _a_ingresar(request: Request) -> RedirectResponse:
    return RedirectResponse(f"{BASE}/ingresar?next={quote(request.scope["path"], safe='')}", status_code=303)


def _con_cuenta(request: Request) -> dict:
    p = cuentas.persona(request)
    if not p or not p["registrada"]:
        raise HTTPException(401, "Ingresa a tu cuenta para continuar.")
    return p


def _de_la_solicitud(p: dict, o: dict | None) -> dict:
    """Quien actúa sobre esa solicitud: la propia persona o, si es de un socio al que asiste, en nombre de él. 404 si no es suya."""
    if ordenes.es_de(o, p):
        return p
    por = asistente.en_nombre_de(p, o["member_id"]) if o and o.get("member_id") and o.get("tipo") in ("cuota", "evento") else None
    if not por or not ordenes.es_de(o, por):
        raise HTTPException(404)
    return por


def _limite(clave: str, maximo: int, segundos: int = 3600) -> None:
    if not cuentas.permitido(clave, maximo, segundos):
        raise HTTPException(429, "Recibimos varios intentos seguidos. Espera unos minutos e inténtalo de nuevo.")


# ── Institución ───────────────────────────────────────────────────────────────

_VITRINA: dict[str, tuple[float, object]] = {}
_REFRESCANDO: set[str] = set()
_VITRINA_FRESCA = 60          # segundos: después se recalcula en segundo plano
_VITRINA_MAXIMA = 3600        # más vieja que esto no se muestra: se espera el cálculo


def _guardado(clave: str, cargar):
    """Caché de la web pública que nunca hace esperar: pasado un minuto entrega lo guardado y lo recalcula en
    segundo plano (cada consulta a Atlas tarda ~0,2 s y la portada hacía más de quince)."""
    hit, ahora = _VITRINA.get(clave), time.monotonic()
    if hit and ahora - hit[0] < _VITRINA_FRESCA:
        return hit[1]
    if hit and ahora - hit[0] < _VITRINA_MAXIMA:
        if clave not in _REFRESCANDO:
            _REFRESCANDO.add(clave)

            def _refrescar():
                try:
                    _VITRINA[clave] = (time.monotonic(), cargar())
                except Exception:
                    logger.exception("No se pudo refrescar %s", clave)
                finally:
                    _REFRESCANDO.discard(clave)
            threading.Thread(target=_refrescar, daemon=True).start()
        return hit[1]
    valor = cargar()
    _VITRINA[clave] = (time.monotonic(), valor)
    return valor


def precalentar() -> None:
    """Al arrancar el servidor: lo que la portada y las listas leen de la base, ya guardado."""
    for clave, cargar in (("inicio", lambda: _datos_inicio()), ("nosotros", lambda: _datos_nosotros()),
                          ("agenda_todos", lambda: eventos.agenda(todos=True)), ("agenda", eventos.agenda),
                          ("biblioteca", lambda: biblioteca.listado(None)), ("revista", biblioteca.ultima_revista),
                          ("grabaciones", lambda: eventos.biblioteca(None))):
        try:
            _guardado(clave, cargar)
        except Exception:
            logger.exception("No se pudo precalentar %s", clave)


def _al_paso(request: Request, clave: str, cargar):
    """Lo que ve cualquier visitante sin cuenta sale de `_guardado`. El equipo con sesión del panel lo ve siempre
    al día (así comprueba enseguida lo que acaba de cambiar). Se entrega una copia: las rutas agregan campos."""
    if request.session.get("user_email"):
        return cargar()
    return copy.deepcopy(_guardado(clave, cargar))


def _consejo_vigente() -> list[dict]:
    return _guardado("consejo", lambda: organizacion.consejo(incluir_anteriores=False, con_panel=False)["vigente"])


def _consejo() -> list[dict]:
    vigente = _consejo_vigente()
    if vigente:
        return [{"nombre": d["nombre"].title() if d["nombre"].isupper() else d["nombre"],
                 "cargo": d.get("cargo", ""),
                 "foto": (f"{BASE}/consejo/{quote(d['member_id'], safe='')}/foto?v={d['foto_at']}" if d.get("foto_at")
                          else config.url_segura(d.get("foto_url", "")))} for d in vigente]
    return [{"nombre": n, "cargo": c, "foto": config.url_segura(f)}
            for n, c, f in config.cargar().get("consejo_respaldo") or []]


def _anios() -> int:
    cfg = config.cargar()
    return int(config.hoy()[:4]) - int(str(cfg.get("fundacion") or config.hoy())[:4])


def _convocatoria_resumen() -> dict | None:
    """Para las llamadas a asociarse: si hoy se reciben postulaciones y hasta cuándo."""
    from webapp import convocatorias
    w = convocatorias.para_la_web()
    if not w:
        return None
    e = w["estado"]
    return {"nombre": w["conv"].get("nombre", ""), "abierta": e.get("abierta"), "limite": e.get("limite_texto", ""),
            "dias": e.get("dias_al_limite")}


def _datos_inicio() -> dict:
    """Todo lo de la portada que no depende de quién la mira."""
    ag = eventos.agenda()
    cfg = config.cargar()
    consejo, cuotas = _consejo(), config.cuotas()
    return {
        "proximo": ag["proximos"][0] if ag["proximos"] else None,
        "proximos": ag["proximos"][:4], "realizados": ag["pasados"][:6],
        "presidencia": next((p for p in consejo if p["cargo"].lower().startswith("president")), None),
        "aliadas": [{"nombre": a.get("siglas") or a.get("nombre", ""), "web": config.url_segura(a.get("web", ""))}
                    for a in pdb.alianzas_col.find({"estado": "aliada"}, {"nombre": 1, "siglas": 1, "web": 1}).limit(20)],
        "cifras": vitrina.cifras(cfg, _anios()), "beneficios": vitrina.beneficios(),
        "cuotas": cuotas, "al_mes": vitrina.cuota_mensual(cuotas),
        "foto": vitrina.foto_portada(cfg), "fotos": vitrina.fotos_recientes(), "testimonios": vitrina.testimonios(),
        "enlaces": vitrina.enlaces_interes(), "convocatoria": _convocatoria_resumen(),
    }


@router.get("")
def inicio(request: Request):
    persona = cuentas.persona(request)
    datos = _al_paso(request, "inicio", _datos_inicio)
    revista = (biblioteca.ultima_revista(persona) if persona
               else _al_paso(request, "revista", biblioteca.ultima_revista))
    return _pagina(request, "inicio.html", "inicio", revista=revista, **datos)


def _datos_nosotros() -> dict:
    consejo = _consejo()
    return {"consejo": consejo, "cifras": vitrina.cifras(config.cargar(), _anios()),
            "profesiones": vitrina.profesiones(), "enlaces": vitrina.enlaces_interes(),
            "presidencia": next((p for p in consejo if p["cargo"].lower().startswith("president")), None)}


@router.get("/nosotros")
def nosotros(request: Request):
    return _pagina(request, "nosotros.html", "nosotros", **_al_paso(request, "nosotros", _datos_nosotros))


@router.get("/consejo/{member_id}/foto")
def foto_consejo(member_id: str):
    """Pública solo la foto de quien está hoy en el consejo directivo."""
    if not any(d.get("member_id") == member_id for d in _consejo_vigente()):
        raise HTTPException(404)
    return fotos.respuesta(member_id, "public, max-age=3600")


@router.get("/tramites")
def tramites(request: Request):
    valores = config.marcadores()
    cfg = config.cargar()
    from webapp import convocatorias
    w = _al_paso(request, "convocatoria_web", convocatorias.para_la_web)
    p = cuentas.persona(request)
    mia = convocatorias.de_la_persona(p["email"]) if p and not p.get("socio") else None
    cuotas = _al_paso(request, "cuotas", config.cuotas)
    return _pagina(request, "tramites.html", "tramites", cuotas=cuotas, convocatoria=w,
                   beneficios=vitrina.beneficios(), testimonios=vitrina.testimonios(), profesiones=vitrina.profesiones(),
                   al_mes=vitrina.cuota_mensual(cuotas),
                   # Se puede postular hasta la fecha límite (también antes de que abra); después, solo pedir aviso.
                   recibe=(not w) or w["estado"]["dias_al_limite"] is None or w["estado"]["dias_al_limite"] >= 0,
                   postulacion_abierta=bool(mia and mia["abierta"]),
                   preguntas=[(q, config.rellenar(r, valores)) for q, r in cfg.get("preguntas") or []])


@router.get("/contacto")
def contacto(request: Request):
    return _pagina(request, "contacto.html", "contacto", temas=_TEMAS_CONTACTO)


@router.get("/privacidad")
def privacidad(request: Request):
    return _legal(request, "privacidad", "Política de privacidad")


@router.get("/terminos")
def terminos(request: Request):
    return _legal(request, "terminos", "Términos y condiciones")


def _legal(request: Request, clave: str, titulo: str):
    valores = config.marcadores()
    parrafos = [config.rellenar(x, valores) for x in config.cargar().get(clave) or []]
    return _pagina(request, "legal.html", titulo=titulo, parrafos=parrafos)


# ── Eventos y grabaciones ─────────────────────────────────────────────────────

@router.get("/eventos")
def lista_eventos(request: Request):
    # la página de eventos es el archivo completo; el inicio, solo lo reciente
    ag = _al_paso(request, "agenda_todos", lambda: eventos.agenda(todos=True))
    return _pagina(request, "eventos.html", "eventos", proximos=ag["proximos"], realizados=ag["pasados"],
                   filtros=eventos.filtros_de(ag["pasados"]))


@router.get("/eventos/{evento_id}")
def ver_evento(request: Request, evento_id: str):
    ev, p = eventos.por_id(evento_id), cuentas.persona(request)
    if not ev:
        raise HTTPException(404)
    mios = eventos.eventos_de(p)
    if not eventos.publicable(ev) and evento_id not in mios:
        raise HTTPException(404)
    orden = None
    if p:
        orden = next((o for o in ordenes.de_persona(p)
                      if o.get("evento_id") == evento_id and o.get("activa")), None)
    inscrito = evento_id in mios
    return _pagina(request, "evento.html", "eventos", og=_og_evento(ev),
                   ev={"_id": ev["_id"], "titulo": ev.get("titulo", ""), "fecha": ev.get("fecha", ""),
                       "hora": ev.get("hora", ""), "lugar": ev.get("lugar", ""), "modalidad": ev.get("modalidad", ""),
                       "descripcion": ev.get("descripcion", ""), "flyer": eventos.flyer(ev),
                       "imagen": portadas.imagen_evento(ev), "titulo_web": portadas.titulo_legible(ev.get("titulo", "")),
                       "tipo_texto": eventos.tipo(ev)[1],
                       "asistentes": eventos.asistentes_a_mostrar(eventos.asistentes_de([ev["_id"]]).get(ev["_id"], 0))
                       if (ev.get("fecha") or "") < config.hoy() else 0,
                       "limite": ev.get("fecha_limite_inscripcion", ""),
                       "precio_texto": eventos.texto_precio(ev), "de_pago": ev.get("cobro") == "pago",
                       "con_igv": ev.get("cobro") == "pago" and eventos.afectacion(ev) == tributos.GRAVADO,
                       "proximo": (ev.get("fecha") or "") >= config.hoy(),
                       "externo": config.url_segura(ev.get("link_registro", "")),
                       # El enlace de la sesión solo lo recibe quien está inscrito.
                       "sesion": config.url_segura(ev.get("link_zoom", ""))
                       if inscrito and (ev.get("fecha") or "") >= config.hoy() else "",
                       "expositores": [{k: x.get(k, "") for k in ("nombre", "titulo", "empresa")}
                                       for x in ev.get("expositores") or [] if x.get("confirmado")],
                       "fotos": [imagenes.url(x) for x in (ev.get("fotos_ids") or [])[:40]]},
                   inscripcion=eventos.estado_inscripcion(ev), inscrito=inscrito, orden=orden,
                   mi_precio=eventos.precio(ev, bool(p and p.get("socio"))),
                   asistidos=asistente.asistidos(p) if eventos.estado_inscripcion(ev) == "abierta" else [],
                   con_grabacion=bool(eventos.grabaciones_de(ev))
                   and eventos.se_anuncia(ev, eventos.acceso(ev, p, mios)))


@router.get("/img/{img_id}.jpg")
def imagen(img_id: str, w: int = 0):
    return imagenes.respuesta(img_id, w)


def _svg(contenido: str) -> Response:
    return Response(contenido, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


def _evento_con_portada(evento_id: str) -> dict:
    """Solo eventos que la web muestra (o cuya grabación se anuncia); si no, 404."""
    ev = eventos.por_id(evento_id)
    if not ev or ev.get("estado") == "cancelado" or not (eventos.publicable(ev) or eventos.grabaciones_de(ev)):
        raise HTTPException(404)
    if eventos.nivel_vigente(ev) == "oculta" and not eventos.publicable(ev):
        raise HTTPException(404)
    return ev


@router.get("/portada/evento/{evento_id}.svg")
def portada_evento(evento_id: str):
    return _svg(portadas.evento_svg(_evento_con_portada(evento_id)))


def _publicacion_con_portada(item_id: str) -> dict:
    if not config.id_valido(item_id):
        raise HTTPException(404)
    item = biblioteca.biblioteca_col.find_one({"_id": ObjectId(item_id), "publicado": True}, {"parrafos": 0})
    if not item:
        raise HTTPException(404)
    return item


@router.get("/portada/biblioteca/{item_id}.svg")
def portada_biblioteca(item_id: str):
    return _svg(portadas.biblioteca_svg(_publicacion_con_portada(item_id)))


def _jpg(contenido: bytes) -> Response:
    return Response(contenido, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.get("/compartir/ipidet.jpg")
def compartir_sitio():
    return _jpg(compartir_img.sitio_jpg(config.cargar()))


@router.get("/compartir/evento/{evento_id}.jpg")
def compartir_evento(evento_id: str):
    return _jpg(compartir_img.evento_jpg(_evento_con_portada(evento_id)))


@router.get("/compartir/biblioteca/{item_id}.jpg")
def compartir_biblioteca(item_id: str):
    return _jpg(compartir_img.publicacion_jpg(_publicacion_con_portada(item_id)))


@router.get("/biblioteca")
def lista_biblioteca(request: Request):
    persona = cuentas.persona(request)
    if persona:
        filas, revista = biblioteca.listado(persona), biblioteca.ultima_revista(persona)
    else:
        filas = _al_paso(request, "biblioteca", lambda: biblioteca.listado(None))
        revista = _al_paso(request, "revista", biblioteca.ultima_revista)
    return _pagina(request, "biblioteca.html", "biblioteca", tipos=biblioteca.tipos_usados(filas), revista=revista,
                   filas=[f for f in filas if not revista or f["_id"] != revista["_id"]],
                   numero=biblioteca.numero_revista(revista))


@router.get("/biblioteca/{item_id}")
def ver_biblioteca(request: Request, item_id: str):
    persona = cuentas.persona(request)
    item = biblioteca.ver(item_id, persona)
    if not item:
        raise HTTPException(404)
    ag = _al_paso(request, "agenda", eventos.agenda)
    base = (config.cargar().get("url_base") or "").rstrip("/")
    enlace = f"{base}/biblioteca/{item_id}" if base.startswith("https://") else ""
    return _pagina(request, "biblioteca_item.html", "biblioteca", item=item,
                   og={"imagen": compartir_img.imagen_publicacion(item), "texto": compartir_img.resumen(item.get("descripcion")),
                       "tipo": "article"},
                   relacionados=biblioteca.relacionados(item_id, item["tipo"], persona),
                   proximo=ag["proximos"][0] if ag["proximos"] else None, enlace=enlace,
                   compartir=quote(f"{item['titulo']} — Biblioteca IPIDET {enlace}".strip(), safe=""),
                   enlace_cod=quote(enlace, safe=""))


@router.get("/grabaciones")
def lista_grabaciones(request: Request):
    persona = cuentas.persona(request)
    filas = eventos.biblioteca(persona) if persona else _al_paso(request, "grabaciones", lambda: eventos.biblioteca(None))
    return _pagina(request, "grabaciones.html", "grabaciones", filas=filas, niveles=eventos.NIVELES,
                   cerradas=sum(1 for g in filas if not g["acceso"]["puede"]))


@router.get("/grabaciones/{evento_id}")
def ver_grabacion(request: Request, evento_id: str):
    ev, p = eventos.por_id(evento_id), cuentas.persona(request)
    partes = eventos.grabaciones_de(ev) if ev else []
    if not partes:
        raise HTTPException(404)
    ac = eventos.acceso(ev, p, eventos.eventos_de(p))
    if not eventos.se_anuncia(ev, ac):
        raise HTTPException(404)
    return _pagina(request, "grabacion.html", "grabaciones", og=_og_evento(ev),
                   ev={"_id": ev["_id"], "titulo": portadas.titulo_legible(ev.get("titulo", "")), "fecha": ev.get("fecha", ""),
                       "flyer": eventos.flyer(ev), "imagen": portadas.imagen_evento(ev), "desde": ev.get("grabacion_desde", "")},
                   ac=ac, niveles=eventos.NIVELES,
                   partes=partes if ac["puede"] else [])   # sin permiso, el video no llega al navegador


# ── Cuenta ────────────────────────────────────────────────────────────────────

@router.get("/ingresar")
def ingresar(request: Request, next: str = "", nueva: str = ""):
    destino, p = _siguiente(next), cuentas.persona(request)
    if p:
        if p["registrada"]:
            return RedirectResponse(destino, status_code=303)
        return RedirectResponse(f"{BASE}/completar?next={quote(destino, safe='')}", status_code=303)
    return _pagina(request, "ingresar.html", "cuenta", siguiente=destino, minutos=cuentas.MINUTOS_CODIGO, nueva=bool(nueva))


@router.get("/completar")
def completar(request: Request, next: str = ""):
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    if p["registrada"]:
        return RedirectResponse(_siguiente(next), status_code=303)
    return _pagina(request, "completar.html", "cuenta", siguiente=_siguiente(next), documentos=admision.TIPOS_DOCUMENTO)


def _comprobantes_de(p: dict, mis_ordenes: list[dict], detalle: dict | None = None) -> list[dict]:
    """`detalle`: `detalle_comprobantes_de_pagos` de sus pagos, si la página ya lo leyó."""
    ids = {o["comprobante_id"] for o in mis_ordenes if o.get("comprobante_id")}
    if p.get("member_id"):
        if detalle is None:
            detalle = pdb.detalle_comprobantes_de_pagos(list(pdb.payments_col.find({"member_id": p["member_id"]})))
        for entradas in detalle.values():
            ids |= {str(e["comprobante"]["_id"]) for e in entradas if e.get("comprobante")}
    docs = pdb.comprobantes_col.find(
        {"_id": {"$in": [ObjectId(i) for i in ids if ObjectId.is_valid(i)]},
         "estado": {"$nin": ["anulado", "pre_registrado"]}, "numero": {"$nin": [None, ""]}},
        {"numero": 1, "tipo": 1, "fecha_emision": 1, "monto_total": 1, "socios": 1, "producto_nombre": 1,
         "anulado_por_nc": 1, "items": 1})
    propias = {o["_id"] for o in mis_ordenes}
    filas = []
    for c in docs:
        lineas = c.get("items") or []
        de_orden = bool(lineas) and all(i.get("orden_id") in propias for i in lineas)
        boleta_propia = bool(p.get("member_id")) and c.get("tipo") == "boleta" and c.get("socios") == [p["member_id"]]
        completo = de_orden or boleta_propia
        # Una factura de empresa puede cubrir a varios socios: ni su total ni su PDF son de uno solo.
        mias = [i for i in lineas if i.get("orden_id") in propias
                or (p.get("member_id") and i.get("member_id") == p["member_id"])]
        filas.append({"_id": str(c["_id"]), "numero": c["numero"], "tipo": c.get("tipo", ""),
                      "fecha": c.get("fecha_emision", ""), "descargar": completo,
                      "detalle": c.get("producto_nombre", "") if completo
                      else ", ".join(i.get("producto_nombre", "") for i in mias),
                      "monto": c.get("monto_total") if completo else sum(float(i.get("monto") or 0) for i in mias),
                      "anulado_nc": bool(c.get("anulado_por_nc"))})
    return sorted(filas, key=lambda f: f["fecha"] or "", reverse=True)


def _asistio(ev: dict, p: dict) -> bool:
    """¿Hay asistencia registrada de esta persona? Por su N.º de socio (plataforma o Zoom) o por su correo en Zoom,
    las mismas llaves con las que `eventos.eventos_de` la reconoce como inscrita."""
    mid, email = p.get("member_id"), (p.get("email") or "").lower()
    return (any(i.get("asistio") and mid and i.get("member_id") == mid for i in ev.get("inscritos") or [])
            or any(z.get("asistio") and ((mid and z.get("member_id") == mid)
                                         or (email and (z.get("email") or "").lower() == email))
                   for z in ev.get("zoom_registrants") or []))


def _grupos_eventos(filas: list[dict]) -> dict[str, list[dict]]:
    """Mi cuenta → Mis eventos: lo que viene (primero lo más cercano), a lo que asistió y lo demás."""
    hoy = config.hoy()
    asistidos = [e for e in filas if e["asistio"]]
    proximos = [e for e in filas if not e["asistio"] and e["fecha"] >= hoy]
    return {"asistidos": asistidos, "proximos": proximos[::-1],
            "otros": [e for e in filas if not e["asistio"] and e["fecha"] < hoy]}


def _eventos_cuenta(p: dict, mis_ordenes: list[dict]) -> list[dict]:
    por_evento: dict[str, dict] = {}
    for o in mis_ordenes:
        if o["tipo"] == "evento":
            previo = por_evento.get(o["evento_id"])
            if not previo or (o.get("activa") and not previo.get("activa")):
                por_evento[o["evento_id"]] = o
    inscritos = eventos.eventos_de(p)
    ids = set(por_evento) | inscritos
    filas = []
    for ev in pdb.eventos_col.find({"_id": {"$in": [ObjectId(i) for i in ids if ObjectId.is_valid(i)]}},
                                   {"titulo": 1, "fecha": 1, "hora": 1, "estado": 1,
                                    "link_grabacion": 1, "grabaciones_extra": 1,
                                    "inscritos.member_id": 1, "inscritos.asistio": 1, "zoom_registrants.member_id": 1,
                                    "zoom_registrants.email": 1, "zoom_registrants.asistio": 1}):
        eid = str(ev["_id"])
        o = por_evento.get(eid)
        filas.append({"_id": eid, "titulo": ev.get("titulo", ""), "fecha": ev.get("fecha", ""),
                      "hora": ev.get("hora", ""), "cancelado": ev.get("estado") == "cancelado",
                      "inscrito": eid in inscritos, "orden": o,
                      "asistio": bool(o and o.get("asistio")) or _asistio(ev, p),
                      "grabacion": bool(eventos.grabaciones_de(ev)) and eid in inscritos})
    return sorted(filas, key=lambda f: f["fecha"], reverse=True)


def _ingreso_de(p: dict, mias: list[dict]) -> dict | None:
    """Para el admitido (nunca para un socio): qué paga para ingresar y en qué va su pedido."""
    pos = ordenes.postulacion_aprobada(p)
    if not pos:
        return None
    d = ordenes.detalle_ingreso(pos)
    pedido = next((o for o in mias if o.get("tipo") == "ingreso" and o.get("estado") in ("en_revision", "observada", "confirmando")), None)
    return {**d, "pagado": d["completo"], "pedido": pedido}


def _cuotas_y_comprobantes(p: dict) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """(sus solicitudes, sus comprobantes, sus períodos, lo que debe). Lo usan Mi cuenta y la página de su asistente."""
    # Los pagos del socio, sus comprobantes y lo que debe se leen una vez y se usan en toda la página
    periodos, por_pagar, pagos_socio, detalle = [], [], [], {}
    if p.get("member_id"):
        pagos_socio = list(pdb.payments_col.find({"member_id": p["member_id"]}).sort("periodo", -1))
        detalle = pdb.detalle_comprobantes_de_pagos(pagos_socio)
        por_pagar = ordenes.cuotas_por_pagar(p["member_id"])
        ordenes.cerrar_cuotas_ya_pagadas(p["member_id"], por_pagar)
    mias = ordenes.de_persona(p)
    comprobantes = _comprobantes_de(p, mias, detalle)
    if p.get("member_id"):
        descargables = {c["_id"] for c in comprobantes if c["descargar"]}
        for x in pagos_socio:
            comps = []
            for e in detalle.get(str(x["_id"]), []):
                c = e.get("comprobante")
                if c and c.get("estado") not in ("anulado", "pre_registrado") and c.get("numero"):
                    comps.append({"tipo": c.get("tipo", ""), "numero": c["numero"], "fecha": c.get("fecha_emision", ""),
                                  "parte": e.get("parte", ""), "descargar": c["_id"] in descargables, "_id": c["_id"],
                                  "empresa": c.get("empresa", "")})
                elif not c and e.get("num_texto"):   # pagos antiguos: solo el número escrito
                    comps.append({"tipo": x.get("tipo_comprobante") or "", "numero": e["num_texto"],
                                  "fecha": x.get("fecha_emision_comprobante") or "", "parte": e.get("parte", ""),
                                  "descargar": False, "_id": "", "empresa": ""})
            periodos.append({"periodo": x.get("periodo", ""), "estado": x.get("estado", ""),
                             "etiqueta": catalogos.ESTADOS_PAGO.get(x.get("estado"), (x.get("estado", ""),))[0],
                             # Su plan de cuotas completo, pagadas y por pagar (fraccionamiento o acuerdo)
                             "plan": [{"numero": c.get("numero"), "monto": c.get("monto") or 0, "pagada": c.get("estado") == "pagado",
                                       "vence": c.get("fecha_venc") or "", "pago": c.get("fecha_pago") or ""}
                                      for c in sorted(x.get("cuotas") or [], key=lambda c: c.get("numero") or 0)],
                             "fecha_pago": x.get("fecha_pago") or "", "empresa": x.get("empresa_pagadora") or "",
                             "comprobantes": comps})
        pago_por_id = {str(x["_id"]): x for x in pagos_socio}
        from datetime import date as _date
        from webapp import fraccionamiento
        for f in por_pagar:
            clave = f"cuota:{f['payment_id']}:{f['cuota_numero'] or 0}"
            f["orden"] = next((o for o in mias if o.get("activa") and o.get("clave") == clave), None)
            # ¿Puede pagarla en cuotas? Solo la cuota anual de Lima del período actual, sin un pago en curso
            if not f["orden"] and not f["cuota_numero"] and f["monto"]:
                pago = pago_por_id.get(f["payment_id"])
                if not fraccionamiento.motivo_no_fraccionable(pago, desde_web=True):
                    r = fraccionamiento.reglas()
                    f["fraccionar"] = [{"n": n, "monto": fraccionamiento.calendario(f["monto"], n, _date.today())[0]["monto"]}
                                       for n in range(r["min_cuotas"], r["max_cuotas"] + 1)]
    return mias, comprobantes, periodos, por_pagar


@router.get("/cuenta")
def cuenta(request: Request):
    from webapp import convocatorias as convocatorias_mod
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    if not p["registrada"]:
        return RedirectResponse(f"{BASE}/completar", status_code=303)
    mias, comprobantes, periodos, por_pagar = _cuotas_y_comprobantes(p)
    from webapp.sitio import perfil_socio
    mis_eventos = _eventos_cuenta(p, mias)
    ficha = pdb.members_col.find_one({"member_id": p["member_id"]}, {"dni": 1, "sexo": 1, "fecha_nacimiento": 1, "celular": 1,
                                                                     "linkedin": 1, "centro_trabajo": 1, "emails": 1,
                                                                     "nombres": 1, "apellidos": 1, "directorio": 1, "asistente": 1, "celular_malo": 1,
                                                                     "fecha_ingreso": 1, "titulo": 1, "ubicacion": 1}) if p.get("member_id") else None
    return _pagina(request, "cuenta.html", "cuenta", documentos=admision.TIPOS_DOCUMENTO, periodos=periodos, por_pagar=por_pagar,
                   faltan_datos=_datos_por_completar(p, ficha), ficha=ficha or {}, sexos=perfil_socio.SEXOS,
                   alterno=perfil_socio.correo_alternativo(ficha or {}), tratamiento=perfil_socio.tratamiento_de(ficha),
                   empresa=empresas.acceso(p["email"]), asistidos=asistente.asistidos(p),
                   tramites=[o for o in mias if o.get("activa") and o.get("estado") != "confirmada"],
                   mis_eventos=mis_eventos, grupos_eventos=_grupos_eventos(mis_eventos), comprobantes=comprobantes, para_ti=_para_ti(p, mis_eventos),
                   postulacion=None if p.get("socio") else convocatorias_mod.de_la_persona(p["email"]),
                   ingreso=_ingreso_de(p, mias),
                   estados=ordenes.ESTADOS,
                   cv=admision.cv_de(admision.titular_de(p)), cv_secciones=admision.CV_SECCIONES, grados=admision.GRADOS,
                   firmas=admision.de_socio(p["member_id"]) if p.get("member_id") else None,
                   dir_pref=_directorio_mod().preferencias(ficha), campos_directorio=_directorio_mod().CAMPOS,
                   mi_pos=None if p.get("socio") else _avance_postulacion(p))


def _datos_por_completar(p: dict, ficha: dict | None) -> list[str]:
    """Lo que falta para «Actualiza tus datos» en Mi cuenta. Vacío = no se muestra."""
    if not p.get("socio"):
        return [] if p.get("documento") else ["tu documento de identidad"]
    return [texto for campo, texto in (("dni", "tu DNI"), ("celular", "tu celular")) if not str((ficha or {}).get(campo) or "").strip()
            or (campo == "celular" and (ficha or {}).get("celular_malo"))]


def _para_ti(p: dict, mis_eventos: list[dict]) -> dict:
    """Lo nuevo para la persona: próximo evento, grabaciones que ya puede ver, la revista y su año en IPIDET."""
    ag = copy.deepcopy(_guardado("agenda", eventos.agenda))
    anio = config.hoy()[:4]
    return {"proximo": ag["proximos"][0] if ag["proximos"] else None,
            "grabaciones": [g for g in eventos.biblioteca(p) if g["acceso"]["puede"]][:3],
            "revista": biblioteca.ultima_revista(p), "anio": anio,
            "asistidos": sum(1 for e in mis_eventos if e.get("asistio") and (e.get("fecha") or "")[:4] == anio),
            "inscritos": sum(1 for e in mis_eventos if (e.get("fecha") or "")[:4] == anio and not e.get("cancelado"))}


def _directorio_mod():
    from webapp.sitio import directorio
    return directorio


def _avance_postulacion(p: dict) -> dict | None:
    """Para el resumen de Mi cuenta: cuánto le falta a su postulación en línea."""
    pos = admision.postulacion_de(p)
    if not pos:
        return None
    web, necesarias = pos.get("web") or {}, admision.reglas()["firmas_necesarias"]
    pasos = [("Solicitud y CV", bool(web.get("solicitud")) and admision.cv_completo(admision.cv_de(admision.titular_de(p)))),
             ("Envío", admision.enviada(pos)), (f"{necesarias} firmas", len(admision.firmas_validas(pos)) >= necesarias)]
    return {"pasos": pasos, "hechos": sum(1 for _, h in pasos if h), "total": len(pasos)}


@router.get("/cuenta/foto")
def mi_foto(request: Request):
    p = cuentas.persona(request)
    if not p or not p.get("member_id"):
        raise HTTPException(404)
    return fotos.respuesta(p["member_id"], "private, max-age=600")


@router.post("/api/foto")
def api_foto(request: Request, archivo: UploadFile | None = File(None)):
    """El socio sube su foto de perfil. Se vuelve a dibujar como JPEG: no queda nada más que la imagen."""
    p = _con_cuenta(request)
    if not p.get("member_id"):
        raise HTTPException(403, "La foto de perfil es para asociados.")
    _limite(f"foto:{p['id']}", 10)
    crudo = archivo.file.read(fotos.MAX_ARCHIVO + 1) if archivo and archivo.filename else b""
    try:
        fotos.guardar(p["member_id"], fotos.procesar(crudo), "web", p["email"])
    except ValueError as e:
        return _error(str(e))
    return _bien(mensaje="Tu foto quedó guardada.")


@router.post("/api/foto/quitar")
def api_foto_quitar(request: Request):
    p = _con_cuenta(request)
    if not p.get("member_id"):
        raise HTTPException(403, "La foto de perfil es para asociados.")
    fotos.quitar(p["member_id"])
    return _bien(ir=f"{BASE}/cuenta")


@router.get("/pagar/{orden_id}")
def pagar(request: Request, orden_id: str):
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    o = ordenes.por_id(orden_id)
    p = _de_la_solicitud(p, o)
    f = o.get("facturacion") or {}
    if not f and o["tipo"] != "empresa":   # lo que guardó en «Datos para tus comprobantes»
        f = dict(p.get("facturacion") or {})
    if o["tipo"] == "empresa" and not f:   # la factura va a la sociedad que eligieron
        emp = o.get("empresa") or {}
        f = {"tipo": "factura", "ruc": emp.get("ruc", ""), "razon_social": emp.get("razon_social", "")}
    igv = float(tributos.desglosar(o["monto"], o.get("tipo_afectacion") or "", o.get("tasa_igv") or 0)[1])
    from webapp import fraccionamiento
    con_tarjeta = (niubiz.configurado() and o.get("monto", 0) > 0 and o.get("estado") in ordenes.SIN_COBRAR
                   and fraccionamiento.medio_permitido_web(o, tarjeta=True))
    resp = _pagina(request, "pagar.html", "cuenta", orden=o, por_socio=p if p.get("gestor") else None, igv=igv, estados=ordenes.ESTADOS, con_tarjeta=con_tarjeta,
                   aviso_ok=request.query_params.get("ok", "")[:200], aviso_error=request.query_params.get("error", "")[:300],
                   fiscal=catalogos.get_datos_fiscales(),
                   metodos=[m for m in pagos.disponibles("eventos" if o["tipo"] == "evento" else "cuotas")
                            if fraccionamiento.medio_permitido_web(o, m)],
                   boleta_fija=(p.get("documento") or {}).get("tipo") == "dni",
                   fact={**f, "dni": f.get("dni") or ((p.get("socio") or {}).get("dni") or ""),
                         "nombre": f.get("nombre") or p["nombre_completo"],
                         **({"dni": p["documento"]["numero"], "nombre": p["nombre_completo"]}
                            if (p.get("documento") or {}).get("tipo") == "dni" else {})})
    if con_tarjeta:
        resp.headers["x-csp-niubiz"] = "1"
    return resp


@router.post("/api/ordenes/{orden_id}/niubiz")
def api_niubiz_iniciar(request: Request, orden_id: str, datos: dict = Body(...)):
    """Paso 1 del pago con tarjeta: guarda los datos del comprobante y abre la sesión de Niubiz."""
    p = _con_cuenta(request)
    o = ordenes.por_id(orden_id)
    p = _de_la_solicitud(p, o)
    _limite(f"niubiz:{p['id']}", 15)
    if not niubiz.configurado():
        return _error("El pago con tarjeta no está disponible.", 502)
    from webapp import fraccionamiento
    if not fraccionamiento.medio_permitido_web(o, tarjeta=True):
        return _error("Esta solicitud no se puede pagar con tarjeta.", 422)
    if o.get("estado") not in ordenes.SIN_COBRAR:
        raise ordenes.Invalido("Esta solicitud ya no admite pagos.")
    fact = ordenes._facturacion(identidad.para_boleta(p, {k: str(datos.get(k) or "") for k in (
                                    "comp_tipo", "comp_nombre", "dni", "ruc", "razon_social")}),
                                o["monto"])
    ordenes.ordenes_col.update_one({"_id": ObjectId(orden_id), "estado": {"$in": list(ordenes.SIN_COBRAR)}},
                                   {"$set": {"facturacion": fact, "metodo": {"id": "niubiz", "tipo": "tarjeta", "nombre": niubiz.medio_de_pago()}}})
    _recordar_facturacion(p, fact, datos.get("guardar_datos"))
    try:
        sesion = niubiz.iniciar(o, p["email"], seguridad.ip_cliente(request))
    except niubiz.ErrorNiubiz as e:
        return _error(str(e), 502)
    raiz = str(request.base_url).rstrip("/")
    return _bien(**sesion, autorizar=f"{BASE}/api/ordenes/{orden_id}/niubiz/autorizar",
                 accion=f"{raiz}{BASE}/pagos/niubiz/{orden_id}/{sesion['purchasenumber']}",
                 timeouturl=f"{raiz}{BASE}/pagar/{orden_id}", logo=f"{raiz}{BASE}/estatico/img/logo.png")


def _tras_niubiz(tareas: BackgroundTasks, orden_id: str) -> None:
    o = ordenes.por_id(orden_id)
    if o and o.get("estado") == "confirmada":
        tareas.add_task(avisos.de_orden, o)
        tareas.add_task(avisos.equipo, f"💳 Pago con tarjeta (Niubiz) · {o['descripcion']}" + chr(10)
                        + f"{o['nombre']} <{o['email']}> · {config.soles(o['monto'])}")


@router.post("/api/ordenes/{orden_id}/niubiz/autorizar")
def api_niubiz_autorizar(request: Request, orden_id: str, tareas: BackgroundTasks, datos: dict = Body(...)):
    """Paso 2: la ventana de Niubiz entregó el transactionToken; nuestro servidor pide la autorización."""
    p = _con_cuenta(request)
    p = _de_la_solicitud(p, ordenes.por_id(orden_id))
    _limite(f"niubiz-aut:{p['id']}", 15)
    aprobado, mensaje = niubiz.autorizar(orden_id, str(datos.get("purchasenumber") or ""),
                                          str(datos.get("transactionToken") or datos.get("token") or ""))
    _tras_niubiz(tareas, orden_id)
    if not aprobado:
        return JSONResponse({"ok": False, "error": mensaje}, status_code=400, background=tareas)
    return JSONResponse({"ok": True, "mensaje": mensaje, "ir": f"{BASE}/pagar/{orden_id}"}, background=tareas)


@router.post("/pagos/niubiz/{orden_id}/{compra}")
async def niubiz_aviso(request: Request, orden_id: str, compra: str, tareas: BackgroundTasks):
    """El mismo paso 2 cuando Niubiz envía el formulario a nuestra dirección (campo «action»)."""
    if not config.id_valido(orden_id):
        raise HTTPException(404)
    form = await request.form()
    aprobado, mensaje = await run_in_threadpool(niubiz.autorizar, orden_id, compra, str(form.get("transactionToken") or ""))
    _tras_niubiz(tareas, orden_id)
    return RedirectResponse(f"{BASE}/pagar/{orden_id}?{'ok' if aprobado else 'error'}={quote(mensaje)}", status_code=303,
                            background=tareas)


@router.get("/comprobante/{comp_id}")
def descargar_comprobante(request: Request, comp_id: str):
    p = cuentas.persona(request)
    if not p or not p["registrada"]:
        return _a_ingresar(request)
    fila = next((c for c in _comprobantes_de(p, ordenes.de_persona(p))
                 if c["_id"] == comp_id and c["descargar"]), None)
    if not fila and ObjectId.is_valid(comp_id):      # de un socio al que asiste (por el N.º que lleva el comprobante)
        suyos = set((pdb.comprobantes_col.find_one({"_id": ObjectId(comp_id)}, {"socios": 1}) or {}).get("socios") or [])
        for m in asistente.asistidos(p):
            q = asistente.en_nombre_de(p, m["member_id"]) if m["member_id"] in suyos else None
            fila = fila or (next((c for c in _comprobantes_de(q, ordenes.de_persona(q)) if c["_id"] == comp_id and c["descargar"]), None) if q else None)
    if not fila:
        raise HTTPException(404)
    from webapp.pdf_builder import build_comprobante_pdf
    info = pdb.get_comprobante_email_info(comp_id) or {}
    pdf = build_comprobante_pdf(pdb.get_comprobante_by_id(comp_id), info.get("socios_info") or [])
    nombre = re.sub(r"[^A-Za-z0-9-]", "-", fila["numero"])
    return Response(bytes(pdf), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{nombre}.pdf"'})


# ── Registro sencillo (webapp/sitio/registro.py) ──────────────────────────────

def _registro(slug: str) -> dict:
    doc = registro.pagina(slug)
    if not doc:
        raise HTTPException(404)
    return doc


def _pagina_registro(request: Request, slug: str, listo: bool = False, de: str = "") -> HTMLResponse:
    doc = _registro(slug)
    if not listo:
        registro.contar_visita(doc, request)
    ev = registro.evento_de(doc)
    antes, _, despues = registro.CONSENTIMIENTO.partition("Política de privacidad")
    og = {**(_og_evento(ev) if ev else {}), "tipo": "website", "texto": doc.get("texto") or doc["titulo"]}
    return _pagina(request, "registro.html", "registro", og=og, pg=doc, listo=listo, de=registro.origen_valido(de),
                   ev={"_id": ev["_id"], "fecha": ev.get("fecha", ""), "hora": ev.get("hora", ""), "tipo_texto": eventos.tipo(ev)[1]} if ev else None,
                   proximo=bool(ev) and (ev.get("fecha") or "") >= config.hoy(), consentimiento=(antes, despues))


@router.get("/registro")
def registro_general(request: Request, de: str = ""):
    return _pagina_registro(request, "", de=de)


@router.get("/registro/{slug}")
def registro_de(request: Request, slug: str, de: str = ""):
    if slug == registro.GENERAL:
        return RedirectResponse(f"{BASE}/registro", status_code=303)
    return _pagina_registro(request, slug, de=de)


@router.get("/registro/{slug}/listo")
def registro_listo(request: Request, slug: str):
    return _pagina_registro(request, slug, listo=True)


@router.post("/api/registro/{slug}")
def api_registro(request: Request, slug: str, datos: dict = Body(...)):
    doc = _registro(slug)
    r = registro.registrar(doc, datos, request)
    if r.get("errores"):
        return JSONResponse({"ok": False, "error": "Revisa los campos marcados.", "campos": r["errores"]}, status_code=400)
    return _bien(ir=f"{BASE}/registro/{doc['slug']}/listo")


# ── API: ingreso ──────────────────────────────────────────────────────────────

@router.post("/api/codigo")
def api_codigo(request: Request, tareas: BackgroundTasks, datos: dict = Body(...)):
    email = str(datos.get("email") or "").strip().lower()[:120]
    if not email_valido(email):
        return _error("Revisa tu correo electrónico.")
    _limite(f"codigo-ip:{_ip(request)}", 20)
    _limite(f"codigo-correo:{email}", 3, 900)
    _limite(f"codigo-correo-dia:{email}", 10, 86400)
    # Tope diario: los códigos salen de la misma cuota de Brevo que las comunicaciones.
    tope = int(config.cargar().get("max_codigos_dia") or 150)
    # Dos cupos separados: quien inunde con correos inventados no deja fuera a socios ni a cuentas existentes.
    conocido = cuentas.cuentas_col.count_documents({"email": email}, limit=1) or cuentas.socio_de(email)
    grupo = "conocidos" if conocido else "nuevos"
    reto, numero = cuentas.crear_codigo(email)
    if cuentas.permitido(f"codigos-dia:{grupo}", tope if conocido else max(1, tope // 2), 86400):
        tareas.add_task(avisos.codigo, email, numero, cuentas.MINUTOS_CODIGO)
    elif cuentas.permitido(f"aviso-tope:{grupo}", 1, 86400):
        tareas.add_task(avisos.equipo, f"⚠️ La web llegó al tope diario de códigos de ingreso ({grupo}). "
                                       "Puede ser un ataque: revisa Sitio web → Cuentas.")
    # Misma respuesta y mismo tiempo exista o no la cuenta: no revela quién es socio.
    return JSONResponse({"ok": True, "reto": reto}, background=tareas)


@router.post("/api/entrar")
def api_entrar(request: Request, datos: dict = Body(...)):
    _limite(f"entrar-ip:{_ip(request)}", 80)
    email = cuentas.verificar_codigo(str(datos.get("reto") or "")[:80], re.sub(r"\D", "", str(datos.get("codigo") or "")))
    if not email:
        return _error("El código no es correcto o ya venció. Puedes pedir otro.")
    c = cuentas.cuenta_de_email(email)
    if c.get("bloqueada"):
        return _error("Esta cuenta está suspendida. Escríbenos para revisarla.", 403)
    destino = _siguiente(datos.get("next"))
    if not c.get("perfil_completo"):
        destino = f"{BASE}/completar?next={quote(destino, safe='')}"
    resp = _bien(ir=destino)
    resp.set_cookie(cuentas.COOKIE, cuentas.abrir_sesion(c["_id"]), max_age=cuentas.DIAS_SESION * 86400,
                    path=BASE, secure=True, httponly=True, samesite="lax")
    return resp


@router.post("/api/salir")
def api_salir(request: Request):
    cuentas.cerrar_sesion(request.cookies.get(cuentas.COOKIE, ""))
    resp = _bien(ir=BASE)
    resp.delete_cookie(cuentas.COOKIE, path=BASE)
    return resp


@router.post("/api/perfil")
def api_perfil(request: Request, tareas: BackgroundTasks, datos: dict = Body(...)):
    p = cuentas.persona(request)
    if not p:
        raise HTTPException(401, "Ingresa a tu cuenta para continuar.")
    nueva, ident = not p["registrada"], None
    if nueva and not datos.get("acepta"):
        return _error("Para crear tu cuenta necesitas aceptar los términos y la política de privacidad.")
    cambiados: list[str] = []
    try:
        # Cuenta nueva: el documento es obligatorio. Una anterior sin documento lo agrega cuando quiera en Mis datos.
        if nueva:
            _limite(f"registro:{p['id']}", 20)
        if nueva or (not p.get("documento") and datos.get("numero_documento")):
            ident = identidad.resolver(p, datos, _ip(request))
            if not p.get("socio"):
                identidad.guardar(p, ident)
                datos = {**datos, "nombre": ident["nombre"], "apellido": ident["apellido"]}
        elif (p.get("documento") or {}).get("verificado"):      # el nombre de su DNI no se reescribe
            datos = {**datos, "nombre": p["nombre"], "apellido": p["apellido"]}
        if p.get("socio") and (p["socio"].get("dni") or "") != str(datos.get("dni") or "") \
                and re.fullmatch(r"[0-9]{8}", str(datos.get("dni") or "").strip()):
            ident = identidad.resolver(p, {**datos, "tipo_documento": "dni", "numero_documento": datos["dni"],
                                           "nombre": p["nombre"], "apellido": p["apellido"]}, _ip(request))
    except identidad.Invalido as e:
        campos_mal = {("dni" if p.get("socio") and k == "numero_documento" else k): v for k, v in e.campos.items()}
        return JSONResponse({"ok": False, "error": str(e), "campos": campos_mal}, status_code=400)
    if p.get("socio") and p.get("member_id"):
        # Socio: se guarda en su ficha del padrón (la misma que ve el equipo). El nombre lo cambia el equipo.
        from webapp.sitio import perfil_socio
        try:
            cambiados = perfil_socio.actualizar(p["member_id"], datos, p["email"])
        except ValueError as e:
            return _error(str(e))
        socio = pdb.members_col.find_one({"member_id": p["member_id"]}, {"nombres": 1, "apellidos": 1, "centro_trabajo": 1,
                                                                         "ubicacion": 1, "celular": 1}) or {}
        campos = {"nombre": (socio.get("nombres") or p["nombre"]).strip(), "apellido": (socio.get("apellidos") or p["apellido"]).title(),
                  "empresa": socio.get("centro_trabajo") or "", "ciudad": socio.get("ubicacion") or "", "celular": socio.get("celular") or ""}
    else:
        campos = {k: dato_persona(datos.get(k), n) for k, n in (("nombre", 80), ("apellido", 80),
                                                              ("empresa", 120), ("ciudad", 80))}
        campos["celular"] = re.sub(r"[^0-9+() -]", "", str(datos.get("celular") or ""))[:30].strip()
        if not campos["nombre"] or not campos["apellido"]:
            return _error("Escribe tu nombre y tus apellidos.")
    if p.get("socio") and ident:       # su DNI ya quedó en la ficha; la cuenta recuerda que se comprobó
        pdb_doc = {k: ident[k] for k in ("tipo", "numero", "verificado")}
        cuentas.cuentas_col.update_one({"_id": ObjectId(p["id"])}, {"$set": {"documento": pdb_doc}})
    avisar = bool(datos.get("acepta_avisos"))
    cambios = {**campos, "acepta_avisos": avisar, "updated_at": config.ahora()}
    if not p["registrada"]:
        cambios.update(perfil_completo=True, acepto_at=config.ahora())
    tenia_ficha = bool(pdb.publico_col.find_one({"email": p["email"]}, {"_id": 1}))
    pid = _ficha_publico(p["email"], campos, "web-cuenta", "Cuenta de la web")
    cambios["prospecto_id"] = pid
    if ident and not p.get("socio_detectado"):
        identidad.a_publico(pid, ident)
        otro = identidad.otro_socio(ident["numero"], None)
        if otro:      # nunca le da acceso: solo avisa, para que el equipo agregue el correo si corresponde
            tareas.add_task(avisos.equipo, f"🪪 {p['email']} creó su cuenta con el documento del asociado {otro}, pero ese correo no "
                                           "está en su ficha. Si es la misma persona, agrega el correo en su ficha.")
    cuentas.cuentas_col.update_one({"_id": ObjectId(p["id"])}, {"$set": cambios})
    if avisar:
        pdb.publico_col.update_one({"_id": ObjectId(pid)},
                                   {"$set": {"sin_avisos": False}, "$addToSet": {"tags": "boletin"}})
    elif not tenia_ficha or p["acepta_avisos"]:
        # No autorizó o retiró su autorización: sale de los envíos masivos a Público.
        pdb.publico_col.update_one({"_id": ObjectId(pid)},
                                   {"$set": {"sin_avisos": True}, "$pull": {"tags": "boletin"}})
    return JSONResponse({"ok": True, "ir": _siguiente(datos.get("next")), "mensaje": "Tus datos quedaron guardados." + (
        " Ya están en tu ficha de asociado." if cambiados else "")}, background=tareas)


@router.post("/api/dni")
def api_dni(request: Request, datos: dict = Body(...)):
    """Nombres y apellidos de un DNI, para llenar el registro. Muestra el nombre de una persona: solo con el correo ya
    verificado, mientras la cuenta no tenga documento y con topes por cuenta, por conexión y en total."""
    p = cuentas.persona(request)
    if not p:
        raise HTTPException(401, "Ingresa a tu cuenta para continuar.")
    dni = str(datos.get("dni") or "")
    if p.get("documento") or p.get("socio") or not re.fullmatch(r"[0-9]{8}", dni):
        return _bien(encontrado=False)
    of = identidad.oficial(p, dni, _ip(request))
    if of.get("error"):
        return _bien(encontrado=False)
    return _bien(encontrado=True, nombre=of["nombres"].title(), apellido=of["apellidos"].title())


# ── API: inscripciones y pagos ────────────────────────────────────────────────

@router.post("/api/eventos/{evento_id}/inscribir")
def api_inscribir(request: Request, evento_id: str, tareas: BackgroundTasks):
    return _inscribir(_con_cuenta(request), evento_id, tareas)


def _inscribir(p: dict, evento_id: str, tareas: BackgroundTasks) -> JSONResponse:
    _limite(f"inscribir:{p['id']}", 20)
    o, creada = ordenes.inscribir(evento_id, p, asistente.quien(p))
    if creada:
        tareas.add_task(avisos.de_orden, o)
        tareas.add_task(avisos.equipo, f"🎟️ Inscripción web · {o['descripcion']}\n{o['nombre']} <{o['email']}>"
                                       f"{' · socio ' + o['member_id'] if o.get('member_id') else ' · no socio'}\n"
                                       + (f"Por pagar {config.soles(o['monto'])}" if o["monto"] else "Confirmada (sin costo)"))
    listo = f"{BASE}/asistente/{p['member_id']}" if p.get("gestor") else f"{BASE}/eventos/{evento_id}"
    ir = listo if o["estado"] == "confirmada" else f"{BASE}/pagar/{o['_id']}"
    return JSONResponse({"ok": True, "ir": ir}, background=tareas)


# ── Asistente de un socio (sitio/asistente.py) ─────────────────────────────────

def _por_socio(request: Request, member_id: str) -> dict:
    p = asistente.en_nombre_de(_con_cuenta(request), member_id)
    if not p:
        raise HTTPException(404)
    return p


@router.get("/asistente")
def asistente_inicio(request: Request):
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    if not p["registrada"]:
        return RedirectResponse(f"{BASE}/completar?next={quote(BASE + '/asistente', safe='')}", status_code=303)
    suyos = asistente.asistidos(p)
    return RedirectResponse(f"{BASE}/asistente/{suyos[0]['member_id']}" if len(suyos) == 1 else f"{BASE}/cuenta", status_code=303)


@router.get("/asistente/{member_id}")
def asistente_socio(request: Request, member_id: str):
    yo = cuentas.persona(request)
    if not yo:
        return _a_ingresar(request)
    if not yo["registrada"]:
        return RedirectResponse(f"{BASE}/completar?next={quote(request.scope['path'], safe='')}", status_code=303)
    p = _por_socio(request, member_id)
    from webapp.sitio import perfil_socio
    mias, comprobantes, periodos, por_pagar = _cuotas_y_comprobantes(p)
    suyos = _eventos_cuenta(p, mias)
    ya = {e["_id"] for e in suyos if e["inscrito"] or (e["orden"] and e["orden"].get("activa"))}
    abiertos, sesiones = [], {}
    for ev in pdb.eventos_col.find({"fecha": {"$gte": config.hoy()}, "estado": {"$ne": "cancelado"}}).sort("fecha", 1).limit(40):
        eid = str(ev["_id"])
        if eid in ya:
            sesiones[eid] = config.url_segura(ev.get("link_zoom", ""))
        elif eventos.publicable(ev) and eventos.estado_inscripcion({**ev, "_id": eid}) == "abierta" and ev.get("cobro") in eventos.COBROS:
            abiertos.append({"_id": eid, "titulo": ev.get("titulo", ""), "fecha": ev.get("fecha", ""), "hora": ev.get("hora", ""),
                             "precio": eventos.precio(ev, True)})
    return _pagina(request, "asistente.html", "cuenta", socio=p, asistidos=asistente.asistidos(yo), periodos=periodos,
                   por_pagar=por_pagar, comprobantes=comprobantes, estados=ordenes.ESTADOS, abiertos=abiertos, sesiones=sesiones,
                   grupos_eventos=_grupos_eventos(suyos),
                   tramites=[o for o in mias if o.get("activa") and o["tipo"] == "evento" and o.get("estado") != "confirmada"],
                   tratamiento=perfil_socio.tratamiento_de(pdb.members_col.find_one({"member_id": member_id}, {"sexo": 1})))


@router.post("/api/asistente/{member_id}/cuotas")
def api_asistente_cuota(request: Request, member_id: str, datos: dict = Body(...)):
    p = _por_socio(request, member_id)
    _limite(f"cuota:{p['id']}", 20)
    o, _ = ordenes.pagar_cuota(str(datos.get("payment_id") or ""), datos.get("cuota_numero"), p)
    return _bien(ir=f"{BASE}/pagar/{o['_id']}")


@router.post("/api/asistente/{member_id}/eventos/{evento_id}")
def api_asistente_evento(request: Request, member_id: str, evento_id: str, tareas: BackgroundTasks):
    return _inscribir(_por_socio(request, member_id), evento_id, tareas)


@router.get("/asistente/{member_id}/constancia/{clave}.pdf")
def asistente_constancia(request: Request, member_id: str, clave: str):
    return _constancia(_por_socio(request, member_id), clave)


@router.get("/empresa")
def mi_empresa(request: Request):
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    if not p["registrada"]:
        return RedirectResponse(f"{BASE}/completar", status_code=303)
    acc = empresas.acceso(p["email"])
    if not acc:
        raise HTTPException(404)
    filas = empresas.socios(acc)
    mias = [o for o in ordenes.ordenes_col.find({"tipo": "empresa", "empresa.id": {"$in": [s["id"] for s in acc["sociedades"]]}},
                                                {"historial": 0}).sort("created_at", -1).limit(30)]
    for o in mias:
        o["_id"] = str(o["_id"])
    return _pagina(request, "empresa.html", "cuenta", acc=acc, filas=filas, ordenes_empresa=mias,
                   estados=ordenes.ESTADOS, periodo=catalogos.get_periodo_actual(),
                   al_dia=sum(1 for f in filas if f["al_dia"]), total_deuda=round(sum(f["debe"] for f in filas), 2))


@router.post("/api/empresa/pagar")
def api_pagar_empresa(request: Request, tareas: BackgroundTasks, datos: dict = Body(...)):
    p = _con_cuenta(request)
    _limite(f"empresa:{p['id']}", 20)
    claves = datos.get("claves") if isinstance(datos.get("claves"), list) else []
    o, creada = ordenes.pagar_empresa(p, claves, str(datos.get("sociedad_id") or ""))
    if creada:
        tareas.add_task(avisos.equipo, f"🏢 Pago de empresa · {o['descripcion']}" + chr(10) + f"{o['nombre']} <{o['email']}>"
                        + chr(10) + f"{len(o['items'])} cuota(s) · por pagar {config.soles(o['monto'])}")
    return JSONResponse({"ok": True, "ir": f"{BASE}/pagar/{o['_id']}"}, background=tareas)


@router.post("/api/ingreso/pagar")
def api_pagar_ingreso(request: Request, datos: dict = Body(default={})):
    """Solo un postulante admitido: crea (o retoma) su pedido de ingreso. Un socio nunca llega aquí."""
    p = _con_cuenta(request)
    _limite(f"ingreso:{p['id']}", 10)
    o, _ = ordenes.pagar_ingreso(p, "ingreso" if datos.get("solo") == "ingreso" else "")
    return _bien(ir=f"{BASE}/pagar/{o['_id']}")


@router.post("/api/cuotas/fraccionar")
def api_fraccionar(request: Request, datos: dict = Body(...)):
    """El socio paga su cuota del período actual en 2 o 3 cuotas (solo Lima). Se paga cada una por depósito."""
    from webapp import fraccionamiento
    p = _con_cuenta(request)
    _limite(f"fraccionar:{p['id']}", 5)
    pid = str(datos.get("payment_id") or "")
    if not p.get("member_id") or not ObjectId.is_valid(pid) or not pdb.payments_col.find_one(
            {"_id": ObjectId(pid), "member_id": p["member_id"]}, {"_id": 1}):
        raise HTTPException(404)
    try:
        fraccionamiento.crear_plan(pid, datos.get("cuotas"), usuario=f"web:{p['email']}", desde_web=True)
    except fraccionamiento.Invalido as e:
        return _error(str(e), 422)
    return _bien(ir=f"{BASE}/cuenta#cuotas")


@router.post("/api/cuotas/pagar")
def api_pagar_cuota(request: Request, datos: dict = Body(...)):
    p = _con_cuenta(request)
    _limite(f"cuota:{p['id']}", 20)
    o, _ = ordenes.pagar_cuota(str(datos.get("payment_id") or ""), datos.get("cuota_numero"), p)
    return _bien(ir=f"{BASE}/pagar/{o['_id']}")


@router.post("/api/ordenes/{orden_id}/informar")
def api_informar(request: Request, orden_id: str, tareas: BackgroundTasks,
                 metodo_id: str = Form(""), fecha_pago: str = Form(""), operacion: str = Form(""),
                 comp_tipo: str = Form("boleta"), comp_nombre: str = Form(""), dni: str = Form(""),
                 ruc: str = Form(""), razon_social: str = Form(""),
                 guardar_datos: str = Form(""), archivo: UploadFile | None = File(None)):
    p = _con_cuenta(request)
    o = ordenes.por_id(orden_id)
    p = _de_la_solicitud(p, o)
    _limite(f"informar:{p['id']}", 12)
    _limite("informar:todos", 300, 86400)
    datos = {"metodo_id": metodo_id, "fecha_pago": fecha_pago, "operacion": operacion, "comp_tipo": comp_tipo,
             "comp_nombre": comp_nombre, "dni": dni, "ruc": ruc, "razon_social": razon_social}
    datos = identidad.para_boleta(p, datos)
    crudo = archivo.file.read(ordenes.MAX_ARCHIVO + 1) if archivo and archivo.filename else b""
    o = ordenes.informar_pago(o, datos, crudo, asistente.quien(p))
    _recordar_facturacion(p, o.get("facturacion"), guardar_datos)
    tareas.add_task(avisos.de_orden, o)
    tareas.add_task(avisos.equipo, f"💰 Pago por verificar · {o['descripcion']}\n{o['nombre']} <{o['email']}>\n"
                                   f"{config.soles(o['monto'])} · {o['metodo']['nombre']} · op. {o.get('operacion') or 's/n'}\n"
                                   "Revísalo en Sitio web → Pagos. No lo des por pagado sin ver el abono en el banco.")
    return JSONResponse({"ok": True, "ir": f"{BASE}/pagar/{orden_id}"}, background=tareas)


def _recordar_facturacion(p: dict, fact: dict | None, marcado) -> None:
    """«Guardar estos datos para mis próximos pagos»: lo que usó en este pago queda en su cuenta."""
    if p.get("gestor") or not fact or str(marcado or "") not in ("1", "on", "true", "True"):
        return
    datos = {"tipo": fact.get("tipo"), "ruc": fact.get("ruc", ""), "razon_social": fact.get("razon_social", ""),
             "dni": fact.get("dni", "")}
    if fact.get("tipo") == "boleta":   # una boleta no borra la factura que ya tenía guardada
        previo = p.get("facturacion") or {}
        datos.update(ruc=previo.get("ruc", ""), razon_social=previo.get("razon_social", ""))
    try:
        cuentas.guardar_facturacion(p["id"], cuentas.validar_facturacion(p["id"], datos, socio=bool(p.get("socio"))))
    except ordenes.Invalido:
        pass


@router.post("/api/ruc")
def api_ruc(request: Request, datos: dict = Body(...)):
    """Razón social de un RUC, para la factura. Con cuenta y con topes: el plan de consultas es limitado y
    lo comparte el panel. Pasado el tope del día, se escribe a mano."""
    from webapp import consulta_documento
    p = _con_cuenta(request)
    _limite(f"ruc:{p['id']}", 10)
    _limite("ruc-web", 100, 86400)
    return JSONResponse({"ok": True, **consulta_documento.ruc_para_la_web(datos.get("ruc"))})


@router.post("/api/mis-datos")
def api_mis_datos(request: Request, tareas: BackgroundTasks, datos: dict = Body(...)):
    """Mi cuenta → Mis datos: un solo botón guarda los datos personales, el directorio, los datos para comprobantes y
    el CV.     Todo se valida antes de escribir: si algo está mal, no se guarda una parte sí y otra no."""
    from webapp.sitio import directorio
    p = _con_cuenta(request)
    _limite(f"mis-datos:{p['id']}", 60)
    if (p.get("documento") or {}).get("tipo") == "dni":
        datos = {**datos, **({} if p.get("socio") else {"dni": p["documento"]["numero"]})}
    elif not p.get("socio") and datos.get("tipo_documento") == "dni" and datos.get("numero_documento"):
        datos = {**datos, "dni": datos["numero_documento"]}      # un solo DNI: el de su cuenta y el de su boleta
    factura = cuentas.validar_facturacion(p["id"], datos, socio=bool(p.get("socio")))
    # El LinkedIn de un socio vive en su ficha (el directorio lo lee de ahí): no se copia en el CV
    del_cv = {**datos, "linkedin": ""} if p.get("member_id") else datos
    try:
        cv = admision.validar_cv(del_cv)
    except admision.Invalido as e:
        return _invalido(e)
    con_asistente = bool(p.get("member_id")) and "asistente_email" in datos
    if con_asistente:
        from webapp import asistentes
        previa = (pdb.members_col.find_one({"member_id": p["member_id"]}, {"asistente": 1}) or {}).get("asistente") or {}
        try:
            suya = asistentes.validar(p["member_id"], datos.get("asistente_nombre"), datos.get("asistente_email"),
                                      bool(datos.get("asistente_copia")), bool(datos.get("asistente_acceso")))
        except ValueError as e:
            return _error(str(e))
        if suya and suya["email"] != previa.get("email"):
            _limite(f"asistente:{p['id']}", 5, 86400)      # cada cambio le envía un correo a esa persona
    r = api_perfil(request, tareas, datos)          # valida y guarda la ficha; con un error no se escribe nada
    if r.status_code != 200:
        return r
    cuentas.guardar_facturacion(p["id"], factura)
    titular = admision.titular_de(p)
    previo = admision.cv_de(titular)
    if any(previo[k] != v for k, v in cv.items()):
        admision.guardar_cv(titular, del_cv, p["email"])
    mensaje = "Tus datos quedaron guardados."
    if con_asistente and asistentes.guardar(p["member_id"], suya, p["email"], origen="web"):
        if suya and suya["email"] != previa.get("email"):
            tareas.add_task(avisos.bienvenida_asistente, p["member_id"])
            mensaje += f" Le escribimos a {suya['nombre']} con las instrucciones, con copia a ti."
        elif not suya:
            mensaje += " Tu asistente ya no recibe copias ni gestiona tus temas."
    if p.get("member_id"):
        pref = directorio.guardar(p["member_id"], datos, p["email"])
        mensaje += " Apareces en el directorio de asociados." if pref["visible"] else " No apareces en el directorio."
    return JSONResponse({"ok": True, "mensaje": mensaje}, background=tareas)


@router.post("/api/ordenes/{orden_id}/anular")
def api_anular(request: Request, orden_id: str, tareas: BackgroundTasks):
    p = _con_cuenta(request)
    p = _de_la_solicitud(p, ordenes.por_id(orden_id))
    o = ordenes.anular(orden_id, asistente.quien(p), por_persona=True)
    tareas.add_task(avisos.equipo, f"↩️ Anulado desde la web · {o['descripcion']}\n{o['nombre']} <{o['email']}>")
    return JSONResponse({"ok": True, "ir": f"{BASE}/asistente/{p['member_id']}" if p.get("gestor") else f"{BASE}/cuenta"}, background=tareas)


# ── API: trámites ─────────────────────────────────────────────────────────────

@router.post("/api/postular")
def api_postular(request: Request, tareas: BackgroundTasks):
    p = _con_cuenta(request)
    if p.get("socio"):
        return _error("Ya eres socio de IPIDET.")
    _limite(f"postular:{p['id']}", 3, 86400)
    pid = _ficha_publico(p["email"], {k: p[k] for k in ("nombre", "apellido", "celular", "empresa", "ciudad")},
                         "web-admision", "Quiero asociarme (web)")
    try:
        _, creada = pdb.crear_postulacion(pid, origen="web", usuario="web",
                                          detalle="Pidió asociarse desde la web")
    except ValueError:
        # El correo figura en el padrón pero sin acceso de socio (retiro, dos fichas…): lo ve una persona.
        return _error("Tu correo ya está registrado en IPIDET. Escríbenos y revisamos tu situación.")
    if creada:
        tareas.add_task(avisos.equipo, f"📝 Quiere asociarse (web)\n{p['nombre_completo']} <{p['email']}>")
    # Todo se completa en línea: solicitud, CV, documentos y firmas de los proponentes.
    return JSONResponse({"ok": True, "ir": f"{BASE}/postulacion"}, background=tareas)


# ── Postulación en línea (solicitud, CV, documentos y firmas digitales) ───────

def _mi_postulacion(request: Request) -> tuple[dict, dict]:
    p = _con_cuenta(request)
    if p.get("socio"):
        raise HTTPException(403, "Ya eres asociado de IPIDET.")
    pos = admision.postulacion_de(p)
    if not pos:
        raise HTTPException(409, "Primero empieza tu postulación.")
    return p, pos


def _invalido(e: Exception) -> JSONResponse:
    return _error(str(e))


@router.get("/postulacion")
def postulacion(request: Request):
    from webapp import convocatorias
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    if not p["registrada"]:
        return RedirectResponse(f"{BASE}/completar?next={quote(f'{BASE}/postulacion', safe='')}", status_code=303)
    if p.get("socio"):
        return RedirectResponse(f"{BASE}/cuenta#firmas", status_code=303)
    pos = admision.postulacion_de(p)
    titular = admision.titular_de(p)
    cv = admision.cv_de(titular)
    w = convocatorias.para_la_web()
    ctx = {"pos": pos, "cv": cv, "cv_secciones": admision.CV_SECCIONES, "grados": admision.GRADOS,
           "ayuda_cv": admision.AYUDA_CV, "opciones": admision.opciones(), "otra": admision.OTRA,
           "convocatoria": w, "seguimiento": convocatorias.de_la_persona(p["email"]), "reglas": admision.reglas(),
           "texto_reglas": admision.texto_reglas(), "bloques": admision.SOLICITUD, "estados_firma": admision.ESTADOS_FIRMA}
    if pos:
        ctx.update(sol=admision.propuesta(pos, p), enviada=admision.enviada(pos), proponentes=pos.get("proponentes") or [],
                   validas=len(admision.firmas_validas(pos)), web=pos.get("web") or {})
    return _pagina(request, "postulacion.html", "tramites", **ctx)


@router.post("/api/postulacion/solicitud")
def api_solicitud(request: Request, tareas: BackgroundTasks, datos: dict = Body(...)):
    """Guarda solicitud y CV juntos (un solo formulario). Con «enviar», además la envía si no falta nada;
    si falta, devuelve todos los campos que faltan para marcarlos en rojo."""
    p, pos = _mi_postulacion(request)
    _limite(f"solicitud:{p['id']}", 80)
    titular = admision.titular_de(p)
    try:
        sol = admision.guardar_solicitud(pos, datos, p)
        admision.guardar_cv(titular, datos, p["email"])
        # Mis datos y la solicitud dicen lo mismo: nombre, apellidos y celular quedan también en la cuenta.
        al_dia = {k: sol[c] for k, c in (("nombre", "nombres"), ("apellido", "apellidos"), ("celular", "celular")) if sol.get(c)
                 and not (k != "celular" and (p.get("documento") or {}).get("verificado"))}
        if al_dia:
            cuentas.cuentas_col.update_one({"_id": ObjectId(p["id"])}, {"$set": al_dia})
        if datos.get("accion") != "enviar":
            return _bien(mensaje="Guardamos tu avance. Puedes seguir cuando quieras.")
        pos = admision.enviar_solicitud(pos, titular, p["id"], bool((p.get("documento") or {}).get("verificado")))
        sol = pos["web"]["solicitud"]          # con el nombre de su DNI: la cuenta queda igual, con su documento
        cuentas.cuentas_col.update_one({"_id": ObjectId(p["id"])}, {"$set": {
            "nombre": sol["nombres"], "apellido": sol["apellidos"],
            "documento": {"tipo": sol["tipo_documento"], "numero": sol["numero_documento"],
                          "verificado": pos["web"]["nombre_verificado"] == "si"}}})
    except admision.ErroresEnvio as e:
        return JSONResponse({"ok": False, "error": str(e), "campos": e.campos}, status_code=400)
    except admision.Invalido as e:
        return _invalido(e)
    tareas.add_task(avisos.equipo, f"📨 Solicitud de admisión enviada desde la web\n{admision.nombre_postulante(pos)} <{p['email']}>\n"
                                   "Revísala en Postulantes.")
    tareas.add_task(avisos.solicitud_enviada, p["email"], admision.nombre_postulante(pos))
    return JSONResponse({"ok": True, "ir": f"{BASE}/postulacion#proponentes"}, background=tareas)


@router.post("/api/postulacion/buscar")
def api_buscar_aval(request: Request, datos: dict = Body(...)):
    p, pos = _mi_postulacion(request)
    _limite(f"buscar-aval:{p['id']}", 40)
    ya = {f["member_id"] for f in pos.get("proponentes") or [] if f["estado"] in ("invitado", "firmado")}
    return _bien(resultados=admision.buscar_avales(str(datos.get("q") or "")[:80], ya))


@router.post("/api/postulacion/invitar")
def api_invitar(request: Request, tareas: BackgroundTasks, datos: dict = Body(...)):
    p, pos = _mi_postulacion(request)
    _limite(f"invitar:{p['id']}", 10, 86400)
    try:
        inv = admision.invitar(pos, str(datos.get("member_id") or "")[:40], "postulante", p["email"])
    except admision.Invalido as e:
        return _invalido(e)
    tareas.add_task(avisos.invitacion_firma, inv["member_id"], admision.nombre_postulante(pos), inv["id"])
    return JSONResponse({"ok": True, "ir": f"{BASE}/postulacion#proponentes"}, background=tareas)


@router.post("/api/postulacion/retirar")
def api_retirar(request: Request, datos: dict = Body(...)):
    p, pos = _mi_postulacion(request)
    try:
        admision.retirar(pos, str(datos.get("inv") or "")[:40], p["email"])
    except admision.Invalido as e:
        return _invalido(e)
    return _bien(ir=f"{BASE}/postulacion#proponentes")


@router.post("/api/postulacion/ayuda")
def api_ayuda(request: Request, tareas: BackgroundTasks):
    p, pos = _mi_postulacion(request)
    _limite(f"ayuda:{p['id']}", 3, 86400)
    admision.pedir_ayuda(pos)
    tareas.add_task(avisos.equipo, f"🤝 Pide ayuda con sus proponentes\n{admision.nombre_postulante(pos)} <{p['email']}>\n"
                                   "Invita a dos asociados desde su ficha en Postulantes.")
    return JSONResponse({"ok": True, "mensaje": "Listo: el equipo de IPIDET te ayudará a conseguir a tus proponentes y te avisaremos."},
                        background=tareas)


@router.get("/firmas/{inv_id}")
def ver_firma(request: Request, inv_id: str):
    """El asociado invitado revisa la solicitud antes de firmar (sin DNI, domicilio ni celular del postulante)."""
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    pos, inv = admision.invitacion(inv_id)
    if not inv or inv["member_id"] != p.get("member_id"):
        raise HTTPException(404)
    web = pos.get("web") or {}
    sol = {k: v for k, v in (web.get("solicitud") or {}).items() if k not in admision.PRIVADOS}
    ok, por_que = admision.puede_avalar(inv["member_id"])
    return _pagina(request, "firma.html", "cuenta", inv=inv, pos=pos, sol=sol, cv=web.get("cv_enviado") or {},
                   cv_secciones=admision.CV_SECCIONES, bloques=admision.SOLICITUD, privados=admision.PRIVADOS,
                   nombre=admision.nombre_postulante(pos), lista=admision.enviada(pos),
                   trabajo=admision.trabajo_actual(web.get("cv_enviado") or {}),
                   declaracion=admision.DECLARACION.format(nombre=admision.nombre_postulante(pos)),
                   puede=ok, por_que=por_que, texto_reglas=admision.texto_reglas(),
                   abierta=pos.get("etapa") in catalogos.ETAPAS_POSTULANTE_ABIERTAS)


@router.post("/api/firmas/{inv_id}")
def api_firmar(request: Request, inv_id: str, tareas: BackgroundTasks, datos: dict = Body(...)):
    p = _con_cuenta(request)
    if not p.get("member_id"):
        raise HTTPException(403, "Solo un asociado puede firmar como proponente.")
    _limite(f"firmar:{p['id']}", 20)
    firma = datos.get("accion") == "firmar"
    try:
        pos, inv = admision.responder(inv_id, p, firma, str(datos.get("motivo") or ""), _ip(request),
                                      bool(datos.get("declara")))
    except admision.Invalido as e:
        return _invalido(e)
    nombre = admision.nombre_postulante(pos)
    tareas.add_task(avisos.firma_respondida, pos, inv, nombre)
    tareas.add_task(avisos.equipo, f"{'✍️' if firma else '🚫'} {inv['nombre']} {'firmó' if firma else 'no puede firmar'} "
                                   f"la solicitud de {nombre}" + (f"\nMotivo: {inv.get('motivo')}" if inv.get("motivo") else "")
                                   + f"\nFirmas válidas: {len(admision.firmas_validas(pos))} de {admision.reglas()['firmas_necesarias']}")
    return JSONResponse({"ok": True, "ir": f"{BASE}/cuenta#firmas"}, background=tareas)


# ── Directorio de asociados (solo socios; cada uno elige si aparece) ──────────

@router.get("/directorio")
def ver_directorio(request: Request, q: str = ""):
    from webapp.sitio import directorio
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    if not p.get("socio"):
        return _pagina(request, "directorio.html", "directorio", solo_socios=True)
    yo = pdb.members_col.find_one({"member_id": p["member_id"]}, {"directorio": 1})
    return _pagina(request, "directorio.html", "directorio", socios=directorio.listar(q[:80]), q=q[:80],
                   mis_preferencias=directorio.preferencias(yo))


@router.get("/directorio/{member_id}")
def ver_perfil(request: Request, member_id: str):
    from webapp.sitio import directorio
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    if not p.get("socio"):
        return RedirectResponse(f"{BASE}/directorio", status_code=303)
    propio = member_id == p.get("member_id")
    perfil = directorio.perfil(member_id, propio=propio)
    if not perfil:
        raise HTTPException(404)
    return _pagina(request, "perfil_socio.html", "directorio", perfil=perfil, cv_secciones=admision.CV_SECCIONES,
                   propio=propio)


@router.get("/directorio/{member_id}/foto")
def foto_directorio(request: Request, member_id: str):
    from webapp.sitio import directorio
    p = cuentas.persona(request)
    if not p or not p.get("socio"):
        raise HTTPException(404)
    if member_id != p.get("member_id") and not directorio.es_visible(member_id, "foto"):
        raise HTTPException(404)
    return fotos.respuesta(member_id, "private, max-age=3600")


@router.post("/api/constancia")
def api_constancia(request: Request, datos: dict = Body(default={})):
    """El socio activo genera su constancia: el mismo PDF que envía el equipo desde el panel."""
    from webapp import constancia
    p = _con_cuenta(request)
    if not p.get("socio"):
        return _error("La constancia es solo para socios activos.")
    clave = str(datos.get("tratamiento") or "")
    if clave not in constancia.TRATAMIENTOS:
        return _error("Elige cómo quieres que figure tu nombre: «el señor» o «la señora».")
    return _bien(ir=f"{BASE}/constancia/{clave}.pdf")


@router.get("/constancia/{clave}.pdf")
def ver_constancia(request: Request, clave: str):
    """Se genera en el momento, con la fecha de hoy, y no se guarda: no hay historial de constancias."""
    p = cuentas.persona(request)
    if not p:
        return _a_ingresar(request)
    return _constancia(p, clave)


def _constancia(p: dict, clave: str) -> Response:
    from webapp import constancia
    if not p.get("socio") or clave not in constancia.TRATAMIENTOS:
        raise HTTPException(404)
    _limite(f"constancia:{p['id']}", 20, 86400)
    pdf = constancia.generar_de_socio(p["member_id"], constancia.TRATAMIENTOS[clave])
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{constancia.nombre_archivo(p["member_id"], config.hoy())}"',
        "X-Content-Type-Options": "nosniff"})
