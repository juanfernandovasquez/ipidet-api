import io
import re
import base64 as _b64
from markupsafe import Markup, escape
from html import escape as _html_escape
from fastapi import FastAPI, Request, Form, Query, UploadFile, File, HTTPException, BackgroundTasks, Body
from bson import ObjectId
from typing import List
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Scope, Receive, Send
from fastapi.templating import Jinja2Templates
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
import webapp.db as pdb
import webapp.portal_db as portal_db
import webapp.portal_router as portal_routes
import webapp.auth as auth
import webapp.mailer as mailer
import webapp.scheduler as scheduler
import webapp.zoom_client as zoom_client
import webapp.variables_correo as vcorreo
from webapp import forma_pago, seguridad, tributos
from datetime import timedelta as _timedelta
from urllib.parse import quote as _quote, urlencode
from config import catalogos
from config.settings import SECRET_KEY, BREVO_WEBHOOK_TOKEN, PORTAL_API_BASE, WC_STORE_URL
import threading as _threading
import time as _time
import uuid as _uuid

# ── Temporary image store for test emails (in-memory, 30-min TTL) ─────────────
_tmp_images: dict = {}  # {uid: {"data": bytes, "mime": str, "exp": float}}

def _store_tmp_image(data: bytes, mime: str) -> str:
    uid = _uuid.uuid4().hex
    exp = _time.time() + 1800  # 30 minutes
    _tmp_images[uid] = {"data": data, "mime": mime, "exp": exp}
    # Clean expired entries while we're here
    now = _time.time()
    expired = [k for k, v in _tmp_images.items() if v["exp"] < now]
    for k in expired:
        _tmp_images.pop(k, None)
    return uid

# ── Brute-force protection (in-memory, resets on redeploy) ────────────────────
_login_attempts: dict = {}   # email → {"count": int, "locked_until": float}
_login_lock = _threading.Lock()
_login_por_ip = seguridad.Intentos(25, 900)      # frena probar una clave contra muchos correos
_portal_fallos = seguridad.Intentos(20, 900)

def _check_login_allowed(email: str) -> bool:
    with _login_lock:
        entry = _login_attempts.get(email)
        if entry and entry["locked_until"] > _time.time():
            return False
        return True

def _record_login_failure(email: str) -> int:
    with _login_lock:
        entry = _login_attempts.get(email, {"count": 0, "locked_until": 0.0})
        entry["count"] += 1
        if entry["count"] >= 5:
            entry["locked_until"] = _time.time() + 900  # 15 min lockout
        _login_attempts[email] = entry
        return entry["count"]

def _clear_login_attempts(email: str) -> None:
    with _login_lock:
        _login_attempts.pop(email, None)

# ── Safe helpers ──────────────────────────────────────────────────────────────

def _safe_float(val, default=None):
    try:
        return float(val) if val not in (None, "", "None") else default
    except (ValueError, TypeError):
        return default

def _safe_int(val, default=None):
    try:
        return int(float(val)) if val not in (None, "", "None") else default
    except (ValueError, TypeError):
        return default

def _oid(val: str):
    from bson import ObjectId as _ObjId
    try:
        return _ObjId(val)
    except Exception:
        raise HTTPException(status_code=404, detail="ID inválido")

def _oid_valido(val) -> bool:
    from bson import ObjectId as _ObjId
    return _ObjId.is_valid(str(val or ""))

from datetime import date as _date_cls, datetime, timezone  # noqa: E402

MAX_BULK_RECIPIENTS = 1000

# Sin /docs ni /openapi.json: no hace falta publicar el mapa de las rutas.
app = FastAPI(title="IPIDET Admin", docs_url=None, redoc_url=None, openapi_url=None)

from webapp.vendor import router as _vendor_router  # Alpine, Tailwind, etc. desde nuestro dominio
app.include_router(_vendor_router)
from webapp import bajas as _bajas  # Socios → Bajas (antes de /members/{id})
app.include_router(_bajas.router)
from webapp import organizacion as _org  # sección IPIDET: datos, logo, firma, consejo
app.include_router(_org.router)
from webapp import fotos as _fotos  # foto de perfil de los socios
app.include_router(_fotos.router)
from webapp.web_publica import router as _web_router, email_valido  # API pública para ipidet.org
app.include_router(_web_router)
from webapp.sitio import panel as _sitio_panel, rutas as _sitio_rutas  # web propia (/web) y su administración
app.include_router(_sitio_panel.router)
from webapp.sitio import biblioteca as _sitio_biblioteca  # Sitio web → Biblioteca
app.include_router(_sitio_biblioteca.router)
from webapp.sitio import registro as _sitio_registro  # Sitio web → Páginas de registro
app.include_router(_sitio_registro.router)
from webapp.sitio import empresas as _sitio_empresas  # ficha de empresa: grupo, socios ligados y acceso web
app.include_router(_sitio_empresas.router)
from webapp import egresos as _egresos  # Finanzas → Egresos
app.include_router(_egresos.router)
from webapp import bancos as _bancos  # Finanzas → Bancos y conciliación
app.include_router(_bancos.router)
from webapp import salud as _salud  # Gestión → Salud del ecosistema (solo lectura)
app.include_router(_salud.router)
from webapp import asistente as _asistente  # caja «Pregúntale a la IA» del Inicio (solo lectura)
app.include_router(_asistente.router)
from webapp import faqs_chat as _faqs_chat  # conversar con el agente para ajustar las FAQs
app.include_router(_faqs_chat.router)
from webapp import convocatorias as _convocatorias  # cronograma de admisión (antes de /postulantes/{id})
app.include_router(_convocatorias.router)
from webapp import estaticos as _estaticos  # caché larga con versión automática (?v=huella)
app.mount("/web/estatico", _estaticos.EstaticosConVersion(directory=str(_sitio_rutas.AQUI / "estatico")), name="sitio_estatico")
app.include_router(_sitio_rutas.router)

# CORS: solo permite llamadas desde el servidor WordPress (server-to-server)
_ORIGEN_WEB = WC_STORE_URL.rstrip("/")
app.add_middleware(
    CORSMiddleware,
    # La web (con y sin www) llama a /api/web/* y WordPress al portal.
    allow_origins=sorted({_ORIGEN_WEB, _ORIGEN_WEB.replace("://www.", "://"),
                          _ORIGEN_WEB.replace("://www.", "://").replace("://", "://www.")}),
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "X-WC-Webhook-Signature"],
)

_PUBLIC_PATHS = {"/login", "/logout", "/web", "/login/codigo", "/login/verificar"}
_PUBLIC_PREFIXES = ("/webhook/", "/api/portal/", "/api/web/", "/static/", "/correo-img/", "/vendor/", "/org/", "/web/")

class _AuthMiddleware:
    """Middleware ASGI puro — compatible con SessionMiddleware sin interferir en la cookie."""
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path in _PUBLIC_PATHS or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            await self.app(scope, receive, send)
            return
        session = scope.get("session", {})
        if not session.get("user_email"):
            response = RedirectResponse(f"/login?next={path}", status_code=302)
            await response(scope, receive, send)
            return
        # Permisos vigentes desde la base (cambian sin volver a entrar; el consejo rota): auth.acceso
        acc = auth.acceso(session.get("user_email"))
        if not acc:   # la cuenta se borró o se desactivó
            session.clear()
            response = RedirectResponse(f"/login?next={path}", status_code=302)
            await response(scope, receive, send)
            return
        session["user_role"] = acc["role"]
        if acc["role"] != "admin":
            metodo = scope.get("method", "GET")
            section = auth.section_for_path(path, metodo)
            if section == "__admin__":
                response = RedirectResponse("/", status_code=302)
                await response(scope, receive, send)
                return
            nivel = auth.nivel_en(acc["permisos"], section) if section else "editar"
            escribe = metodo not in ("GET", "HEAD")
            if not nivel or (escribe and nivel != "editar"):
                if section == auth.SIN_SECCION:
                    print(f"[permisos] {metodo} {path} no tiene sección en auth._PATH_MAP: se negó a {acc['email']}")
                etiqueta = auth.etiqueta_seccion(section)
                motivo = (f"Solo tienes permiso para ver {etiqueta}: no puedes cambiar nada aquí." if nivel
                          else f"No tienes acceso a {etiqueta}.")
                cabeceras = dict(scope.get("headers") or [])
                if escribe and (path.startswith("/api/") or b"json" in cabeceras.get(b"content-type", b"")
                                or b"json" in cabeceras.get(b"accept", b"") or path.startswith("/comprobantes")):
                    # Lo llama fetch: un 302 llegaría como «ok» sin haber hecho nada.
                    response = JSONResponse({"ok": False, "error": motivo}, status_code=403)
                elif escribe and nivel:
                    response = RedirectResponse("/" + path.strip("/").split("/")[0] + "?error=" + _quote(motivo),
                                                status_code=303)
                elif path.startswith("/api/"):
                    response = JSONResponse({"ok": False, "error": motivo}, status_code=403)
                else:
                    response = RedirectResponse("/?sin_acceso=1", status_code=302)
                await response(scope, receive, send)
                return

        # Todo formulario guardado da respuesta visible, salvo que la ruta ya informe algo.
        async def enviar(message):
            if (message["type"] == "http.response.start" and scope.get("method") == "POST"
                    and message["status"] == 303):
                destino = dict(message.get("headers", [])).get(b"location", b"")
                if not re.search(rb"[?&](ok|msg|error)=", destino):
                    session.setdefault("_flash", "Cambios guardados")
            await send(message)

        await self.app(scope, receive, enviar)

app.add_middleware(_AuthMiddleware)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, https_only=True, same_site="lax", max_age=86400)
from webapp import dominio as _dominio  # ipidet.org, enlaces antiguos de WordPress y de Render
app.add_middleware(_dominio.Dominio)
app.add_middleware(seguridad.Seguridad,  # va último: envuelve a todos
                   es_publica=lambda ruta: ruta in _PUBLIC_PATHS or ruta.startswith(_PUBLIC_PREFIXES))
templates = Jinja2Templates(directory="webapp/templates")
import os as _os
_static_dir = _os.path.join(_os.path.dirname(__file__), "static")
if _os.path.isdir(_static_dir):
    app.mount("/static", _estaticos.EstaticosConVersion(directory=_static_dir), name="static")
templates.env.globals["v_estatico"] = lambda nombre: _estaticos.version(_static_dir, nombre)

_URL_RE = re.compile(r'(https?://[^\s\|\]>\"\']+)')

def _autolink(text: str) -> Markup:
    if not text:
        return Markup("")
    def _replace(m):
        url = m.group(1)
        short = url if len(url) <= 50 else url[:47] + "…"
        return f'<a href="{escape(url)}" target="_blank" rel="noopener" class="text-blue-600 hover:underline break-all">{escape(short)}</a>'
    return Markup(_URL_RE.sub(_replace, str(escape(text))))

templates.env.filters["autolink"] = _autolink

def _format_fecha(value) -> str:
    """Formatea fecha ISO string o datetime a DD/MM/YYYY."""
    if not value:
        return '—'
    try:
        s = str(value)[:10]  # "YYYY-MM-DD"
        y, m, d = s.split('-')
        return f"{d}/{m}/{y}"
    except Exception:
        return str(value)

templates.env.filters["format_fecha"] = _format_fecha
templates.env.filters["estado_socio"] = lambda v: catalogos.ESTADOS_SOCIO.get(v, v or "—")


def _soles(value, decimales: int = 2) -> str:
    """S/ 3,120.00 — único formato de dinero en pantalla."""
    try:
        return f"S/\u00a0{float(value):,.{decimales}f}"
    except (TypeError, ValueError):
        return "—"

templates.env.filters["soles"] = _soles

STATUS_LABELS = catalogos.ESTADOS_PAGO
STATUS_ES = {k: v[0] for k, v in STATUS_LABELS.items()}


def _periodo(periodo: str | None) -> str:
    """Sin parámetro → período de trabajo. Un "" explícito se respeta (= todos)."""
    return catalogos.get_periodo_actual() if periodo is None else periodo


def _pagos_web_por_verificar() -> int:
    """Pagos informados en la página web (Yape, Plin, transferencia) que esperan que el equipo vea el abono."""
    return catalogos._cached("pagos_web_por_verificar", lambda: pdb._db.web_ordenes.count_documents({"estado": "en_revision"}))


def _ctx(request: Request, **kwargs):
    _acc = auth.acceso(request.session.get("user_email"))
    try:
        inbox_count = catalogos.get_correos_por_atender()
    except Exception:
        inbox_count = 0
    tipos_socio = catalogos.get_catalogo("tipos_socio")
    return {
        "flash": request.session.pop("_flash", None),
        "status_labels": STATUS_LABELS,
        "fuentes_publico": catalogos.FUENTES_PUBLICO,
        "estados_publico": catalogos.ESTADOS_PUBLICO,
        "interes_publico": pdb.INTERES_PUBLICO,
        "medios_pago": pdb.get_medios_pago(),
        "bancos": pdb.get_bancos(),
        "periodos": catalogos.get_periodos(),
        "periodos_cobro": catalogos.get_periodos_cobro(),
        "periodo_actual": catalogos.get_periodo_actual(),
        "tipos_socio": tipos_socio,
        "tipos_socio_items": [(t["valor"], t["label"]) for t in tipos_socio],
        "tipos_socio_labels": {t["valor"]: t["label"] for t in tipos_socio},
        "tipos_empresa": catalogos.get_catalogo("tipos_empresa"),
        "org": catalogos.get_organizacion(),
        "wc_store_url": WC_STORE_URL.rstrip("/"),
        "current_user_email":   request.session.get("user_email", ""),
        "current_user_role":    request.session.get("user_role", ""),
        # Secciones con algún nivel (el menú solo pregunta si entra); el nivel de la página actual, para el aviso
        "current_user_permisos": list(_acc["permisos"]) if _acc else [],
        "solo_lectura": bool(_acc and _acc["role"] != "admin" and auth.section_for_path(request.scope["path"])
                             and auth.nivel_en(_acc["permisos"], auth.section_for_path(request.scope["path"])) == "ver"),
        # Acciones delicadas (auth.ACCIONES) y secciones: para mostrar u ocultar botones y bloques
        "puede": lambda accion: bool(_acc and (_acc["role"] == "admin" or accion in _acc["acciones"])),
        "ve": lambda *secciones: bool(_acc and (_acc["role"] == "admin"
                                                or any(s in _acc["permisos"] for s in secciones))),
        # Rutas donde no puede guardar: la página desactiva esos formularios (ipidet.js)
        "mapa_escritura": auth.mapa_escritura(_acc),
        "secciones": auth.SECCIONES,
        "inbox_count": inbox_count,
        "faqs_por_revisar": catalogos.get_faqs_por_revisar(),
        "alianzas_por_revisar": catalogos.get_alianzas_por_revisar(),
        "ponentes_por_revisar": catalogos.get_ponentes_por_revisar(),
        "postulantes_por_atender": catalogos.get_postulantes_por_atender(),
        "pagos_web_por_verificar": _pagos_web_por_verificar(),
        **kwargs,
    }


@app.on_event("startup")
async def _startup():
    auth.seed_admin()
    import asyncio
    asyncio.create_task(scheduler.run_programados_scheduler())
    asyncio.create_task(scheduler.run_agente_correo_scheduler())
    asyncio.create_task(scheduler.run_rebotes_brevo_scheduler())
    # Backfills de datos históricos: como máximo una vez al día (Render despierta la web muchas veces).
    def _backfills():
        # Sin inferencias (R8): solo se resincroniza lo que ya está ligado por FK.
        pdb.correr_backfill_si_toca("resync_comprobantes", pdb.backfill_resync_comprobantes_with_payment_id,
                                    version=pdb.VERSION_SYNC_COMPROBANTES)
        for nombre, fn in (("payments_fecha_pago", pdb.backfill_payments_fecha_pago),
                           ("cuotas_codigo", pdb.backfill_cuotas_codigo)):
            pdb.correr_backfill_si_toca(nombre, fn)
    asyncio.get_running_loop().run_in_executor(None, _backfills)

    def _indices_sitio():
        from webapp.sitio import biblioteca as _b, cuentas as _c, imagenes as _im, ordenes as _o
        _c.asegurar_indices()
        _o.asegurar_indices()
        _b.asegurar_indices()
        _im.asegurar_indices()
        from webapp.sitio import empresas as _e
        _e.asegurar_indices()
        from webapp.sitio import admision as _adm
        _adm.asegurar_indices()
        from webapp import ingresos as _ing
        _ing.asegurar_indices()
        _egresos.asegurar_indices()
        _bancos.asegurar_indices()
        _asistente.asegurar_indices()
        _sitio_registro.asegurar_indices()
    asyncio.get_running_loop().run_in_executor(None, _indices_sitio)
    # La web pública deja lista su caché: el primer visitante tras un despliegue no espera las consultas.
    from webapp.sitio import rutas as _rutas_sitio
    asyncio.get_running_loop().run_in_executor(None, _rutas_sitio.precalentar)


# ── Dashboard ─────────────────────────────────────────────────────────────────

_SECTION_PATHS = [
    ("inbox", "/inbox"), ("members", "/members"), ("publico", "/publico"), ("postulantes", "/postulantes"),
    ("empresas", "/empresas"), ("billing", "/billing"), ("fraccionamientos", "/fraccionamientos"),
    ("productos", "/productos"), ("egresos", "/egresos"), ("bancos", "/bancos"), ("finanzas", "/wc-orders"),
    ("comunicaciones", "/comunicaciones"), ("eventos", "/eventos"), ("marketing", "/marketing"), ("faqs", "/faqs"),
    ("redes", "/redes"), ("organizacion", "/organizacion"), ("sitio", "/sitio"), ("alianzas", "/alianzas"),
    ("pendientes", "/pendientes"), ("salud", "/salud"), ("configuracion", "/configuracion"),
]

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    _a = auth.acceso(request.session.get("user_email")) or {"role": "viewer", "permisos": {}}
    role, permisos = _a["role"], _a["permisos"]
    if role != "admin" and "dashboard" not in permisos:
        for sec, path in _SECTION_PATHS:
            if sec in permisos:
                return RedirectResponse(path, status_code=302)
        return HTMLResponse("<h2 style='font-family:sans-serif;padding:2rem'>Sin acceso asignado. Contacta al administrador.</h2>")
    # Cada bloque solo con su permiso (la plantilla usa ve): sin Cobranzas no se ven cifras de cobranza ni morosos.
    ve = lambda s: role == "admin" or s in permisos  # noqa: E731
    from webapp import inicio
    d = inicio.calcular()
    return templates.TemplateResponse(request, "dashboard.html", _ctx(
        request, d=d, ia=_asistente.para_inicio(_a), fechas=[f for f in d.get("fechas") or [] if ve(f.get("seccion", ""))],
    ))


# ── Padrón ────────────────────────────────────────────────────────────────────

@app.get("/members", response_class=HTMLResponse)
def members_list(
    request: Request,
    search:        str = "",
    estado:        str = "",
    pago:          str = "",
    ubicacion:     str = "",
    tipo_socio:    str = "",
    email_est:     str = "",
    tiene_dni:     str = "",
    tiene_celular: str = "",
    alt_email_est: str = "",
    ingreso_web:   str = "",
    page:          int = 1,
    sort:          str = "nombre",
    sort_dir:      str = "asc",
    vista:         str = "",
):
    from webapp import conexion_web
    if vista == "graficos":
        from webapp import estadisticas_socios
        return templates.TemplateResponse(request, "members_graficos.html", _ctx(request, st=estadisticas_socios.calcular()))
    docs, total = pdb.get_members(
        search, estado, pago, ubicacion, page=page,
        sort=sort, sort_dir=sort_dir,
        email_est=email_est, tipo_socio=tipo_socio,
        tiene_dni=tiene_dni, tiene_celular=tiene_celular,
        alt_email_est=alt_email_est, ingreso_web=ingreso_web,
    )
    return templates.TemplateResponse(request, "members.html", _ctx(request,
        members=docs, total=total,
        search=search, estado=estado, pago=pago, ubicacion=ubicacion,
        tipo_socio=tipo_socio, email_est=email_est,
        tiene_dni=tiene_dni, tiene_celular=tiene_celular,
        alt_email_est=alt_email_est, ingreso_web=ingreso_web,
        page=page, per_page=50,
        total_pages=max(1, (total + 49) // 50),
        sort=sort, sort_dir=sort_dir,
        ubicaciones=pdb.get_member_ubicaciones(),
        filtros_url=urlencode({"search": search, "estado": estado, "pago": pago, "ubicacion": ubicacion, "tipo_socio": tipo_socio,
                               "email_est": email_est, "tiene_dni": tiene_dni, "tiene_celular": tiene_celular,
                               "alt_email_est": alt_email_est, "ingreso_web": ingreso_web}),
        ops_web=list(conexion_web.FILTROS.items()),
        titulos=pdb.get_member_titulos(),
        departamentos=pdb.DEPARTAMENTOS_PERU,
        periodos_alta=sorted(set(catalogos.get_periodos_cobro()) | {catalogos.get_periodo_actual()}, reverse=True),
    ))


MEMBERS_COLS = [
    ("id",             "ID"),
    ("apellidos",      "Apellidos"),
    ("nombres",        "Nombres"),
    ("email_principal","Email principal"),
    ("email_alt",      "Email alternativo"),
    ("dni",            "DNI"),
    ("celular",        "Celular"),
    ("centro_trabajo", "Centro de trabajo"),
    ("linkedin",       "LinkedIn"),
    ("ubicacion",      "Ubicación"),
    ("tipo_socio",     "Categoría"),
    ("estado",         "Estado"),
    ("pago_actual",    "Pago período actual"),
    ("ingreso_web",    "Última visita a la página web"),
]

@app.get("/members/export")
def members_export(
    request: Request,
    search:        str = "",
    estado:        str = "",
    pago:          str = "",
    ubicacion:     str = "",
    tipo_socio:    str = "",
    email_est:     str = "",
    tiene_dni:     str = "",
    tiene_celular: str = "",
    alt_email_est: str = "",
    ingreso_web:   str = "",
    cols:          str = "",
):
    selected = [c.strip() for c in cols.split(",") if c.strip()] if cols else [k for k, _ in MEMBERS_COLS]
    docs = pdb.get_members_export(
        search=search, estado=estado, pago=pago, ubicacion=ubicacion,
        tipo_socio=tipo_socio, email_est=email_est,
        tiene_dni=tiene_dni, tiene_celular=tiene_celular,
        alt_email_est=alt_email_est, ingreso_web=ingreso_web,
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Socios"

    col_labels = {k: lbl for k, lbl in MEMBERS_COLS}
    col_labels["pago_actual"] = f"Pago {catalogos.get_periodo_actual()}"
    headers = [col_labels[c] for c in selected if c in col_labels]
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    header_font = Font(bold=True, color="FFFFFF")
    for ci, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=ci, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")


    for ri, d in enumerate(docs, 2):
        emails = d.get("emails") or []
        ep = next((e["email"] for e in emails if e.get("principal") and e.get("estado") == "habilitado"),
                  next((e["email"] for e in emails if e.get("principal")), ""))
        alts = [e["email"] for e in emails if not e.get("principal") and e.get("email")]
        pago = d.get("pago_actual") or {}
        pago_str = STATUS_ES.get(pago.get("estado", ""), pago.get("estado", "")) if pago else ""

        val_map = {
            "id":             d.get("member_id", ""),
            "apellidos":      d.get("apellidos", ""),
            "nombres":        d.get("nombres", ""),
            "email_principal": ep,
            "email_alt":      "; ".join(alts),
            "dni":            d.get("dni") or "",
            "celular":        (d.get("celular") or "") + (" (no sirve)" if d.get("celular") and d.get("celular_malo") else ""),
            "centro_trabajo": d.get("centro_trabajo") or "",
            "linkedin":       d.get("linkedin") or "",
            "ubicacion":      d.get("ubicacion") or "",
            "tipo_socio":     d.get("tipo_socio") or "",
            "estado":         d.get("estado") or "",
            "pago_actual":    pago_str,
            "ingreso_web":    _format_fecha((d.get("conexion_web") or {}).get("ultima")) if d.get("conexion_web") else "Nunca ingresó",
        }
        for ci, col_key in enumerate(selected, 1):
            if col_key in val_map:
                ws.cell(row=ri, column=ci, value=val_map[col_key])

    for col in ws.columns:
        max_len = max((len(str(c.value or "")) for c in col), default=10)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 45)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=socios.xlsx"},
    )


def _nombre_segun_dni(dni: str, nombres: str, apellidos: str) -> tuple[str, str]:
    """Nombres y apellidos como en su DNI, para quien entra al padrón. Si el DNI es de otra persona, ValueError; con otro
    documento o sin servicio, quedan los escritos."""
    from webapp import consulta_documento
    of = consulta_documento.persona_de_dni(dni)
    if of.get("error"):
        return nombres, apellidos
    if consulta_documento.comparar(f"{nombres} {apellidos}", of) == "otro":
        raise ValueError(f"El DNI {dni.strip()} es de {of['nombre']}: revisa el número o el nombre antes de crear al socio")
    return of["nombres"].title(), of["apellidos"].title()


@app.post("/members/consulta-dni")
def member_consulta_dni(request: Request, datos: dict = Body(...)):
    """Nombre oficial de un DNI, para «Nuevo socio» y para revisar el de una ficha. No guarda nada."""
    from webapp import consulta_documento
    from webapp.sitio import cuentas as _cuentas_web
    dni = str(datos.get("dni") or "").strip()
    if not _cuentas_web.permitido(f"consulta-doc:{_usuario(request)}", 60, 3600):
        return {"ok": False, "error": "Hiciste muchas consultas seguidas. Escribe los datos a mano."}
    of = consulta_documento.persona_de_dni(dni)
    if of.get("error"):
        return {"ok": False, "error": "" if of.get("sin_token") else of["error"]}
    ya = pdb.members_col.find_one({"dni": dni, "member_id": {"$ne": str(datos.get("member_id") or "")}}, {"member_id": 1})
    escrito = str(datos.get("nombre") or "").strip()
    return {"ok": True, "nombres": of["nombres"].title(), "apellidos": of["apellidos"], "socio": (ya or {}).get("member_id", ""),
            "comparacion": consulta_documento.comparar(escrito, of) if escrito else ""}


@app.post("/members/nuevo")
async def member_nuevo(
    request:         Request,
    apellidos:       str = Form(...),
    nombres:         str = Form(...),
    titulo:          str = Form(""),
    email:           str = Form(""),
    celular:         str = Form(""),
    centro_trabajo:  str = Form(""),
    ubicacion:       str = Form(""),
    extranjero:      str = Form(""),
    categoria:       str = Form(""),
    cuota_desde:     str = Form(""),
    fecha_ingreso:   str = Form(""),
    notas:           str = Form(""),
    linkedin:        str = Form(""),
    dni:             str = Form(""),
):
    try:
        nombres, apellidos = await _en_hilo(_nombre_segun_dni, dni, nombres, apellidos)
        ubicacion = pdb.normalizar_ubicacion(ubicacion, bool(extranjero))
    except ValueError as exc:
        return RedirectResponse(f"/members?error={_quote(str(exc))}", status_code=303)
    try:
        linkedin = pdb.normalizar_linkedin(linkedin)
    except ValueError:
        # El enlace es opcional: un dato mal escrito no debe impedir crear el socio.
        linkedin = ""
        request.session["_flash"] = "Socio creado. El LinkedIn no era un enlace válido y no se guardó."
    try:
        member_id = pdb.create_member(
            apellidos=apellidos, nombres=nombres, titulo=titulo,
            email=email, celular=celular, centro_trabajo=centro_trabajo,
            ubicacion=ubicacion, fecha_ingreso=fecha_ingreso, notas=notas, linkedin=linkedin, extranjero=bool(extranjero),
            categoria=categoria, cuota_desde=cuota_desde.strip() or None, dni=dni,
        )
    except ValueError as exc:
        request.session.pop("_flash", None)
        return RedirectResponse(f"/members?error={_quote(str(exc))}", status_code=303)
    return RedirectResponse(f"/members/{member_id}", status_code=303)


@app.get("/members/{member_id}", response_class=HTMLResponse)
def member_detail(request: Request, member_id: str):
    doc = pdb.get_member(member_id)
    if not doc:
        return RedirectResponse("/members")
    mid, pagos = doc["member_id"], doc.get("payments") or []
    acc = auth.acceso(request.session.get("user_email") or "") or {}
    puede_ver = lambda sec: acc.get("role") == "admin" or auth.nivel_en(acc.get("permisos") or {}, sec) != ""
    # Cada bloque hace sus consultas y la base está lejos (~0,2 s cada una): se piden a la vez (sección 16, «Velocidad»)
    partes = _a_la_vez({
        "nombres_producto": lambda: {str(x["_id"]): x.get("nombre", "") for x in pdb.productos_col.find({}, {"nombre": 1})},
        "detalle_pagos": lambda: pdb.detalle_comprobantes_de_pagos(pagos),
        "eventos_socio": lambda: pdb.eventos_de_socio(mid),
        "pagos_eventos": lambda: pdb.pagos_eventos_de_socio(mid),
        "cargos_consejo": lambda: _org.cargos_de_socio(mid),
        "categoria": lambda: pdb.categoria_socio(doc, pagos),
        "cobranza_socio": lambda: _cobranza_de_socio(mid),
        "web": lambda: _web_de_socio(doc),
        "duplicados": lambda: _duplicados_de(mid),
        "sociedades": lambda: sorted(
            pdb.companies_col.find({}, {"nombre": 1, "razon_social": 1, "grupo": 1}),
            key=lambda c: ((c.get("grupo") or c.get("nombre") or "").lower(), (c.get("razon_social") or "").lower())),
        "contactos": lambda: _contactos_de_socio(doc, enviados=puede_ver("comunicaciones"), recibidos=puede_ver("inbox")),
    })
    return templates.TemplateResponse(request, "member.html", _ctx(
        request,
        member=doc,
        **partes.pop("web"),
        **partes,
        faltan_datos=_faltan_datos(doc) if doc.get("estado") == "activo" else [],
        **_bajas.contexto_modal(),
        whatsapp="" if doc.get("celular_malo") else _whatsapp_de(doc.get("celular")),
        titulos=pdb.get_member_titulos(),
        departamentos=pdb.DEPARTAMENTOS_PERU,
        lugar_form=pdb.partes_ubicacion(doc.get("ubicacion")),
        periodos_categoria=sorted(set(catalogos.get_periodos()) | {catalogos.get_periodo_actual()}, reverse=True),
    ))


def _a_la_vez(tareas: dict) -> dict:
    """Corre varias lecturas en paralelo: {nombre: función} → {nombre: resultado}. Solo lecturas."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(8, len(tareas))) as grupo:
        futuros = {k: grupo.submit(f) for k, f in tareas.items()}
        return {k: f.result() for k, f in futuros.items()}


def _faltan_datos(doc: dict) -> list[str]:
    """Lo que le falta a la ficha para que todo lo demás funcione (boletas, avisos, constancias, saludos)."""
    faltan = [etq for campo, etq in (("dni", "DNI"), ("celular", "celular"), ("fecha_nacimiento", "fecha de nacimiento"),
                                     ("sexo", "sexo"), ("centro_trabajo", "centro de trabajo"), ("ubicacion", "ubicación"))
              if not doc.get(campo)]
    if doc.get("celular") and doc.get("celular_malo"):
        faltan.insert(0, "un celular que funcione")
    return faltan if pdb.correo_principal(doc) else ["un correo que funcione"] + faltan


def _whatsapp_de(celular) -> str:
    """Enlace para escribirle por WhatsApp: solo un celular peruano (9 dígitos que empiezan en 9), o ""."""
    m = re.search(r"(?<!\d)9\d{8}(?!\d)", re.sub(r"(?<=\d)[ .-](?=\d)", "", re.sub(r"\+?\b51[ -]?(?=9)", "", str(celular or ""))))
    return f"https://wa.me/51{m.group(0)}" if m else ""


def _contactos_de_socio(doc: dict, enviados: bool, recibidos: bool) -> list[dict] | None:
    """Lo que se le escribió (Comunicaciones y recordatorios de cuotas) y lo que escribió (cola de correos), del más
    reciente al más antiguo. None si quien mira no tiene ninguna de esas secciones."""
    if not (enviados or recibidos):
        return None
    filas = []
    if enviados:
        filas += [{**c, "tipo": "enviado"} for c in pdb.comunicaciones_de_socio(doc["member_id"])]
        filas += [{"tipo": "enviado", "fecha": r["fecha"], "asunto": r.get("asunto") or "Recordatorio de cuota",
                   "email": r.get("email") or "", "usuario": r.get("usuario") or "", "cobranza": True, "fallo": False}
                  for p in pdb.payments_col.find({"member_id": doc["member_id"], "recordatorios.0": {"$exists": True}}, {"recordatorios": 1})
                  for r in p["recordatorios"] if r.get("fecha")]
    if recibidos:
        from webapp import agente_db
        filas += [{"tipo": "recibido", "id": str(c["_id"]), "fecha": c["fecha"], "asunto": c.get("asunto") or "(sin asunto)",
                   "email": c.get("de_email") or "", "resumen": c.get("resumen") or "", "estado": c.get("estado") or ""}
                  for c in agente_db.correos_de_remitente([e.get("email") for e in doc.get("emails") or []], 40) if c.get("fecha")]
    from webapp.conexion_web import en_lima
    for f in filas:
        f["fecha"] = en_lima(f["fecha"])
    # Los recordatorios pueden traer la fecha como texto: se ordena por su forma ISO
    return sorted(filas, key=lambda f: f["fecha"].isoformat() if hasattr(f["fecha"], "isoformat") else str(f["fecha"]), reverse=True)


def _cobranza_de_socio(member_id: str) -> dict:
    """Lo que debe el socio (webapp/cobranza.py) y su último aviso de cobranza, para la cabecera de la ficha."""
    from webapp import cobranza
    c = cobranza.cartera([member_id]).get(member_id) or {"lineas": [], "total": 0.0, "exigible": 0.0,
                                                          "a_cargo_empresa": [], "en_revision": []}
    u = cobranza.ultimo_contacto([member_id]).get(member_id)
    return {**c, "ultimo_contacto": u.date().isoformat() if u else ""}


def _duplicados_de(member_id: str) -> list[dict]:
    """Fichas que parecen la misma persona, con lo que haría la unión (sin escribir nada)."""
    from webapp import socios_unir
    salida = []
    for x in socios_unir.posibles(member_id):
        if x["misma_persona"]:
            try:
                pl = socios_unir.plan(member_id, x["member_id"])
                x["pagos"], x["conflictos"] = pl["pagos"], pl["conflictos"]
            except ValueError as e:
                x["pagos"], x["conflictos"] = [], [str(e)]
        salida.append(x)
    return salida


@app.post("/members/{member_id}/unir")
async def member_unir(request: Request, member_id: str, duplicado: str = Form(...)):
    """Une una ficha duplicada a esta (acción «members.unir»). Ver webapp/socios_unir.py."""
    from webapp import socios_unir
    if not auth.puede_req(request, "members.unir"):
        return _sin_accion("members.unir", f"/members/{member_id}")
    try:
        r = socios_unir.unir(member_id, duplicado.strip(), request.session.get("user_email", ""))
    except ValueError as e:
        return RedirectResponse(f"/members/{member_id}?error=" + _quote(str(e)), status_code=303)
    return RedirectResponse(f"/members/{member_id}?ok=" + _quote(f"Se unió {duplicado}. Pagos: "
                            + (", ".join(f"{x['periodo']} {x['estado']}" for x in r["pagos"]) or "ninguno") + "."), status_code=303)


def _web_de_socio(doc: dict) -> dict:
    """Cómo ve la página web a este socio: sus cuentas (por los correos de su ficha) y si lo reconoce como socio."""
    from webapp.sitio import cuentas as _cuentas
    correos = [(e.get("email") or "").strip().lower() for e in doc.get("emails") or [] if e.get("email")]
    filas = list(_cuentas.cuentas_col.find({"email": {"$in": correos}},
                                           {"email": 1, "perfil_completo": 1, "ultimo_ingreso": 1, "ultima_visita": 1,
                                            "created_at": 1, "bloqueada": 1, "facturacion": 1}).sort("ultimo_ingreso", -1))
    validos = [e for e in doc.get("emails") or [] if e.get("estado") != "inhabilitado" and e.get("origen") != "portal"]
    motivo = ""
    if doc.get("estado") != "activo":
        motivo = "su estado no es «activo»."
    elif not validos:
        motivo = "no tiene correos habilitados (los del portal de WordPress no sirven para ingresar)."
    dobles = _cuentas.en_varias_fichas([e["email"] for e in validos]) if not motivo else []
    aviso = ""
    if dobles and len(dobles) == len(validos):
        motivo = f"el correo {dobles[0]} está también en otra ficha activa; corrígelo o une las fichas para que lo reconozca."
    elif dobles:
        # Con sus otros correos sí entra como socio; con el compartido, no (no se sabe de quién es).
        aviso = f"El correo {', '.join(dobles)} está también en otra ficha: con ese correo la página web no lo reconoce."
    from webapp import conexion_web
    conexion = conexion_web.de_socio(doc, {f["email"]: f for f in filas if f.get("ultimo_ingreso")})
    for f in filas:
        f.pop("_id", None)
        f["ultima"] = conexion_web.ultima(f)
    from webapp.sitio import admision as _adm, directorio as _dir
    pref = _dir.preferencias(doc)
    cv = _adm.cv_de(f"member:{doc.get('member_id')}")
    return {"dir_visible": pref["visible"], "dir_muestra": [etq.removeprefix("Mi ").removeprefix("Mis ") for k, etq, _ in _dir.CAMPOS if pref["mostrar"][k]],
            "cv_web": cv if any(cv[k] for k in cv if k != "updated_at") else None, "cv_secciones": _adm.CV_SECCIONES,
            "conexion": conexion, "cuentas_web": filas, "web_socio": not motivo, "web_motivo": motivo, "web_aviso": aviso}


@app.post("/members/{member_id}/emails/toggle")
async def toggle_email(member_id: str, email: str = Form(...), estado: str = Form(...)):
    pdb.update_email_status(member_id, email, estado)
    return RedirectResponse(f"/members/{member_id}", status_code=303)


def _volver_a_ficha(member_id: str, ok: str = "", error: str = "", ancla: str = "") -> RedirectResponse:
    aviso = f"?error={_quote(error)}" if error else (f"?ok={_quote(ok)}" if ok else "")
    return RedirectResponse(f"/members/{member_id}{aviso}{'#' + ancla if ancla else ''}", status_code=303)


@app.post("/members/{member_id}/emails/set-principal")
async def set_email_principal(member_id: str, email: str = Form(...)):
    try:
        pdb.set_email_principal(member_id, email)
    except ValueError as e:
        return _volver_a_ficha(member_id, error=str(e))
    return _volver_a_ficha(member_id, ok=f"Ahora se le escribe a {email}.")


@app.post("/members/{member_id}/emails/add")
async def add_email(member_id: str, new_email: str = Form(...)):
    try:
        return _volver_a_ficha(member_id, ok=f"Se agregó {pdb.add_email(member_id, new_email)}.")
    except ValueError as e:
        return _volver_a_ficha(member_id, error=str(e))


@app.post("/members/{member_id}/emails/rename")
async def rename_email(request: Request, member_id: str, old_email: str = Form(...), new_email: str = Form(...)):
    if old_email == new_email:
        return _volver_a_ficha(member_id)
    try:
        nuevo = pdb.rename_email(member_id, old_email, new_email)
    except ValueError as e:
        return _volver_a_ficha(member_id, error=str(e))
    pdb.add_comentario(member_id, f"Se corrigió el correo {old_email} → {nuevo}.", request.session.get("user_email", ""))
    return _volver_a_ficha(member_id, ok=f"Correo corregido: {nuevo}.")


@app.post("/members/{member_id}/emails/delete")
async def delete_email(request: Request, member_id: str, email: str = Form(...)):
    try:
        r = pdb.delete_email(member_id, email, request.session.get("user_email", ""))
    except ValueError as e:
        return _volver_a_ficha(member_id, error=str(e))
    return _volver_a_ficha(member_id, ok=f"Se eliminó {email}. " + (
        f"Su correo principal es {r['principal']}." if r["principal"] else "La ficha quedó sin ningún correo."))


@app.post("/members/{member_id}/celular")
async def marcar_celular(request: Request, member_id: str, numero: str = Form(""), sirve: str = Form("")):
    """Marca que el celular de la ficha no sirve, o que sí (sirve=1)."""
    try:
        pdb.marcar_celular(member_id, numero, sirve == "1", request.session.get("user_email", ""))
    except ValueError as e:
        return _volver_a_ficha(member_id, error=str(e))
    return _volver_a_ficha(member_id, ok=f"El celular {numero} quedó como que {'sí funciona' if sirve == '1' else 'no sirve'}.")


@app.post("/members/{member_id}/asistente")
async def guardar_asistente(request: Request, tareas: BackgroundTasks, member_id: str, nombre: str = Form(""), email: str = Form(""),
                            copia: str = Form(""), acceso: str = Form(""), avisar: str = Form("")):
    """La persona que asiste al socio (webapp/asistentes.py). Sin nombre ni correo = se quita."""
    from webapp import asistentes
    from webapp.sitio import avisos as _avisos_web
    try:
        datos = asistentes.validar(member_id, nombre, email, bool(copia), bool(acceso))
        cambio = asistentes.guardar(member_id, datos, request.session.get("user_email", ""))
    except ValueError as e:
        return _volver_a_ficha(member_id, error=str(e))
    if datos and avisar:
        tareas.add_task(_avisos_web.bienvenida_asistente, member_id)
    r = _volver_a_ficha(member_id, ok=(f"{datos['nombre']} quedó como su asistente." if datos else "Se quitó a su asistente.") if cambio
                        else ("Se le envió el correo con las instrucciones." if datos and avisar else "No había cambios que guardar."))
    r.background = tareas
    return r


@app.post("/members/{member_id}/comentarios/add")
async def add_comentario(request: Request, member_id: str, texto: str = Form(...)):
    if texto.strip():
        pdb.add_comentario(member_id, texto, request.session.get("user_email", ""))
    return _volver_a_ficha(member_id, ok="Comentario guardado.", ancla="notas")


@app.post("/members/{member_id}/comentarios/{comentario_id}/delete")
async def delete_comentario(member_id: str, comentario_id: str):
    pdb.delete_comentario(member_id, comentario_id)
    return _volver_a_ficha(member_id, ok="Comentario eliminado.", ancla="notas")


@app.post("/members/{member_id}/dni")
async def update_member_dni(member_id: str, request: Request, dni: str = Form(None)):
    ct = request.headers.get("content-type", "")
    if "application/json" in ct:
        data = await request.json()
        pdb.update_member_dni(member_id, (data.get("dni") or "").strip())
        return {"ok": True}
    pdb.update_member_dni(member_id, (dni or "").strip())
    return RedirectResponse(f"/members/{member_id}", status_code=303)


@app.post("/members/{member_id}/wp_user_id")
async def update_member_wp_user_id(member_id: str, wp_user_id: str = Form(...)):
    val = wp_user_id.strip()
    pdb.update_member_wp_user_id(member_id, int(val) if val else None)
    return RedirectResponse(f"/members/{member_id}", status_code=303)


@app.post("/members/{member_id}/update")
async def member_update(member_id: str, request: Request):
    data = await request.json()
    try:
        pdb.update_member(member_id, data, usuario=request.session.get("user_email", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


@app.post("/members/{member_id}/categoria")
async def member_categoria(member_id: str, request: Request):
    """Cambia (o define) la categoría: decisión explícita con motivo y desde qué año. Mudarse no la cambia."""
    data = await request.json()
    try:
        res = pdb.cambiar_categoria(member_id, str(data.get("categoria") or ""), str(data.get("motivo") or ""),
                                    str(data.get("desde") or ""), usuario=request.session.get("user_email", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, **res}


@app.post("/members/{member_id}/constancia/enviar")
async def enviar_constancia(
    request: Request,
    member_id: str,
    tratamiento: str = Form("el señor"),
):
    from datetime import date

    doc = pdb.get_member(member_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Socio no encontrado")

    if doc.get("estado") != "activo":
        raise HTTPException(status_code=400, detail="Fue retirado del padrón: la constancia acredita que es asociado hoy.")
    email_dest = pdb.correo_principal(doc)
    if not email_dest:
        raise HTTPException(status_code=400, detail="El socio no tiene email habilitado")

    from webapp import constancia as _constancia
    fecha_emision = date.today()
    # El mismo PDF que el socio genera en Mi cuenta de la página web.
    pdf_bytes = _constancia.generar_de_socio(member_id, tratamiento)

    fecha_str = fecha_emision.strftime("%Y%m%d")
    asunto = "Constancia de Asociado — IPIDET"
    cuerpo = (
        f"<p>Estimado(a) {doc.get('nombres', '')} {doc.get('apellidos', '')},</p>"
        f"<p>Adjuntamos su constancia de asociado al Instituto Peruano de Investigación "
        f"y Desarrollo Tributario — IPIDET.</p>"
        f"<p>Atentamente,<br>Secretaría — IPIDET</p>"
    )

    # Siempre con copia a administración (correo de IPIDET y consejo; decisión del usuario, 2026-12-14).
    copia = catalogos.copia_constancias()
    if not copia:
        raise HTTPException(status_code=400, detail="Falta el correo de IPIDET en IPIDET y consejo: "
                                                    "la constancia siempre va con copia a ese correo.")
    try:
        await mailer.send_email(
            email_dest,
            asunto,
            cuerpo,
            attachments=[{
                "filename": f"Constancia_IPIDET_{member_id}_{fecha_str}.pdf",
                "data": pdf_bytes,
                "mime": "application/pdf",
            }],
            cc=[copia] if copia != email_dest.strip().lower() else None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Error al enviar email: {exc}")
    # Sin historial de constancias (decisión del usuario, 2026-11-29): se genera, se envía y no se guarda.

    return RedirectResponse(f"/members/{member_id}?msg=constancia_enviada", status_code=303)


# ── Cobranzas ─────────────────────────────────────────────────────────────────

@app.get("/billing/facturacion", response_class=HTMLResponse)
def facturacion(
    request: Request,
    periodo: str | None = None,
    search: str = "",
):
    periodo = _periodo(periodo)
    pendientes = pdb.get_comprobantes_pendientes(periodo, search)
    return templates.TemplateResponse(request, "facturacion.html", _ctx(request,
        pendientes=pendientes, periodo=periodo, search=search,
        total=len(pendientes),
    ))


@app.get("/billing/facturacion/empresa", response_class=HTMLResponse)
def facturacion_empresa(request: Request, periodo: str | None = None):
    periodo = _periodo(periodo)
    return templates.TemplateResponse(request, "facturacion_empresa.html",
                                      _ctx(request, periodo=periodo))


@app.get("/api/facturacion/socio-info")
def api_socio_info(member_id: str, periodo: str | None = None):
    """Devuelve el estado actual del pago de un socio para el período indicado."""
    periodo = _periodo(periodo)
    p = pdb.payments_col.find_one({"member_id": member_id, "periodo": periodo})
    if not p:
        return {"payment_id": None, "estado": "sin_registro", "empresa_pagadora": ""}
    return {
        "payment_id":      str(p["_id"]),
        "estado":          p.get("estado", ""),
        "empresa_pagadora": p.get("empresa_pagadora") or "",
    }


@app.post("/billing/facturacion/empresa/guardar")
async def guardar_factura_empresa(request: Request):
    data = await request.json()
    socios            = data.get("socios", [])   # [{member_id, payment_id}]
    num_comprobante   = data.get("num_comprobante", "").strip()
    tipo_comprobante  = data.get("tipo_comprobante", "")
    fecha_emision     = data.get("fecha_emision", "")
    monto             = _safe_float(data.get("monto"), 0)
    fecha_vencimiento = data.get("fecha_vencimiento", "")
    empresa           = data.get("empresa", "").strip()
    empresa_doc       = pdb.empresa_de(empresa_id=data.get("empresa_id") or "",
                                       campos={"nombre": 1, "razon_social": 1, "ruc": 1})
    enviar_email      = data.get("enviar_email", False)
    periodo           = data.get("periodo") or catalogos.get_periodo_actual()

    if not socios or not num_comprobante or not tipo_comprobante or not fecha_emision:
        return JSONResponse({"error": "Faltan datos obligatorios"}, status_code=422)
    if not empresa_doc:
        return JSONResponse({"error": "Elige la empresa de la lista (si no está, agrégala en Empresas)."}, status_code=422)
    empresa_id = str(empresa_doc["_id"])
    empresa = empresa or empresa_doc.get("nombre") or empresa_doc.get("razon_social") or ""

    # Resolve payment_ids first so we can build comprobante items with FKs
    resolved = []
    for s in socios:
        member_id  = s.get("member_id")
        try:
            payment_id = s.get("payment_id") or pdb.get_or_create_payment(member_id, periodo)
        except ValueError as exc:   # aún no era socio en ese período
            return JSONResponse({"error": str(exc)}, status_code=422)
        resolved.append((member_id, payment_id))

    # Create one comprobante document covering all members before marking payments
    from bson import ObjectId as _OId
    nombres_producto = {
        pid: pdb.get_nombre_producto_de_pago(
            pdb.payments_col.find_one({"_id": _OId(pid)}, {"producto_id": 1, "periodo": 1}) or {"periodo": periodo}
        )
        for _, pid in resolved
    }
    items_comp = [{"member_id": mid, "producto_nombre": nombres_producto[pid], "monto": parte,
                   "payment_id": pid, "tipo_pago": "principal", "cuota_numero": None}
                  for (mid, pid), parte in zip(resolved, tributos.repartir(monto, len(resolved)))]
    distintos = set(nombres_producto.values())
    producto_comp = distintos.pop() if len(distintos) == 1 else f"Membresías {periodo}"
    existing_comp = pdb.comprobantes_col.find_one({"numero": num_comprobante}, {"_id": 1})
    if existing_comp:
        comp_id = str(existing_comp["_id"])
    else:
        comp_id = pdb.create_comprobante(
            numero=num_comprobante, tipo=tipo_comprobante,
            fecha_emision=fecha_emision, monto_total=monto,
            producto_nombre=producto_comp, concepto=f"Membresías {periodo}",
            empresa=empresa_doc.get("razon_social") or empresa, socios=[mid for mid, _ in resolved],
            items=items_comp, ruc=empresa_doc.get("ruc") or "", empresa_id=empresa_id,
            fecha_vencimiento=fecha_vencimiento,
        )

    member_ids = []
    for member_id, payment_id in resolved:
        pdb.mark_payment_empresa(payment_id, empresa, num_comprobante, tipo_comprobante,
                                 fecha_emision, comprobante_id=comp_id, empresa_id=empresa_id)
        member_ids.append(member_id)
        if enviar_email:
            pay = pdb.get_payment_with_member(payment_id)
            if pay and pay.get("email_principal"):
                fp_pago, fp_medio = _pago_del_comprobante(comp_id)
                trato = _trato_de_socio(member_id)
                html = mailer.tpl_comprobante(
                    nombre=trato.get("saludo") or pay["nombre_completo"],
                    num_comprobante=num_comprobante,
                    tipo=tipo_comprobante,
                    periodo=periodo,
                    fecha_emision=fecha_emision,
                    fecha_pago=fp_pago, medio_pago=fp_medio, empresa=empresa,
                )
                try:
                    await mailer.send_email(
                        to=pay["email_principal"],
                        subject=f"Comprobante N° {num_comprobante} — Cuota {periodo} de {trato.get('nombre_corto') or pay['nombre_completo']} — IPIDET",
                        html_body=html,
                        cc=_copias([_correo_de_empresa(empresa, comprobante_id=comp_id)], pay["email_principal"]) or None,
                    )
                except Exception:
                    pass

    return {"ok": True, "registrados": len(socios), "comprobante_id": comp_id}


@app.post("/billing/{payment_id}/emitir-comprobante")
async def emitir_comprobante(
    payment_id: str,
    tipo: str             = Form(...),
    numero: int | None    = Form(None),
    num_comprobante: str  = Form(...),
    tipo_comprobante: str = Form(""),
    fecha_emision: str    = Form(""),
    enviar_email: str     = Form(""),
    periodo: str          = Form(""),
    search: str           = Form(""),
):
    from bson import ObjectId as _OId
    from datetime import date as _date_cls
    periodo = periodo or catalogos.get_periodo_actual()
    num = num_comprobante.strip()
    comp_id = None
    # Capture FK from existing comprobante or create a new one
    _existing = pdb.comprobantes_col.find_one({"numero": num}, {"_id": 1}) if num else None
    if _existing:
        comp_id = str(_existing["_id"])
    if num and not _existing:
        try:
            pmt = pdb.payments_col.find_one({"_id": _OId(payment_id)})
            if pmt:
                mid  = pmt.get("member_id", "")
                emp  = pmt.get("empresa_pagadora", "") or ""
                per  = pmt.get("periodo", periodo)
                monto_val, prod_name, concepto = None, pdb.get_nombre_producto_de_pago(pmt), f"Período {per}"
                if tipo == "principal":
                    monto_val = pmt.get("monto") or pmt.get("monto_total")
                elif tipo == "cuota":
                    c = next((c for c in pmt.get("cuotas", []) if c.get("numero") == numero), None)
                    if c:
                        monto_val  = c.get("monto")
                        prod_name  = c.get("producto_nombre") or pdb.get_nombre_producto_fraccionamiento()
                        concepto   = f"Cuota {numero} — Fraccionamiento {per}"
                elif tipo == "parcial":
                    pp = next((p for p in pmt.get("pagos_parciales", []) if p.get("numero") == numero), None)
                    if pp:
                        monto_val = pp.get("monto")
                        concepto  = f"Pago parcial {numero} — {per}"
                if monto_val:
                    fe = fecha_emision.strip() or _date_cls.today().isoformat()
                    cuota_num = numero if tipo == "cuota" else None
                    comp_id = pdb.create_comprobante(
                        numero=num, tipo=tipo_comprobante or "boleta",
                        fecha_emision=fe, monto_total=_safe_float(monto_val, 0),
                        producto_nombre=prod_name, concepto=concepto,
                        empresa=emp, socios=[mid] if mid else [],
                        items=[{
                            "member_id":       mid,
                            "producto_nombre": prod_name,
                            "monto":           _safe_float(monto_val, 0),
                            "payment_id":      payment_id,
                            "tipo_pago":       tipo,
                            "cuota_numero":    cuota_num,
                        }] if mid else [],
                    )
        except Exception:
            pass  # never block the billing flow
    # Mark the payment with the comprobante reference (now including FK comprobante_id)
    pdb.emitir_comprobante(payment_id, tipo, numero, num, tipo_comprobante,
                           fecha_emision, comprobante_id=comp_id)
    if enviar_email == "on":
        pay = pdb.get_payment_with_member(payment_id)
        if pay and pay.get("email_principal"):
            fp_pago, fp_medio = _pago_del_comprobante(comp_id)
            trato = _trato_de_socio(pay.get("member_id", ""))
            emp_pago = pay.get("empresa_pagadora") or ""
            html = mailer.tpl_comprobante(
                nombre=trato.get("saludo") or pay["nombre_completo"],
                num_comprobante=num,
                tipo=tipo_comprobante,
                periodo=pay.get("periodo", periodo),
                fecha_emision=fecha_emision,
                fecha_pago=fp_pago, medio_pago=fp_medio, empresa=emp_pago,
            )
            try:
                await mailer.send_email(
                    to=pay["email_principal"],
                    subject=f"Comprobante N° {num} — Cuota {pay.get('periodo', periodo)} de {trato.get('nombre_corto') or pay['nombre_completo']} — IPIDET",
                    html_body=html,
                    cc=_copias([_correo_de_empresa(emp_pago, pay.get("empresa_id") or "", comp_id)], pay["email_principal"]) or None,
                )
            except Exception:
                pass  # no bloquear el flujo si el email falla
    return RedirectResponse(f"/billing/facturacion?periodo={periodo}&search={search}", status_code=303)

_FILTROS_COBRANZA = ("search", "estado_ant", "estado", "comprobante_ant", "comprobante_emitido",
                     "empresa", "estado_socio", "estado_sig", "comprobante_sig")


def _filtros_cobranza(request: Request) -> dict:
    """Filtros de /billing desde la URL. `periodo` (enlaces de Fraccionamientos y Facturación) decide a
    qué columna va `estado`: si es el período anterior, filtra esa columna."""
    q = request.query_params
    f = {k: (q.get(k) or "").strip() for k in _FILTROS_COBRANZA}
    periodo = (q.get("periodo") or "").strip()
    if periodo and periodo == catalogos.get_periodo_anterior():
        f["estado_ant"] = f["estado_ant"] or f["estado"]
        f["estado"] = ""
    return f


@app.get("/billing", response_class=HTMLResponse)
def billing(request: Request, page: str = "1"):
    page = int(page) if page.isdigit() and int(page) > 0 else 1   # un enlace con «page=» vacío no debe dar error
    f = _filtros_cobranza(request)
    rows, total = pdb.get_payments_grouped(
        f["estado"], f["empresa"], f["search"], f["comprobante_emitido"], page,
        estado_ant=f["estado_ant"], comprobante_ant=f["comprobante_ant"], estado_socio=f["estado_socio"],
        estado_sig=f["estado_sig"], comprobante_sig=f["comprobante_sig"])
    from webapp import ingresos as _ingresos
    _pagos = [p for r in rows for p in (r.get("pago_anterior"), r.get("pago_actual"), r.get("pago_siguiente")) if p]
    _borr = pdb.borradores_de_pagos([str(p["_id"]) for p in _pagos])
    for p in _pagos:
        p["borrador"] = _borr.get(str(p["_id"]), "")
    _deps = _ingresos.de_comprobantes([str(p.get("comprobante_id")) for p in _pagos if p.get("comprobante_id")])
    for p in _pagos:
        ds = _deps.get(str(p.get("comprobante_id") or ""), [])
        p["deposito_texto"] = " · ".join(f"Op. {x['operacion']} ({x['fecha'][8:10]}/{x['fecha'][5:7]})" for x in ds)
    productos_raw = pdb.get_productos(solo_activos=True)
    productos_list = [
        {"id": str(p["_id"]), "nombre": p["nombre"], "precio": p.get("precio")}
        for p in productos_raw
    ]
    periodo_anterior = catalogos.get_periodo_anterior()
    periodo_siguiente = pdb.periodo_siguiente_con_cobros()
    conteos = pdb.get_conteos_cobranza(periodo_siguiente)
    activos = {k: v for k, v in f.items() if v}
    return templates.TemplateResponse(request, "billing.html", _ctx(request,
        payments=rows, total=total, motivos_descuento=catalogos.get_catalogo("motivos_descuento"),
        f=f, filtros_activos=len([k for k in activos if k != "search"]),
        filtros_qs=urlencode(activos),
        # compatibilidad con el resto de la plantilla
        estado=f["estado"], empresa=f["empresa"], search=f["search"],
        comprobante_emitido=f["comprobante_emitido"],
        page=page, per_page=50,
        total_pages=max(1, (total + 49) // 50),
        productos_list=productos_list,
        periodo_anterior=periodo_anterior, periodo_siguiente=periodo_siguiente,
        conteos_sig=conteos.get(periodo_siguiente, {}),
        conteos_ant=conteos.get(periodo_anterior, {}),
        conteos=conteos.get(catalogos.get_periodo_actual(), {}),
        empresas_lista=[c.get("nombre") for c in pdb.get_all_companies() if c.get("nombre")],
    ))


@app.get("/billing/export")
def billing_export(request: Request):
    """Excel con las mismas filas y filtros que la pantalla: una fila por socio, los dos períodos."""
    f = _filtros_cobranza(request)
    rows, _ = pdb.get_payments_grouped(
        f["estado"], f["empresa"], f["search"], f["comprobante_emitido"], 1, per_page=100000,
        estado_ant=f["estado_ant"], comprobante_ant=f["comprobante_ant"], estado_socio=f["estado_socio"],
        estado_sig=f["estado_sig"], comprobante_sig=f["comprobante_sig"])
    periodo_actual = catalogos.get_periodo_actual()
    periodo_siguiente = pdb.periodo_siguiente_con_cobros()
    periodo_anterior = catalogos.get_periodo_anterior(periodo_actual)
    periodo = periodo_actual

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Cobranzas {periodo_anterior}-{periodo_actual}"

    por_periodo = ["Estado", "Empresa", "Pagado por", "Fecha pago", "Medio pago", "Comprobante", "Cuotas"]
    headers = (["ID Socio", "Socio", "Estado del socio", "Centro de Trabajo", "Email"]
               + [f"{h} {periodo_anterior}" for h in por_periodo]
               + [f"{h} {periodo_actual}" for h in por_periodo]
               + ([f"{h} {periodo_siguiente}" for h in por_periodo] if periodo_siguiente else []))
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    header_font = Font(bold=True, color="FFFFFF")
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    def _celdas_pago(d: dict | None) -> list:
        if not d:
            return ["Sin registro", "", "", "", "", "", ""]
        cuotas = d.get("cuotas") or []
        pagadas = sum(1 for c in cuotas if c.get("estado") == "pagado")
        return [STATUS_ES.get(d.get("estado", ""), d.get("estado", "")), d.get("empresa_pagadora") or "",
                d.get("pagado_por") or "", d.get("fecha_pago") or "", d.get("medio_pago") or "",
                d.get("num_comprobante") or "", f"{pagadas}/{len(cuotas)} pagadas" if cuotas else ""]

    for row, r in enumerate(rows, 2):
        valores = ([r.get("member_id", ""), r.get("nombre_completo", ""), r.get("estado_socio", ""),
                    r.get("centro_trabajo", ""), r.get("email_principal", "")]
                   + _celdas_pago(r.get("pago_anterior")) + _celdas_pago(r.get("pago_actual"))
                   + (_celdas_pago(r.get("pago_siguiente")) if periodo_siguiente else []))
        for col, v in enumerate(valores, 1):
            ws.cell(row=row, column=col, value=v)

    for col in ws.columns:
        max_len = max((len(str(c.value or "")) for c in col), default=10)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 40)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f"cobranzas_{periodo_anterior}-{periodo}"
    if f["estado_ant"]:
        filename += f"_{periodo_anterior}-{f['estado_ant']}"
    if f["estado"]:
        filename += f"_{periodo}-{f['estado']}"
    filename += ".xlsx"

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/billing/generar-periodo")
async def billing_generar_periodo(
    periodo: str = Form(...),
    redirect_to: str = Form("/billing"),
):
    result = pdb.generar_cobros_periodo(periodo)
    destino = seguridad.ruta_interna(redirect_to or "/billing")
    n = result["creados"]
    aviso = _quote(f"Período {periodo}: {n} registro{'s' if n != 1 else ''} de cobranza nuevo{'s' if n != 1 else ''}")
    return RedirectResponse(f"{destino}{'&' if '?' in destino else '?'}ok={aviso}", status_code=303)


@app.post("/billing/{payment_id}/update")
async def update_payment(
    payment_id: str,
    estado: str = Form(...),
    empresa: str = Form(""),
    fecha_pago: str = Form(""),
    medio: str = Form(""),
    pagado_por: str = Form(""),
    num_comprobante: str = Form(""),
    tipo_comprobante: str = Form(""),
    fecha_emision_comprobante: str = Form(""),
    link_constancia: str = Form(""),
    banco_origen: str = Form(""),
    comprobante_emitido: str = Form(""),
    redirect_to: str = Form("/billing"),
):
    comp_emit = True if comprobante_emitido == "true" else (False if comprobante_emitido == "false" else None)
    destino = seguridad.ruta_interna(redirect_to or "/billing")
    try:
        pdb.update_payment(payment_id, estado, empresa or None, fecha_pago or None,
                           medio or None, pagado_por or None, num_comprobante or None,
                           tipo_comprobante or None, link_constancia or None,
                           banco_origen or None, comp_emit,
                           fecha_emision_comprobante or None)
    except ValueError as e:
        return RedirectResponse(f"{destino}{'&' if '?' in destino else '?'}{urlencode({'error': str(e)})}", status_code=303)
    return RedirectResponse(destino, status_code=303)


@app.post("/billing/{payment_id}/cuotas/objetivo")
async def set_cuota_objetivo(
    payment_id: str,
    monto_objetivo: float = Form(...),
    redirect_to: str = Form("/billing"),
):
    pdb.set_monto_objetivo(payment_id, monto_objetivo)
    return RedirectResponse(seguridad.ruta_interna(redirect_to), status_code=303)


@app.post("/billing/{payment_id}/cuotas/add")
async def add_cuota(
    payment_id: str,
    monto: float = Form(...),
    fecha_venc: str = Form(""),
    producto_nombre: str = Form(""),
    redirect_to: str = Form("/billing"),
):
    from webapp import fraccionamiento as _fr
    destino = seguridad.ruta_interna(redirect_to or "/billing")
    try:
        pdb.add_cuota(payment_id, monto, fecha_venc or None,
                      producto_nombre=producto_nombre.strip() or None)
    except _fr.Invalido as e:
        return RedirectResponse(destino + ("&" if "?" in destino else "?") + f"error={_quote(str(e))}", status_code=303)
    return RedirectResponse(destino, status_code=303)


@app.post("/billing/{payment_id}/cuotas/{numero}/update")
async def update_cuota(
    payment_id: str,
    numero: int,
    estado: str = Form(...),
    fecha_pago: str = Form(""),
    medio: str = Form(""),
    num_comprobante: str = Form(""),
    tipo_comprobante: str = Form(""),
    link_constancia: str = Form(""),
    banco_origen: str = Form(""),
    monto: str = Form(""),
    fecha_venc: str = Form(""),
    comprobante_id: str = Form(""),
    redirect_to: str = Form("/billing"),
):
    monto_f = _safe_float(monto) if monto.strip() else None
    pdb.update_cuota(payment_id, numero, estado, fecha_pago,
                     medio or None, num_comprobante or None,
                     tipo_comprobante or None, link_constancia or None,
                     banco_origen or None, monto_f, fecha_venc or None,
                     comprobante_id=comprobante_id or None)
    return RedirectResponse(seguridad.ruta_interna(redirect_to), status_code=303)


@app.post("/billing/{payment_id}/cuotas/{numero}/delete")
async def delete_cuota(
    payment_id: str,
    numero: int,
    redirect_to: str = Form("/billing"),
):
    destino = seguridad.ruta_interna(redirect_to)
    try:
        pdb.delete_cuota(payment_id, numero)
    except ValueError as e:
        return RedirectResponse(f"{destino}{'&' if '?' in destino else '?'}{urlencode({'error': str(e)})}", status_code=303)
    return RedirectResponse(destino, status_code=303)


# ── Billing — JSON API para modal ────────────────────────────────────────────

def _enviado(data: dict, clave: str):
    """Valor de un campo que la pantalla SÍ mandó ("" = vaciarlo) o None si no lo mandó (no se toca)."""
    return (data.get(clave) or "") if clave in data else None


def _soltar_numero(data: dict, tipo: str, payment_id: str, numero: int | None, antes: dict) -> str:
    """Al borrar o cambiar a mano el N.º de comprobante: si su comprobante salda este pago (FK), se corrige allá y aquí
    se rechaza; si no, el vínculo se va con el número. Devuelve el error o ""."""
    if "num_comprobante" not in data or (data.get("num_comprobante") or "") == (antes.get("num_comprobante") or ""):
        return ""
    if data.get("comprobante_id"):      # eligió otro comprobante con el buscador
        return ""
    c = pdb.comprobante_vigente_de(payment_id, tipo, numero, antes.get("comprobante_id") or "")
    if c and c.get("numero") and c["numero"] == antes.get("num_comprobante"):
        return (f"Este pago está en el comprobante {c['numero']}. Para quitarlo o cambiarlo, edita o anula ese comprobante "
                "en Comprobantes: aquí se actualiza solo.")
    data["comprobante_id"] = ""
    return ""


@app.post("/api/billing/{payment_id}/update")
async def api_billing_update(payment_id: str, request: Request):
    """La pantalla manda solo lo que la persona cambió: lo demás queda como esté ahora en la base (R17)."""
    data = await request.json()
    actual = pdb.payments_col.find_one({"_id": _oid(payment_id)},
                                       {"estado": 1, "num_comprobante": 1, "comprobante_id": 1, "member_id": 1})
    if not actual:
        return JSONResponse({"ok": False, "error": "Ese pago ya no existe."}, status_code=404)
    data["estado"] = data.get("estado") or actual.get("estado") or "debe"
    error = _soltar_numero(data, "principal", payment_id, None, actual)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=409)
    comp_emit = data.get("comprobante_emitido")
    if isinstance(comp_emit, str):
        comp_emit = comp_emit == "true"
    if data.get("estado") == catalogos.ESTADO_NO_APLICA_RETIRADO:
        return JSONResponse({"ok": False, "error": "«N/A» ya no existe: si aún no era socio ese año, pon su «Primera cuota» "
                                                   "en la ficha del socio."}, status_code=400)
    if data.get("estado", "debe") not in catalogos.ESTADOS_PAGO and data.get("estado") not in catalogos.ESTADOS_PAGO_RETIRADOS:
        return JSONResponse({"ok": False, "error": f"Estado de pago desconocido: «{data.get('estado')}»."}, status_code=400)
    pdb.update_payment(
        payment_id,
        estado                    = data.get("estado", "debe"),
        empresa                   = _enviado(data, "empresa"),
        empresa_id                = data.get("empresa_id") or None,
        fecha_pago                = _enviado(data, "fecha_pago"),
        medio                     = _enviado(data, "medio"),
        pagado_por                = None,
        num_comprobante           = _enviado(data, "num_comprobante"),
        tipo_comprobante          = _enviado(data, "tipo_comprobante"),
        link_constancia           = _enviado(data, "link_constancia"),
        banco_origen              = _enviado(data, "banco_origen"),
        comprobante_emitido       = comp_emit,
        fecha_emision_comprobante = _enviado(data, "fecha_emision_comprobante"),
        comprobante_id            = _enviado(data, "comprobante_id"),
        operacion                 = _enviado(data, "operacion"),
    )
    return JSONResponse({"ok": True})


@app.post("/api/billing/{payment_id}/descuento")
async def api_billing_descuento(payment_id: str, request: Request):
    """Registra, confirma o quita el descuento de un pago. No cambia su estado (R3)."""
    if not _puede_billing(request):
        return JSONResponse({"error": "Necesitas el permiso de Cobranzas."}, status_code=403)
    data = await request.json()
    if not pdb.ObjectId.is_valid(payment_id):
        return JSONResponse({"error": "Pago no válido."}, status_code=400)
    if data.get("accion") == "quitar":
        pdb.quitar_descuento_pago(payment_id)
        return JSONResponse({"ok": True})
    error = pdb.set_descuento_pago(payment_id, data.get("monto"), data.get("motivo") or "",
                                   data.get("nota") or "", _usuario(request))
    if error:
        return JSONResponse({"error": error}, status_code=400)
    return JSONResponse({"ok": True})


def _puede_billing(request: Request) -> bool:
    return auth.nivel(request.session.get("user_email"), "billing") == "editar"


@app.post("/api/facturacion/consulta")
def api_consulta_documento(request: Request, datos: dict = Body(...)):
    """RUC o DNI → datos para el comprobante (webapp/consulta_documento.py). Solo propone, no guarda en Empresas ni en
    socios. Es POST para que el DNI no quede en direcciones ni registros."""
    from webapp import consulta_documento
    return consulta_documento.desde_el_panel(datos.get("numero"), request.session.get("user_email"))


@app.get("/api/facturacion/por-facturar")
def api_por_facturar(member_id: str = "", excluir: str = ""):
    """Lo que debe un socio y lo que pagó sin comprobante, listo para agregarlo al comprobante con un toque (solo lee)."""
    from webapp import por_facturar
    return por_facturar.de_socio(member_id.strip()[:30], excluir.strip()[:24])


@app.get("/api/facturacion/precio-socio")
def api_precio_socio(member_id: str = "", producto_id: str = ""):
    """Precio del producto y descuento ya registrado en el pago de ese socio (para el constructor de comprobantes)."""
    from bson import ObjectId as _OId
    if not member_id or not _OId.is_valid(producto_id or ""):
        return {"precio": 0, "descuento": 0, "motivo": "", "a_cobrar": 0}
    prod = pdb.productos_col.find_one({"_id": _OId(producto_id)}, {"precio": 1, "periodo": 1, "tipo": 1}) or {}
    precio = float(prod.get("precio") or 0)
    pago = None
    if prod.get("periodo") and prod.get("tipo") in tributos.TIPOS_QUE_SALDAN_CUOTA:
        pago = pdb.payments_col.find_one({"member_id": member_id, "periodo": prod["periodo"]},
                                         {"descuento": 1, "producto_id": 1})
    dsc = (pago or {}).get("descuento") or {}
    monto_dsc = float(dsc.get("monto") or 0) if dsc.get("origen") != "comprobante" or dsc.get("confirmado") else 0
    return {"precio": precio, "descuento": monto_dsc, "motivo": dsc.get("motivo") or "",
            "a_cobrar": round(max(0.0, precio - monto_dsc), 2) if precio else 0}


@app.post("/api/billing/{payment_id}/crear-precomprobante")
async def api_billing_crear_precomprobante(payment_id: str):
    from bson import ObjectId as _ObjId
    pay = pdb.payments_col.find_one({"_id": _ObjId(payment_id)})
    if not pay:
        return JSONResponse({"error": "Pago no encontrado"}, status_code=404)
    if pay.get("comprobante_id"):
        return JSONResponse({"error": "Este pago ya tiene un comprobante vinculado"}, status_code=400)

    member_id = pay.get("member_id", "")
    member = pdb.members_col.find_one({"member_id": member_id}, {"nombres": 1, "apellidos": 1, "dni": 1}) or {}
    nombre = f"{member.get('apellidos','').strip()} {member.get('nombres','').strip()}".strip() or member_id
    dni = member.get("dni") or ""

    producto_id = pay.get("producto_id") or ""
    producto_nombre = ""
    if producto_id:
        try:
            prod = pdb.productos_col.find_one({"_id": _ObjId(producto_id)}, {"nombre": 1})
            if prod:
                producto_nombre = prod.get("nombre", "")
        except Exception:
            pass

    item = {
        "member_id":      member_id,
        "producto_nombre": producto_nombre or f"Cuota {pay.get('periodo','')}",
        "monto":          0,
        "payment_id":     payment_id,
        "tipo_pago":      "principal",
    }

    comp_id = pdb.create_comprobante(
        numero              = "",
        tipo                = "boleta",
        fecha_emision       = "",
        monto_total         = 0,
        producto_nombre     = item["producto_nombre"],
        concepto            = "",
        empresa             = pay.get("empresa_pagadora") or "",
        socios              = [member_id],
        items               = [item],
        estado              = "pre_registrado",
        destinatario_id     = member_id,
        destinatario_nombre = nombre,
        destinatario_dni    = dni,
    )
    pdb.payments_col.update_one(
        {"_id": _ObjId(payment_id)},
        {"$set": {"comprobante_id": comp_id}},
    )
    return JSONResponse({"ok": True, "comprobante_id": comp_id})


@app.post("/api/billing/{payment_id}/cuotas/objetivo")
async def api_billing_cuotas_objetivo(payment_id: str, request: Request):
    data = await request.json()
    pdb.set_monto_objetivo(payment_id, _safe_float(data.get("monto_objetivo"), 0))
    return JSONResponse({"ok": True})


@app.post("/api/billing/{payment_id}/cuotas/add")
async def api_billing_cuotas_add(payment_id: str, request: Request):
    data = await request.json()
    monto = _safe_float(data.get("monto"), 0)
    if not monto or monto <= 0:
        return JSONResponse({"error": "monto inválido"}, status_code=422)
    from webapp import fraccionamiento as _fr
    try:
        cuota = pdb.add_cuota(payment_id, monto, data.get("fecha_venc") or None,
                              producto_nombre=data.get("producto_nombre") or None)
    except _fr.Invalido as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    return JSONResponse({"ok": True, "cuota": cuota})


@app.post("/api/billing/{payment_id}/cuotas/{numero}/update")
async def api_billing_cuota_update(payment_id: str, numero: int, request: Request):
    data = await request.json()
    monto_raw = data.get("monto")
    monto_f = _safe_float(monto_raw) if monto_raw is not None else None
    pago = pdb.payments_col.find_one({"_id": _oid(payment_id)}, {"cuotas": 1}) or {}
    antes = next((c for c in pago.get("cuotas") or [] if c.get("numero") == numero), None)
    if not antes:
        return JSONResponse({"ok": False, "error": "Esa cuota ya no existe: recarga la página."}, status_code=404)
    error = _soltar_numero(data, "cuota", payment_id, numero, antes)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=409)
    pdb.update_cuota(
        payment_id, numero,
        estado           = data.get("estado") or antes.get("estado") or "pendiente",
        fecha_pago       = _enviado(data, "fecha_pago"),
        medio_pago       = _enviado(data, "medio"),
        num_comprobante  = _enviado(data, "num_comprobante"),
        tipo_comprobante = _enviado(data, "tipo_comprobante"),
        link_constancia  = _enviado(data, "link_constancia"),
        banco_origen     = _enviado(data, "banco_origen"),
        monto            = monto_f,
        fecha_venc       = _enviado(data, "fecha_venc"),
        comprobante_id   = _enviado(data, "comprobante_id"),
        operacion        = _enviado(data, "operacion"),
    )
    pago = pdb.payments_col.find_one({"_id": _oid(payment_id)}, {"estado": 1}) or {}
    return JSONResponse({"ok": True, "estado": pago.get("estado")})   # al cobrarse la última pasa solo a «pagado»


@app.post("/api/billing/{payment_id}/cuotas/{numero}/delete")
async def api_billing_cuota_delete(payment_id: str, numero: int):
    try:
        pdb.delete_cuota(payment_id, numero)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
    pago = pdb.payments_col.find_one({"_id": _oid(payment_id)}, {"estado": 1, "cuotas": 1}) or {}
    return JSONResponse({"ok": True, "estado": pago.get("estado"), "cuotas": pago.get("cuotas") or []})   # pueden renumerarse


def _estado_de_pago(payment_id: str) -> str:
    return (pdb.payments_col.find_one({"_id": _oid(payment_id)}, {"estado": 1}) or {}).get("estado") or ""


@app.post("/api/billing/{payment_id}/parciales/init")
async def api_billing_parciales_init(payment_id: str, request: Request):
    data = await request.json()
    monto_total = _safe_float(data.get("monto_total"), 0)
    if not monto_total or monto_total <= 0:
        return JSONResponse({"error": "monto_total inválido"}, status_code=422)
    pdb.set_monto_total(payment_id, monto_total)
    return JSONResponse({"ok": True, "estado": _estado_de_pago(payment_id)})


@app.post("/api/billing/{payment_id}/parciales/add")
async def api_billing_parciales_add(payment_id: str, request: Request):
    data = await request.json()
    monto = _safe_float(data.get("monto"), 0)
    if not monto or monto <= 0:
        return JSONResponse({"error": "monto inválido"}, status_code=422)
    parcial = pdb.add_pago_parcial(
        payment_id, monto,
        fecha_pago       = data.get("fecha_pago") or None,
        medio            = data.get("medio") or None,
        num_comprobante  = data.get("num_comprobante") or None,
        tipo_comprobante = data.get("tipo_comprobante") or None,
        link_constancia  = data.get("link_constancia") or None,
        banco_origen     = data.get("banco_origen") or None,
        comprobante_id   = data.get("comprobante_id") or None,
        operacion        = data.get("operacion") or None,
    )
    return JSONResponse({"ok": True, "parcial": parcial, "estado": _estado_de_pago(payment_id)})


@app.post("/api/billing/{payment_id}/parciales/{numero}/update")
async def api_billing_parcial_update(payment_id: str, numero: int, request: Request):
    data = await request.json()
    monto_raw = data.get("monto")
    pago = pdb.payments_col.find_one({"_id": _oid(payment_id)}, {"pagos_parciales": 1}) or {}
    antes = next((x for x in pago.get("pagos_parciales") or [] if x.get("numero") == numero), None)
    if not antes:
        return JSONResponse({"ok": False, "error": "Ese pago parcial ya no existe: recarga la página."}, status_code=404)
    error = _soltar_numero(data, "parcial", payment_id, numero, antes)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=409)
    pdb.update_pago_parcial(
        payment_id, numero,
        monto            = _safe_float(monto_raw) if monto_raw is not None else None,
        fecha_pago       = _enviado(data, "fecha_pago"),
        medio            = _enviado(data, "medio"),
        num_comprobante  = _enviado(data, "num_comprobante"),
        tipo_comprobante = _enviado(data, "tipo_comprobante"),
        link_constancia  = _enviado(data, "link_constancia"),
        banco_origen     = _enviado(data, "banco_origen"),
        comprobante_id   = _enviado(data, "comprobante_id"),
        operacion        = _enviado(data, "operacion"),
    )
    return JSONResponse({"ok": True, "estado": _estado_de_pago(payment_id)})


@app.post("/api/billing/{payment_id}/parciales/{numero}/delete")
async def api_billing_parcial_delete(payment_id: str, numero: int):
    try:
        pdb.delete_pago_parcial(payment_id, numero)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
    return JSONResponse({"ok": True, "estado": _estado_de_pago(payment_id)})


# ── Marketing ─────────────────────────────────────────────────────────────────

@app.get("/marketing", response_class=HTMLResponse)
def marketing(
    request: Request,
    titulo: str = "",
    ubicacion: str = "",
    estado_pago: str = "",
    empresa: str = "",
    periodo: str | None = None,
):
    periodo = _periodo(periodo)
    stats = pdb.get_marketing_stats(periodo)
    emails = pdb.get_marketing_emails(titulo, ubicacion, estado_pago, empresa, periodo)
    titulos = sorted(set(t for t in pdb.members_col.distinct("titulo") if t))
    ubicaciones = sorted(set(u for u in pdb.members_col.distinct("ubicacion") if u))
    return templates.TemplateResponse(request, "marketing.html", _ctx(request,
        stats=stats, emails=emails,
        titulos=titulos, ubicaciones=ubicaciones,
        titulo=titulo, ubicacion=ubicacion,
        estado_pago=estado_pago, empresa=empresa, periodo=periodo,
    ))


@app.get("/marketing/export")
def marketing_export(
    titulo: str = "",
    ubicacion: str = "",
    estado_pago: str = "",
    empresa: str = "",
    periodo: str | None = None,
):
    periodo = _periodo(periodo)
    emails = pdb.get_marketing_emails(titulo, ubicacion, estado_pago, empresa, periodo)
    buf = io.StringIO()
    buf.write("Nombre,Email Principal,Email Secundario,Título,Ubicación,Centro de Trabajo,Estado Pago\n")
    for r in emails:
        nombre   = r["nombre"].replace('"', '""')
        email    = r["email"].replace('"', '""')
        email2   = r.get("email_secundario", "").replace('"', '""')
        tit      = r["titulo"].replace('"', '""')
        ubic     = r["ubicacion"].replace('"', '""')
        ct       = r["centro_trabajo"].replace('"', '""')
        ep       = r["estado_pago"].replace('"', '""')
        buf.write(f'"{nombre}","{email}","{email2}","{tit}","{ubic}","{ct}","{ep}"\n')
    csv_bytes = buf.getvalue().encode("utf-8-sig")
    return StreamingResponse(
        io.BytesIO(csv_bytes),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=marketing_{periodo}.csv"},
    )


# ── Fraccionamientos ─────────────────────────────────────────────────────────

@app.get("/api/fraccionamientos/recordatorios")
def api_recordatorios_preview(request: Request):
    """Lo que se podría recordar hoy, con cada correo tal como saldría. No envía nada (ver fraccionamiento.py)."""
    from webapp import fraccionamiento as _fr
    return _fr.propuestas_recordatorio()


@app.post("/fraccionamientos/enviar-recordatorios")
async def enviar_recordatorios(request: Request):
    """Envía solo los recordatorios que el equipo marcó y aprobó (JSON `{payment_ids: [...]}`)."""
    from webapp import fraccionamiento as _fr
    data = await request.json()
    ids = [str(x) for x in data.get("payment_ids") or []][:200]
    if not ids:
        return {"ok": False, "error": "Elige al menos un recordatorio."}
    res = await _fr.enviar_recordatorios(ids, request.session.get("user_email", ""))
    return {"ok": True, "enviados": sum(1 for r in res if r["ok"]), "total": len(res), "results": res}


@app.get("/fraccionamientos", response_class=HTMLResponse)
def fraccionamientos(
    request: Request,
    periodo: str = "",
    alerta: str = "",
    search: str = "",
    page: int = 1,
):
    from datetime import date as _date_cls
    miembros, total, stats = pdb.get_fraccionamientos_agrupados(
        search=search, alerta=alerta, periodo=periodo, page=page, per_page=50
    )
    productos_raw = pdb.get_productos(solo_activos=True)
    productos_list = [
        {"id": str(p["_id"]), "nombre": p["nombre"], "precio": p.get("precio")}
        for p in productos_raw
    ]
    from webapp import fraccionamiento as _fr
    return templates.TemplateResponse(request, "fraccionamientos.html", _ctx(request,
        miembros=miembros, total=total, stats=stats, tablero=_fr.tablero(), reglas_fracc=_fr.reglas(),
        avisos_hoy=len(_fr.propuestas_recordatorio()),
        periodo=periodo, alerta=alerta, search=search,
        page=page, per_page=50,
        total_pages=max(1, (total + 49) // 50),
        today=_date_cls.today().isoformat(),
        productos_list=productos_list,
    ))


@app.post("/fraccionamientos/recordatorios-config")
async def fraccionamiento_recordatorios_config(request: Request):
    """Cuántos días antes del vencimiento se proponen recordatorios. Nunca se envían solos."""
    from webapp import fraccionamiento as _fr
    data = await request.json()
    try:
        r = _fr.guardar_reglas({"dias_antes": data.get("dias_antes")})
    except _fr.Invalido as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "dias_antes": r["dias_antes"]}


@app.post("/fraccionamientos/nuevo")
async def fraccionamiento_nuevo(
    request: Request,
    member_id: str = Form(...),
    periodo: str = Form(...),
    empresa: str = Form(""),
    monto_objetivo: str = Form(""),
    monto_cuota: str = Form(""),
    num_cuotas: int = Form(0),
    fecha_primera: str = Form(""),
    frecuencia_meses: int = Form(1),
):
    _ = request  # noqa: used for auth middleware
    member_id = member_id.strip()
    periodo = periodo.strip()
    if not member_id or not periodo:
        return RedirectResponse(f"/fraccionamientos?periodo={periodo}", status_code=303)
    try:
        payment_id = pdb.get_or_create_payment(member_id, periodo)
    except ValueError as exc:   # aún no era socio en ese período
        return RedirectResponse(f"/fraccionamientos?error={_quote(str(exc))}", status_code=303)
    # Plan con total fijo: lo que vale el pago, en 2 o 3 cuotas iguales; solo Lima (webapp/fraccionamiento.py)
    from webapp import fraccionamiento as _fr
    try:
        _fr.crear_plan(payment_id, num_cuotas, fecha_primera.strip(), _usuario(request),
                       frecuencia_meses=frecuencia_meses, empresa=empresa.strip())
    except _fr.Invalido as e:
        return RedirectResponse(f"/fraccionamientos?periodo={periodo}&search={member_id}&error={_quote(str(e))}", status_code=303)
    return RedirectResponse(
        f"/fraccionamientos?periodo={periodo}&search={member_id}&ok={_quote('Fraccionamiento creado.')}",
        status_code=303,
    )


@app.post("/fraccionamientos/{payment_id}/cuotas/generar")
async def frac_generar_calendario(
    payment_id: str,
    monto_cuota: float = Form(...),
    num_cuotas: int = Form(...),
    fecha_primera: str = Form(""),
    frecuencia_meses: int = Form(1),
    redirect_to: str = Form("/fraccionamientos"),
):
    from webapp import fraccionamiento as _fr
    destino = seguridad.ruta_interna(redirect_to or "/fraccionamientos")
    try:
        _fr.crear_plan(payment_id, num_cuotas, fecha_primera.strip(), frecuencia_meses=frecuencia_meses)
    except _fr.Invalido as e:
        return RedirectResponse(destino + ("&" if "?" in destino else "?") + f"error={_quote(str(e))}", status_code=303)
    return RedirectResponse(destino, status_code=303)


@app.post("/fraccionamientos/{payment_id}/cuotas/{cuota_n}/cobrar")
async def frac_cobrar_cuota(payment_id: str, cuota_n: int, request: Request):
    """Registra el cobro de una cuota (fecha, medio, N.º de operación) y deja el borrador de SU comprobante para
    emitirlo por la plataforma: un comprobante por cada cuota (decisión del usuario, 2026-12-20)."""
    data = await request.json()
    pmt = pdb.payments_col.find_one({"_id": _oid(payment_id)})
    cuota = next((c for c in (pmt or {}).get("cuotas") or [] if c.get("numero") == cuota_n), None)
    if not cuota:
        return JSONResponse({"ok": False, "error": "Esa cuota ya no existe."}, status_code=404)
    fecha = str(data.get("fecha_pago") or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha):
        return JSONResponse({"ok": False, "error": "Escribe la fecha en que se recibió el pago."}, status_code=422)
    medio = str(data.get("medio_pago") or "").strip()[:60]
    if not medio:
        return JSONResponse({"ok": False, "error": "Elige el medio de pago."}, status_code=422)
    operacion = str(data.get("operacion") or "").strip()[:40]
    from webapp import ingresos as _ing
    if operacion and not _ing.operacion_valida(operacion):
        return JSONResponse({"ok": False, "error": "El N.º de operación debe tener sus números, como sale en el banco."},
                            status_code=422)
    pdb.update_cuota(payment_id, cuota_n, estado="pagado", fecha_pago=fecha, medio_pago=medio, operacion=operacion)
    comp_id = cuota.get("comprobante_id") or ""
    if not comp_id and not [c for c in pdb.pagos_ya_facturados([{"payment_id": payment_id, "tipo_pago": "cuota",
                                                                   "cuota_numero": cuota_n}])]:
        comp_id = _borrador_de_cuota(pmt, cuota, fecha, medio)
    pmt = pdb.payments_col.find_one({"_id": pmt["_id"]}, {"estado": 1})
    return {"ok": True, "comprobante_id": comp_id, "pagado": (pmt or {}).get("estado") == "pagado",
            "ir": f"/comprobantes?emitir={comp_id}" if comp_id else ""}


def _borrador_de_cuota(pmt: dict, cuota: dict, fecha_pago: str, medio: str) -> str:
    """Borrador (plataforma) del comprobante de una cuota: boleta al socio, o factura si la paga su empresa."""
    mid = pmt.get("member_id") or ""
    socio = pdb.members_col.find_one({"member_id": mid}, {"dni": 1, "nombres": 1, "apellidos": 1}) or {}
    n_total = len(pmt.get("cuotas") or [])
    producto = pdb.get_nombre_producto_de_pago(pmt) or "Cuota anual"
    if str(pmt.get("periodo") or "") not in producto:
        producto += f" {pmt.get('periodo')}"
    descripcion = f"{producto} — cuota {cuota['numero']} de {n_total}"
    empresa = pdb.companies_col.find_one({"_id": _oid(pmt["empresa_id"])}) if pmt.get("empresa_id") else None
    factura = bool(empresa and (empresa.get("ruc") or "").strip())
    item = {"member_id": mid, "producto_nombre": descripcion, "monto": float(cuota.get("monto") or 0),
            "payment_id": str(pmt["_id"]), "tipo_pago": "cuota", "cuota_numero": cuota["numero"]}
    return pdb.create_comprobante(
        numero="", tipo="factura" if factura else "boleta", fecha_emision="", monto_total=item["monto"],
        producto_nombre=descripcion, concepto=descripcion,
        empresa=(empresa.get("razon_social") or empresa.get("nombre") or "") if factura else "",
        socios=[mid] if mid else [], items=[item], ruc=(empresa.get("ruc") or "") if factura else "",
        estado="pre_registrado", destinatario_id="" if factura else mid,
        destinatario_nombre="" if factura else f"{socio.get('apellidos', '')} {socio.get('nombres', '')}".strip(),
        destinatario_dni="" if factura else (socio.get("dni") or ""),
        medio_pago=medio, fecha_pago=fecha_pago, origen_emision="plataforma")


@app.post("/fraccionamientos/{payment_id}/cuotas/{cuota_n}/emitir-comprobante")
async def frac_emitir_comprobante(
    payment_id: str,
    cuota_n: int,
    tipo: str = Form(...),
    numero: str = Form(...),
    fecha_emision: str = Form(""),
    redirect_to: str = Form("/fraccionamientos"),
):
    from datetime import date as _date_cls
    pmt = pdb.payments_col.find_one({"_id": _oid(payment_id)})
    if not pmt:
        return RedirectResponse(seguridad.ruta_interna(redirect_to), status_code=303)
    cuota = next((c for c in pmt.get("cuotas", []) if c["numero"] == cuota_n), None)
    if not cuota:
        return RedirectResponse(seguridad.ruta_interna(redirect_to), status_code=303)
    fecha = fecha_emision.strip() or _date_cls.today().isoformat()
    periodo = pmt.get("periodo", "")
    prod_name = cuota.get("producto_nombre") or pdb.get_nombre_producto_fraccionamiento()
    mid = pmt.get("member_id", "")
    monto_val = float(cuota.get("monto", 0))
    emp = pmt.get("empresa_pagadora", "") or ""
    comp_id = pdb.create_comprobante(
        numero=numero.strip(),
        tipo=tipo,
        fecha_emision=fecha,
        monto_total=monto_val,
        producto_nombre=prod_name,
        concepto=f"Cuota {cuota_n} — Fraccionamiento {periodo}",
        empresa=emp,
        socios=[mid] if mid else [],
        items=[{
            "member_id":       mid,
            "producto_nombre": prod_name,
            "monto":           monto_val,
            "payment_id":      payment_id,
            "tipo_pago":       "cuota",
            "cuota_numero":    cuota_n,
        }] if mid else [],
    )
    # Preserve existing fecha_pago — only fall back to emission date if unset
    existing_fp = cuota.get("fecha_pago") or None
    pdb.update_cuota(payment_id, cuota_n, estado="pagado",
                     num_comprobante=numero.strip(), tipo_comprobante=tipo,
                     fecha_pago=existing_fp, comprobante_id=comp_id)
    return RedirectResponse(seguridad.ruta_interna(redirect_to), status_code=303)


# ── FAQs ──────────────────────────────────────────────────────────────────────

@app.get("/faqs", response_class=HTMLResponse)
def faqs_list(request: Request):
    """Las FAQs (se filtran en la página) y las propuestas del agente por revisar."""
    from webapp import agente_aprendizaje, agente_saber
    faqs = pdb.get_faqs()
    propuestas = agente_aprendizaje.pendientes()
    valores = agente_saber.marcadores()
    for f in faqs:
        f["vista"], f["sin_dato"] = agente_saber.rellenar(f.get("answer"), valores)
    hace_poco = (datetime.now(timezone.utc) - _timedelta(days=14)).strftime("%Y-%m-%dT%H:%M")   # get_faqs trae las fechas en texto
    mejoradas = [f for f in faqs if f.get("mejora_agente") and f["mejora_agente"]["fecha"] > hace_poco]
    eventos_agente = list(pdb.eventos_col.find({"usar_en_agente": True, "estado": {"$ne": "cancelado"}},
                                               {"titulo": 1, "fecha": 1}).sort("fecha", 1))
    return templates.TemplateResponse(request, "faqs.html", _ctx(request,
        faqs=faqs, propuestas=propuestas, mejoradas=mejoradas, categories=sorted({f["category"] for f in faqs if f.get("category")}),
        tipos_propuesta=agente_aprendizaje.TIPOS, eventos_agente=eventos_agente, estado=agente_db.get_estado(),
        marcadores=[{"clave": k, "que": q, "valor": valores.get(k) or ""} for k, q in agente_saber.MARCADORES.items()],
        agente_cfg=catalogos.get_agente_config(),
    ))


@app.post("/faqs/propuestas/buscar")
async def faqs_buscar_propuestas(request: Request):
    """Lee ahora las respuestas nuevas del equipo (una llamada a Claude, menos de un centavo)."""
    from webapp import agente_aprendizaje, agente_ia
    try:
        r = await _en_hilo(agente_aprendizaje.aprender)
    except agente_ia.AgenteIAError as e:
        return RedirectResponse("/faqs?" + urlencode({"error": str(e)}), status_code=303)
    texto = ("No hay respuestas nuevas del equipo por leer" if not r["leidas"] else
             f"Se leyeron {r['leidas']} respuestas: {r['mejoradas']} FAQ{'s' if r['mejoradas'] != 1 else ''} mejorada{'s' if r['mejoradas'] != 1 else ''} "
             f"y {r['propuestas'] or 'ninguna'} propuesta{'s' if r['propuestas'] != 1 else ''} por revisar")
    catalogos.invalidar()
    return RedirectResponse("/faqs?" + urlencode({"ok": texto}), status_code=303)


@app.post("/faqs/propuestas/{propuesta_id}")
async def faqs_resolver_propuesta(request: Request, propuesta_id: str, accion: str = Form("aprobar"), volver: str = Form(""),
                                  question: str = Form(""), answer: str = Form(""), category: str = Form(""),
                                  autorizada: str = Form("")):
    from webapp import agente_aprendizaje
    if accion == "descartar":
        agente_aprendizaje.descartar(propuesta_id, _usuario(request))
        catalogos.invalidar()
        return RedirectResponse(("/inbox?" if volver == "inbox" else "/faqs?") + urlencode({"ok": "Propuesta descartada"}), status_code=303)
    try:
        faq_id = agente_aprendizaje.aprobar(propuesta_id, question, answer, category, autorizada == "1", _usuario(request))
    except ValueError as e:
        return RedirectResponse(("/inbox?" if volver == "inbox" else "/faqs?") + urlencode({"error": str(e)}), status_code=303)
    catalogos.invalidar()
    ok = "FAQ guardada"
    if agente_aprendizaje.esperan_respuesta(propuesta_id):
        agente_correo.destrabar_en_segundo_plano(propuesta_id, _usuario(request))
        ok += ". Se rehacen los borradores que la esperaban; tarda unos segundos por correo"
    if volver == "inbox":
        return RedirectResponse("/inbox?" + urlencode({"ok": ok}), status_code=303)
    return RedirectResponse("/faqs?" + urlencode({"ok": ok}) + f"#faq-{faq_id}", status_code=303)


@app.post("/faqs/add")
async def add_faq(
    question: str = Form(...),
    answer: str = Form(...),
    category: str = Form(...),
    autorizada: str = Form(""),
):
    pdb.save_faq(question.strip(), answer.strip(), category.strip(), autorizada == "1")
    return RedirectResponse("/faqs?ok=FAQ agregada", status_code=303)


@app.post("/faqs/{faq_id}/update")
async def update_faq(request: Request, faq_id: str, question: str = Form(...), answer: str = Form(...),
                     category: str = Form(...), autorizada: str = Form("")):
    pdb.update_faq(faq_id, question.strip(), answer.strip(), category.strip(), autorizada == "1", _usuario(request), "Editada a mano")
    return RedirectResponse(f"/faqs?ok=FAQ guardada#faq-{faq_id}", status_code=303)


@app.post("/faqs/{faq_id}/deshacer")
async def deshacer_faq(faq_id: str):
    if not re.fullmatch(r"[0-9a-f]{24}", faq_id) or not pdb.deshacer_faq(faq_id):
        return RedirectResponse("/faqs?" + urlencode({"error": "Esa FAQ no tiene una versión anterior."}), status_code=303)
    return RedirectResponse("/faqs?" + urlencode({"ok": "La FAQ volvió a su texto anterior"}) + f"#faq-{faq_id}", status_code=303)


@app.post("/faqs/{faq_id}/autorizar")
async def autorizar_faq(faq_id: str, autorizada: str = Form("")):
    pdb.set_faq_autorizada(faq_id, autorizada == "1")
    mensaje = "La FAQ puede responderse sola" if autorizada == "1" else "La FAQ solo se usará en borradores"
    return RedirectResponse(f"/faqs?ok={mensaje}#faq-{faq_id}", status_code=303)


@app.post("/faqs/probar")
async def probar_faq(request: Request):
    """Simula un correo con el agente: no guarda ni envía nada. Cuesta lo mismo que analizar un correo."""
    from webapp import agente_correo, agente_ia
    datos = await request.json()
    texto = (datos.get("texto") or "").strip()
    if not texto:
        return JSONResponse({"ok": False, "error": "Escribe el correo de prueba."}, status_code=400)
    try:
        resultado = await asyncio.get_running_loop().run_in_executor(
            None, lambda: agente_correo.probar(texto[:6000], (datos.get("asunto") or "").strip()[:200],
                                               (datos.get("email") or "").strip()[:200]))
    except agente_ia.AgenteIAError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    return {"ok": True, **resultado}


@app.post("/faqs/{faq_id}/delete")
async def delete_faq(faq_id: str):
    pdb.delete_faq(faq_id)
    return RedirectResponse("/faqs", status_code=303)


# ── Empresas (página de gestión) ─────────────────────────────────────────────

@app.get("/empresas", response_class=HTMLResponse)
def empresas_page(request: Request, search: str = "", tipo: str = ""):
    empresas = pdb.get_all_companies(search, tipo)
    return templates.TemplateResponse(request, "empresas.html", _ctx(request,
        empresas=empresas, search=search, tipo=tipo,
    ))


@app.post("/empresas/add")
async def empresas_add(
    request: Request,
    nombre:            str = Form(...),
    ruc:               str = Form(""),
    razon_social:      str = Form(""),
    tipo:              str = Form("empresa"),
    contacto_nombre:   str = Form(""),
    contacto_email:    str = Form(""),
    contacto_telefono: str = Form(""),
):
    pdb.add_company(nombre, ruc, razon_social, tipo,
                    contacto_nombre, contacto_email, contacto_telefono)
    return RedirectResponse("/empresas", status_code=303)


@app.post("/empresas/{company_id}/update")
async def empresas_update(
    company_id: str,
    nombre:            str = Form(...),
    ruc:               str = Form(""),
    razon_social:      str = Form(""),
    tipo:              str = Form("empresa"),
    contacto_nombre:   str = Form(""),
    contacto_email:    str = Form(""),
    contacto_telefono: str = Form(""),
):
    try:
        pdb.update_company(company_id, nombre, ruc, razon_social, tipo,
                           contacto_nombre, contacto_email, contacto_telefono)
    except ValueError as e:
        return RedirectResponse(f"/empresas?error={_quote(str(e))}", status_code=303)
    return RedirectResponse("/empresas", status_code=303)


@app.post("/empresas/{company_id}/delete")
async def empresas_delete(company_id: str):
    try:
        pdb.delete_company(company_id)
    except ValueError as e:
        return RedirectResponse(f"/empresas?error={_quote(str(e))}", status_code=303)
    return RedirectResponse("/empresas?ok=Empresa+eliminada", status_code=303)


# ── API empresas (autocomplete) ───────────────────────────────────────────────

@app.get("/api/companies")
def api_companies(q: str = ""):
    return pdb.get_companies(q)


@app.post("/api/companies")
async def api_add_company(request: Request):
    ct = request.headers.get("content-type", "")
    if "application/json" in ct:
        data = await request.json()
    else:
        data = dict(await request.form())
    nombre       = (data.get("nombre", "") or "").strip()
    ruc          = (data.get("ruc", "") or "").strip()
    razon_social = (data.get("razon_social", "") or "").strip()
    tipo         = (data.get("tipo", "empresa") or "empresa").strip()
    if not nombre:
        raise HTTPException(400, "nombre requerido")
    # Ya registrada: por su RUC; por el nombre, solo si esa ficha no tiene otro RUC (R16)
    existing = pdb.companies_col.find_one(
        {"$or": [
            {"nombre": {"$regex": f"^{re.escape(nombre)}$", "$options": "i"},
             **({"ruc": {"$in": ["", None, ruc]}} if ruc else {})},
            *([{"ruc": ruc}] if ruc else []),
        ]}
    )
    if existing:
        return {"ok": True, "_id": str(existing["_id"]), "nombre": existing["nombre"],
                "ruc": existing.get("ruc", ""), "razon_social": existing.get("razon_social", "")}
    new_id = pdb.add_company(nombre=nombre, ruc=ruc, razon_social=razon_social, tipo=tipo,
                             direccion=str(data.get("direccion") or ""))
    return {"ok": True, "_id": new_id, "nombre": nombre, "ruc": ruc, "razon_social": razon_social}


@app.delete("/api/companies/{company_id}")
async def api_delete_company(company_id: str):
    try:
        pdb.delete_company(company_id)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.get("/api/empresas/socios")
def api_empresa_socios(empresa_id: str = "", periodo: str | None = None):
    """Socios cuyo pago del período pagó esa empresa (por FK)."""
    return pdb.get_socios_por_empresa(empresa_id, _periodo(periodo))


@app.get("/api/empresas/comprobantes")
def api_empresa_comprobantes(empresa_id: str = ""):
    """Comprobantes emitidos a una empresa (por FK o su RUC)."""
    return pdb.get_comprobantes_por_empresa(empresa_id)


# ── API (para uso del bot) ────────────────────────────────────────────────────

# Qué grupo de la búsqueda global necesita qué sección (sin la sección, esos resultados no salen).
_SECCION_BUSQUEDA = {"Socio": "members", "Empresa": "empresas", "Público": "publico",
                     "Alianza": "alianzas", "Ponente": "eventos", "Comprobante": auth.SECCIONES_COMPROBANTES}


def _sin_accion(accion: str, volver: str = ""):
    """Respuesta cuando falta una acción delicada (auth.ACCIONES): JSON 403 para fetch o vuelta con el aviso."""
    motivo = (f"No tienes permiso para: {auth.ACCION_ETIQUETA.get(accion, accion).lower()}. "
              "Pídeselo a un administrador.")
    if volver:
        return RedirectResponse(volver + ("&" if "?" in volver else "?") + "error=" + _quote(motivo), status_code=303)
    return JSONResponse({"ok": False, "error": motivo}, status_code=403)


def _secciones_de(request: Request) -> dict:
    a = auth.acceso(request.session.get("user_email")) or {"role": "", "permisos": {}}
    return {k: "editar" for k in auth.ALL_SECTIONS} if a["role"] == "admin" else a["permisos"]


@app.get("/api/buscar")
def api_buscar(request: Request, q: str = ""):
    """Resultados de la búsqueda global (Ctrl+K), solo de las secciones a las que entra quien busca."""
    secciones = _secciones_de(request)
    return [r for r in pdb.buscar_global(q)
            if _SECCION_BUSQUEDA.get(r.get("grupo")) is None or auth.nivel_en(secciones, _SECCION_BUSQUEDA[r["grupo"]])]


# El buscador de socios está en muchas pantallas (eventos, pendientes, comprobantes…). Quien no ve Socios ni
# Cobranzas recibe solo lo necesario para elegir a la persona: nunca DNI, teléfonos, notas ni pagos.
_CAMPOS_ELEGIR_SOCIO = ("member_id", "apellidos", "nombres", "nombre_completo", "estado", "titulo", "centro_trabajo")


def _socio_para_elegir(m: dict) -> dict:
    res = {k: m.get(k) for k in _CAMPOS_ELEGIR_SOCIO if k in m}
    res["emails"] = [e for e in m.get("emails") or [] if e.get("principal")][:1]
    return res


@app.get("/api/members")
def api_members(request: Request, search: str = "", estado: str = "", pago: str = ""):
    docs, total = pdb.get_members(search, estado, pago)
    secciones = _secciones_de(request)
    if not ({"members", "billing"} & set(secciones)):
        docs = [_socio_para_elegir(m) for m in docs]
    return {"total": total, "members": docs}


@app.get("/api/members/{member_id}")
def api_member(request: Request, member_id: str):
    doc = pdb.get_member(member_id)
    if not doc:
        return JSONResponse({"error": "not found"}, status_code=404)
    return doc if {"members", "billing"} & set(_secciones_de(request)) else _socio_para_elegir(doc)


@app.get("/api/comprobantes/search")
def api_comprobantes_search(q: str = "", fecha: str = ""):
    docs, _ = pdb.get_comprobantes(search=q, fecha=fecha, page=1, per_page=20)
    return {"comprobantes": [
        {
            "_id": d["_id"],
            "numero": d.get("numero", ""),
            "tipo": d.get("tipo", ""),
            "fecha_emision": d.get("fecha_emision", ""),
            "empresa": d.get("empresa", ""),
            "concepto": d.get("concepto", ""),
            "monto_total": d.get("monto_total"),
            "fecha_pago": d.get("fecha_pago", ""),
            "medio_pago": d.get("medio_efectivo", ""),
            "socios_info": d.get("socios_info", []) + [{"member_id": "", "nombre": p["nombre"]} for p in d["postulantes_info"]],
        }
        for d in docs
    ]}


@app.get("/api/comprobantes/{comp_id}/email-info")
def api_comprobante_email_info(comp_id: str):
    info = pdb.get_comprobante_email_info(comp_id)
    if not info:
        return JSONResponse({"error": "no encontrado"}, status_code=404)
    return {**info, "copia_fija": catalogos.copia_comprobantes()}


@app.post("/comprobantes/{comp_id}/enviar-email")
async def comprobante_enviar_email(comp_id: str, request: Request):
    from webapp.pdf_builder import build_comprobante_pdf

    data       = await request.json()
    to_emails  = [e.strip() for e in (data.get("to") or []) if e.strip()]
    cc_emails  = [e.strip() for e in (data.get("cc") or []) if e.strip()]
    send_pdf   = bool(data.get("pdf", True))
    send_xml   = bool(data.get("xml", True))

    if not to_emails:
        return JSONResponse({"ok": False, "error": "Sin destinatarios"}, status_code=400)

    comp = pdb.get_comprobante_by_id(comp_id)
    if not comp:
        return JSONResponse({"ok": False, "error": "Comprobante no encontrado"}, status_code=404)

    info        = pdb.get_comprobante_email_info(comp_id)
    socios_info = info["socios_info"] if info else []

    numero = comp.get("numero", comp_id)
    tipo   = comp.get("tipo", "boleta")

    attachments = []
    if send_pdf:
        pdf_bytes = build_comprobante_pdf(comp, socios_info)
        attachments.append({"filename": f"{numero}.pdf", "data": pdf_bytes, "mime": "application/pdf"})
    if send_xml:
        import base64 as _b64
        xml_raw = comp.get("xml_raw") or comp.get("sunat_xml") or ""
        if xml_raw:
            raw = xml_raw.encode("utf-8") if isinstance(xml_raw, str) else xml_raw
            try:
                decoded = _b64.b64decode(raw)
                xml_bytes = decoded if decoded.lstrip().startswith(b"<") else raw
            except Exception:
                xml_bytes = raw
            attachments.append({"filename": f"{numero}.xml", "data": xml_bytes, "mime": "application/xml"})

    if not attachments:
        return JSONResponse({"ok": False, "error": "Selecciona al menos un documento"}, status_code=400)

    comp_tpl = dict(comp)
    if any(a["filename"].endswith(".xml") for a in attachments):
        comp_tpl["xml_raw"] = True

    html_body  = mailer.tpl_comprobante_pago(comp_tpl, socios_info)
    subject    = mailer.asunto_comprobante(comp, socios_info)

    try:
        await mailer.send_email(
            to=to_emails,
            subject=subject,
            html_body=html_body,
            attachments=attachments,
            cc=_copias(cc_emails, to_emails) or None,
            copia_asistente=False,   # va sugerida en la ventana: ahí la ve y la puede quitar el equipo
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    return JSONResponse({"ok": True, "enviados": len(to_emails)})


_re_email = __import__("re").compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")


@app.post("/comprobantes/{comp_id}/enviar-sunat-docs")
async def comprobante_enviar_sunat_docs(comp_id: str, request: Request):
    """Envía PDF y/o XML SUNAT al receptor del comprobante, detectando el email automáticamente."""
    import base64 as _b64
    from fastapi.responses import JSONResponse as _JR
    from webapp.pdf_builder import build_comprobante_pdf

    if not request.session.get("user_email"):
        return _JR({"ok": False, "error": "No autenticado"}, status_code=401)

    body     = await request.json()
    send_pdf = bool(body.get("pdf", True))
    send_xml = bool(body.get("xml", True))
    if not send_pdf and not send_xml:
        return _JR({"ok": False, "error": "Selecciona al menos un documento"})

    comp = pdb.get_comprobante_by_id(comp_id)
    if not comp:
        return _JR({"ok": False, "error": "Comprobante no encontrado"}, status_code=404)

    info        = pdb.get_comprobante_email_info(comp_id) or {}
    socios_info = info.get("socios_info") or []

    # Lo que el equipo dejó en la ventana de emisión; si no mandó nada, los sugeridos: asociados en «Para» y, si paga
    # una empresa registrada, su correo en copia (db.get_comprobante_email_info). Solo direcciones válidas.
    def _validos(lista) -> list[str]:
        return list(dict.fromkeys(e.strip().lower() for e in lista or []
                                  if isinstance(e, str) and _re_email.fullmatch(e.strip())))[:15]
    if "to" in body or "cc" in body:
        to_emails, cc_emails = _validos(body.get("to")), _validos(body.get("cc"))
    else:
        to_emails = info.get("para_sugeridos") or []
        cc_emails = info.get("cc_sugeridos") or []
    if not to_emails:
        return _JR({"ok": False, "error": "No se encontró email del destinatario"})

    numero = comp.get("numero", comp_id)
    tipo   = comp.get("tipo", "boleta")
    attachments = []

    if send_pdf:
        pdf_bytes = build_comprobante_pdf(comp, socios_info)
        attachments.append({"filename": f"{numero}.pdf", "data": pdf_bytes, "mime": "application/pdf"})

    if send_xml:
        xml_raw = comp.get("sunat_xml") or ""
        if xml_raw:
            raw = xml_raw.encode("utf-8") if isinstance(xml_raw, str) else xml_raw
            try:
                decoded = _b64.b64decode(raw)
                xml_bytes = decoded if decoded.lstrip().startswith(b"<") else raw
            except Exception:
                xml_bytes = raw
            attachments.append({"filename": f"{numero}.xml", "data": xml_bytes, "mime": "application/xml"})

    if not attachments:
        return _JR({"ok": False, "error": "No hay documentos para enviar"})

    # Plantilla: indicar si va el XML para el texto del adjunto
    comp_tpl = dict(comp)
    if any(a["filename"].endswith(".xml") for a in attachments):
        comp_tpl["xml_raw"] = True  # activa la mención al XML en tpl_comprobante_pago

    subject    = mailer.asunto_comprobante(comp, socios_info)
    html_body  = mailer.tpl_comprobante_pago(comp_tpl, socios_info)

    try:
        await mailer.send_email(to=to_emails, subject=subject,
                                html_body=html_body, attachments=attachments, cc=_copias(cc_emails, to_emails) or None,
                                copia_asistente=False)   # ya va entre las copias sugeridas de la ventana
    except Exception as exc:
        return _JR({"ok": False, "error": str(exc)}, status_code=500)

    return _JR({"ok": True, "enviados": len(to_emails), "a": to_emails, "cc": cc_emails})


# ── Email / Comunicaciones ────────────────────────────────────────────────────


# ── Facturas a crédito: viven en Comprobantes (forma de pago crédito); esta dirección antigua redirige ──

@app.get("/billing/credito")
def billing_credito(request: Request, empresa: str = "", estado: str = ""):
    qs = "?tipo=credito"
    if empresa:
        qs += f"&empresa={empresa}"
    return RedirectResponse(f"/comprobantes{qs}", status_code=302)


# ── Ingresos (flujo de caja) ──────────────────────────────────────────────────

@app.get("/billing/ingresos", response_class=HTMLResponse)
def billing_ingresos(
    request:     Request,
    fecha_desde: str = "",
    fecha_hasta: str = "",
    periodo:     str = "",
    empresa:     str = "",
    medio:       str = "",
    tipo_fecha:  str = "pago",
    page:        int = 1,
):
    docs, total, stats = pdb.get_ingresos(
        fecha_desde=fecha_desde, fecha_hasta=fecha_hasta,
        periodo=periodo, empresa=empresa, medio=medio,
        tipo_fecha=tipo_fecha, page=page,
    )
    pages = max(1, (total + 99) // 100)
    return templates.TemplateResponse(request, "ingresos.html", _ctx(
        request,
        ingresos    = docs,
        total       = total,
        stats       = stats,
        empresas    = pdb.get_all_companies(),
        medios      = pdb.get_medios_pago(),
        fecha_desde = fecha_desde,
        fecha_hasta = fecha_hasta,
        periodo     = periodo,
        empresa     = empresa,
        medio       = medio,
        tipo_fecha  = tipo_fecha,
        page        = page,
        pages       = pages,
    ))


# ── Comprobantes ──────────────────────────────────────────────────────────────

@app.get("/comprobantes/preparar")
def comprobantes_preparar():
    """«Preparar comprobante» se juntó con Comprobantes: el constructor se abre ahí (enlaces y marcadores viejos)."""
    return RedirectResponse("/comprobantes?nuevo=1", status_code=302)


@app.get("/comprobantes", response_class=HTMLResponse)
def comprobantes_list(
    request:  Request,
    search:   str = "",
    tipo:     str = "",
    empresa:  str = "",
    sunat:    str = "",
    origen:   str = "",
    estado:   str = "",
    medio:    str = "",
    sort_by:  str = "fecha_emision",
    sort_dir: str = "desc",
    page:     int = 1,
    postulante: str = "",
    pago:     str = "",
):
    estado = estado if estado in ("vigentes", "anulados", "borradores") else ""
    medio = medio.strip()[:80]
    docs, total = pdb.get_comprobantes_unified(
        search=search, tipo=tipo, empresa=empresa, sunat=sunat, origen=origen,
        sort_by=sort_by, sort_dir=sort_dir, page=page, estado_doc=estado, medio=medio,
    )
    _cache_productos: dict = {}   # una sola consulta de productos para toda la lista
    for d in docs:
        d["impuestos"] = tributos.resumen(d, _cache_productos) if d.get("tipo") in ("boleta", "factura", "nota_credito") else None
    _bancos.marcar_en_banco(docs, "comprobante")   # ¿su dinero ya aparece en un estado de cuenta conciliado?
    _meses_banco = [(e["desde"], e["hasta"]) for e in _bancos.estados_col.find({}, {"desde": 1, "hasta": 1})]
    from webapp.sunat_client import hoy_lima as _hoy_lima_cm
    request.state.mes_contabilidad = _hoy_lima_cm()[:7]
    from webapp import ingresos as _ingresos
    _deps = _ingresos.de_comprobantes([str(d["_id"]) for d in docs if d.get("_tipo_doc") in (None, "comprobante")])
    for d in docs:
        d["banco_estado"] = _bancos.estado_cobro(d, _meses_banco)
        d["depositos"] = _deps.get(str(d["_id"]), [])
        d["cuotas_dep"] = [{"numero": q["numero"], "monto": q["monto"]} for q in forma_pago.cuotas_de(d)] if d.get("tipo") == "factura" else []
        if d["depositos"]:
            d["por_depositar"] = round(float(d.get("monto_total") or 0) - float(d.get("monto_acreditado") or 0)
                                       - sum(x["monto"] for x in d["depositos"]), 2)
    stats         = pdb.get_comprobante_stats()
    empresas      = pdb.get_all_companies()
    productos_raw = pdb.get_productos_list()
    productos_json = [
        {"id": str(p["_id"]), "nombre": p["nombre"], "precio": p.get("precio"),
         "tipo": p.get("tipo", ""), "periodo": p.get("periodo", ""),
         "codigo_sunat": p.get("codigo_sunat", ""),
         "tipo_afectacion": tributos.por_defecto({"producto_id": str(p["_id"])}, _cache_productos)}
        for p in productos_raw
    ]
    pages = max(1, (total + 49) // 50)
    return templates.TemplateResponse(request, "comprobantes.html", _ctx(
        request,
        borradores_duplicados = pdb.borradores_ya_emitidos(),
        ingreso_precarga = _precarga_ingreso(postulante, pago) if postulante else None,
        comprobantes   = docs,
        total          = total,
        stats          = stats,
        empresas       = empresas,
        productos      = productos_raw,
        productos_json = productos_json,
        search         = search,
        tipo           = tipo,
        empresa        = empresa,
        sunat          = sunat,
        origen         = origen,
        estado         = estado,
        medio          = medio,
        # El catálogo y, después, los valores antiguos que aún tienen los comprobantes
        medios_filtro  = list(dict.fromkeys(pdb.get_medios_pago() + sorted(
            m.strip() for m in pdb.comprobantes_col.distinct("medio_pago") if isinstance(m, str) and m.strip()))),
        origenes       = catalogos.ORIGENES_EMISION,
        motivos_anular = catalogos.MOTIVOS_ANULAR_REGISTRO,
        series_plataforma = list(_series_plataforma().values()),
        sort_by        = sort_by,
        sort_dir       = sort_dir,
        page           = page,
        pages          = pages,
        motivos_nc     = catalogos.MOTIVOS_NOTA_CREDITO,
        efectos_nc     = catalogos.EFECTOS_NOTA_CREDITO,
        motivos_descuento = catalogos.get_catalogo("motivos_descuento"),
        afectaciones   = tributos.AFECTACIONES,
        tasa_igv       = catalogos.get_facturacion()["tasa_igv"],
    ))


_CAMPOS_TOTAL_RV = ("gravadas", "igv", "exoneradas", "inafectas", "total")


@app.get("/comprobantes/numeracion", response_class=HTMLResponse)
def comprobantes_numeracion(
    request: Request, vista: str = "registro", desde: str = "", hasta: str = "",
    tipo: str = "", origen: str = "", estado: str = "",
):
    """Registro de ventas en tabla (con filtros y totales) y control de numeración por serie."""
    import re as _re_rv
    hoy = _date_cls.today()
    if not _re_rv.fullmatch(r"\d{4}-\d{2}-\d{2}", desde or ""):
        desde = hoy.replace(day=1).isoformat()
    if not _re_rv.fullmatch(r"\d{4}-\d{2}-\d{2}", hasta or ""):
        hasta = hoy.isoformat()
    if desde > hasta:
        desde, hasta = hasta, desde
    vista = "series" if vista == "series" else "registro"
    tipo = tipo if tipo in ("boleta", "factura", "nota_credito") else ""
    origen = origen if origen in catalogos.ORIGENES_EMISION else ""
    estado = estado if estado in ("vigentes", "anulados") else ""
    filas, totales, series = [], {}, []
    if vista == "registro":
        filas = pdb.registro_ventas(desde, hasta)
        if tipo:
            filas = [f for f in filas if f["clase"] == tipo]
        if origen:
            filas = [f for f in filas if f["origen_clave"] == origen]
        if estado == "vigentes":
            filas = [f for f in filas if f["estado"] == "Vigente"]
        elif estado == "anulados":
            filas = [f for f in filas if f["estado"] != "Vigente"]
        totales = {k: round(sum(f[k] for f in filas), 2) for k in _CAMPOS_TOTAL_RV}
    else:
        series = pdb.numeracion_por_serie()
    mes_ant_fin = hoy.replace(day=1) - _timedelta(days=1)
    rangos = [("Este mes", hoy.replace(day=1).isoformat(), hoy.isoformat()),
              ("Mes anterior", mes_ant_fin.replace(day=1).isoformat(), mes_ant_fin.isoformat()),
              ("Este año", hoy.replace(month=1, day=1).isoformat(), hoy.isoformat())]
    return templates.TemplateResponse(request, "comprobantes_numeracion.html", _ctx(
        request, vista=vista, series=series, origenes=catalogos.ORIGENES_EMISION,
        desde=desde, hasta=hasta, tipo=tipo, origen=origen, estado=estado,
        filas=filas, totales=totales, rangos=rangos,
    ))


@app.get("/comprobantes/numeracion/serie", response_class=HTMLResponse)
def comprobantes_correlativo(request: Request, serie: str = "", clase: str = "factura", ver: str = ""):
    """Una serie número por número: qué hay en cada uno (vigente, anulado, con nota de crédito) y cuáles faltan."""
    datos = pdb.correlativo_de_serie(serie, clase)
    if not datos:
        return RedirectResponse("/comprobantes/numeracion?error=" + _quote("Serie no válida."), status_code=303)
    filas = datos["filas"]
    if ver == "problemas":
        filas = [f for f in filas if f.get("falta") or f.get("repetido") or f.get("color") in ("red", "amber")]
    return templates.TemplateResponse(request, "comprobantes_correlativo.html", _ctx(
        request, d=datos, filas=filas, ver=ver, origenes=catalogos.ORIGENES_EMISION,
        series=[(s["serie"], s["clase"]) for s in pdb.numeracion_por_serie()],
    ))


def _pago_del_comprobante(comp_id) -> tuple[str, str]:
    """Fecha y método de pago reales de un comprobante para los correos (forma_pago.fecha_y_medio)."""
    try:
        comp = pdb.comprobantes_col.find_one({"_id": _oid(str(comp_id))}) if comp_id else None
        return forma_pago.fecha_y_medio(comp) if comp else ("", "")
    except Exception:   # noqa: BLE001 — un dato que falta no impide enviar el comprobante
        return "", ""


@app.get("/comprobantes/contabilidad")
def comprobantes_contabilidad(mes: str = ""):
    """Consolidado mensual de comprobantes emitidos para contabilidad (webapp/comprobantes_excel.py)."""
    import re as _re_cm
    if not _re_cm.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", mes or ""):
        raise HTTPException(400, "Elige el mes")
    from webapp import comprobantes_excel
    datos, nombre = comprobantes_excel.libro(mes)
    return StreamingResponse(io.BytesIO(datos), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{nombre}"'})


@app.get("/comprobantes/registro-ventas")
def comprobantes_registro_ventas(desde: str = "", hasta: str = ""):
    """Excel del registro de ventas para el contador (fechas de emisión, inclusive)."""
    import re as _re_rv
    if not (_re_rv.fullmatch(r"\d{4}-\d{2}-\d{2}", desde or "") and _re_rv.fullmatch(r"\d{4}-\d{2}-\d{2}", hasta or "")):
        raise HTTPException(400, "Fechas no válidas")
    filas = pdb.registro_ventas(desde, hasta)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Registro de ventas"
    cols = [("Fecha de emisión", "fecha_emision"), ("Tipo CP", "tipo_cp"), ("Comprobante", "tipo"), ("Serie", "serie"),
            ("Número", "numero"), ("Tipo doc. cliente", "tipo_doc_cliente"), ("N.º doc. cliente", "doc_cliente"),
            ("Cliente", "cliente"), ("Base gravada", "gravadas"), ("IGV", "igv"), ("Exonerado", "exoneradas"),
            ("Inafecto", "inafectas"), ("Total", "total"), ("Estado", "estado"), ("Emitido en", "origen"),
            ("Modifica a", "referencia"), ("Fecha de pago", "fecha_pago"), ("Observación", "observacion")]
    for ci, (titulo, _) in enumerate(cols, 1):
        celda = ws.cell(row=1, column=ci, value=titulo)
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="1E3A5F")
    for ri, f in enumerate(filas, 2):
        for ci, (_, clave) in enumerate(cols, 1):
            ws.cell(row=ri, column=ci, value=f.get(clave))
    if filas:
        fin = len(filas) + 1
        ws.cell(row=fin + 1, column=8, value="Totales").font = Font(bold=True)
        for ci in range(9, 14):
            letra = openpyxl.utils.get_column_letter(ci)
            ws.cell(row=fin + 1, column=ci, value=f"=SUM({letra}2:{letra}{fin})").font = Font(bold=True)
    for ci in range(9, 14):
        for fila in ws.iter_rows(min_row=2, min_col=ci, max_col=ci):
            fila[0].number_format = "#,##0.00"
    anchos = [12, 8, 14, 8, 10, 10, 14, 36, 12, 10, 12, 10, 12, 22, 12, 14, 12, 50]
    for ci, ancho in enumerate(anchos, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(ci)].width = ancho
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="registro_ventas_{desde}_{hasta}.xlsx"'})


def _resolve_payment_ids(items: list) -> None:
    """
    Mutates items in-place to fill payment_id + tipo_pago. Two resolution paths:
    1. producto_id → cuota_anual / cuota_provincia → principal payment
    2. codigo_sunat matches IPIDET-XXXX-YYYY-CNN pattern → fraccionamiento cuota
    No-op for items that already have payment_id.
    """
    from bson import ObjectId as _OId
    cache: dict = {}
    for item in items:
        if not tributos.salda_cuota(item, cache):
            # Una entrada u otra venta nunca se cruza con una cuota, aunque el formulario mande el pago.
            for clave in ("payment_id", "tipo_pago", "cuota_numero"):
                item.pop(clave, None)
            continue
        if item.get("payment_id") or not item.get("member_id"):
            continue

        # Path 1: product FK → cuota_anual / cuota_provincia → principal payment
        # Si producto_id falta pero codigo_sunat está presente, resolver FK primero.
        if not item.get("producto_id") and item.get("codigo_sunat"):
            p_by_code = pdb.productos_col.find_one({"codigo_sunat": item["codigo_sunat"]})
            if p_by_code:
                item["producto_id"] = str(p_by_code["_id"])

        prod = None
        if item.get("producto_id"):
            try:
                prod = pdb.productos_col.find_one({"_id": _OId(item["producto_id"])})
            except Exception:
                pass
        if prod and prod.get("tipo") not in tributos.TIPOS_QUE_SALDAN_CUOTA:
            continue
        if prod and prod.get("periodo"):
            periodo = prod["periodo"]
            if prod.get("tipo") in ("cuota_anual", "cuota_provincia"):
                # These may not exist yet — create on demand (expected flow); not before his first cuota
                try:
                    pmt_id = pdb.get_or_create_payment(item["member_id"], periodo)
                except ValueError:
                    continue
            else:
                # Other product types: only link if payment already exists
                pmt = pdb.payments_col.find_one(
                    {"member_id": item["member_id"], "periodo": periodo}, {"_id": 1}
                )
                pmt_id = str(pmt["_id"]) if pmt else None
            if pmt_id:
                item["payment_id"]  = pmt_id
                item["tipo_pago"]   = "principal"
                item["producto_id"] = str(prod["_id"])
                continue

        # Path 2: codigo_sunat encodes a fraccionamiento cuota reference
        if item.get("codigo_sunat"):
            decoded = pdb.decode_codigo_cuota(item["codigo_sunat"])
            if decoded:
                item["payment_id"]   = decoded["payment_id"]
                item["tipo_pago"]    = "cuota"
                item["cuota_numero"] = decoded["cuota_numero"]


@app.get("/api/billing/find-payment")
def api_find_payment(member_id: str = "", producto_id: str = ""):
    """Resolve payment_id for a member + product pair. Used by the comprobante item form."""
    if not member_id or not producto_id:
        return JSONResponse({"payment_id": None, "tipo_pago": "principal", "periodo": ""})
    from bson import ObjectId as _OId
    try:
        prod = pdb.productos_col.find_one({"_id": _OId(producto_id)}, {"periodo": 1, "tipo": 1})
    except Exception:
        return JSONResponse({"payment_id": None, "tipo_pago": "principal", "periodo": ""})
    if prod and prod.get("tipo") == "fraccionamiento":   # cuál cuota cobra lo elige la persona: nunca se deduce (R8)
        return JSONResponse({"payment_id": None, "tipo_pago": "cuota", "periodo": "",
                             "cuotas": pdb.cuotas_por_facturar(member_id)})
    if not prod or not prod.get("periodo") or prod.get("tipo") not in tributos.TIPOS_QUE_SALDAN_CUOTA:
        return JSONResponse({"payment_id": None, "tipo_pago": "principal", "periodo": ""})
    periodo = prod["periodo"]
    pay = pdb.payments_col.find_one({"member_id": member_id, "periodo": periodo}, {"_id": 1})
    if not pay:
        return JSONResponse({"payment_id": None, "tipo_pago": "principal", "periodo": periodo})
    return JSONResponse({"payment_id": str(pay["_id"]), "tipo_pago": "principal", "periodo": periodo})


def _series_plataforma() -> dict:
    from webapp.sunat_client import SERIES_PLATAFORMA
    return SERIES_PLATAFORMA


def _error_serie(origen: str, numero: str) -> str | None:
    """Un comprobante del portal SOL nunca lleva una serie de la plataforma (así se repitió F001-00001); uno de la
    plataforma no se numera a mano: el número lo pone la plataforma al emitir."""
    from webapp.sunat_client import es_serie_plataforma
    if origen == "plataforma" and numero:
        return "Los comprobantes de la plataforma se numeran solos al emitirlos a SUNAT: deja el número vacío."
    if origen != "plataforma" and numero and es_serie_plataforma(numero):
        return (f"{numero.split('-', 1)[0]} es una serie de la plataforma. Un comprobante emitido en el portal SOL "
                "lleva su número de SOL (E001-… o EB01-…).")
    return None


@app.post("/comprobantes/add")
async def comprobante_add(request: Request):
    data    = await request.json()
    items   = data.get("items", [])
    error_ingreso = pdb.validar_lineas_de_ingreso(items)
    if error_ingreso:
        return JSONResponse({"ok": False, "error": error_ingreso}, status_code=409)
    empresa = data.get("empresa", "").strip()
    numero  = data.get("numero", "").strip().upper()
    monto_total = _safe_float(data.get("monto_total"), 0)
    tipo_comp = data.get("tipo", "boleta")
    # Origen: lo elige el equipo. Sin elegir, con número = portal SOL (la plataforma numera al emitir).
    origen = data.get("origen_emision") or ("sol" if numero else "")
    if origen not in catalogos.ORIGENES_EMISION or tipo_comp not in ("boleta", "factura"):
        origen = "" if tipo_comp not in ("boleta", "factura") else origen
    error_serie = _error_serie(origen, numero) if tipo_comp in ("boleta", "factura") else None
    if error_serie:
        return JSONResponse({"ok": False, "error": error_serie}, status_code=422)

    _resolve_payment_ids(items)
    ya = pdb.pagos_ya_facturados(items)
    if ya:
        return JSONResponse({"ok": False, "error": _texto_ya_facturado(ya)}, status_code=409)

    # Derive socios and a summary product name from line items
    socios = list({it["member_id"] for it in items if it.get("member_id")})
    producto_nombre = (
        data.get("producto_nombre", "")
        or (", ".join(sorted({it["producto_nombre"] for it in items if it.get("producto_nombre")})))
    )

    # Without a number → save as pre-registered draft
    estado = "emitido" if numero else "pre_registrado"
    otro = pdb.numero_ocupado(data.get("tipo", "boleta"), numero)
    if otro:
        return JSONResponse({"ok": False, "error": f"El número {numero} ya lo tiene otro comprobante "
                                                   f"({otro.get('empresa') or otro.get('destinatario_nombre') or 'sin nombre'}, "
                                                   f"{otro.get('fecha_emision', '')}). Revisa el número."}, status_code=409)

    cuotas_credito, errores_credito = _cuotas_del_formulario(data, data.get("tipo", "boleta"),
                                                             data.get("fecha_emision", ""), monto_total)
    if errores_credito:
        return JSONResponse({"ok": False, "error": " ".join(errores_credito)}, status_code=422)
    fecha_vencimiento = cuotas_credito[-1]["fecha_venc"] if cuotas_credito else ""
    es_credito = bool(cuotas_credito and numero)

    from webapp import ingresos as _ingresos
    try:
        constancias = [] if cuotas_credito else _ingresos.limpiar_constancias(
            data.get("constancias"), monto_total, data.get("fecha_pago") or data.get("fecha_emision") or "")
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)

    comp_id = pdb.create_comprobante(
        numero               = numero,
        tipo                 = data.get("tipo", "boleta"),
        fecha_emision        = data.get("fecha_emision", ""),
        monto_total          = monto_total,
        producto_nombre      = producto_nombre,
        concepto             = data.get("concepto", ""),
        empresa              = empresa,
        socios               = socios,
        items                = items,
        ruc                  = data.get("empresa_ruc", ""),
        empresa_id           = data.get("empresa_id") or "",
        estado               = estado,
        medio_pago           = data.get("medio_pago", ""),
        fecha_pago           = data.get("fecha_pago", ""),
        destinatario_id      = data.get("destinatario_id", ""),
        destinatario_nombre  = data.get("destinatario_nombre", ""),
        destinatario_dni     = data.get("destinatario_dni", ""),
        fecha_vencimiento    = fecha_vencimiento,
        estado_credito       = "pendiente" if es_credito else "",
        cuotas_credito       = cuotas_credito or None,
        origen_emision       = origen,
    )
    oc = str(data.get("orden_compra") or "").strip()[:20]
    if oc:
        pdb.update_comprobante(comp_id, {"orden_compra": oc})
    if constancias:
        pdb.update_comprobante(comp_id, {"constancias": constancias})
    if data.get("banco_origen") in catalogos.get_catalogo("bancos") and not cuotas_credito:
        pdb.update_comprobante(comp_id, {"banco_origen": data["banco_origen"]})

    # Only sync payments when we have a real numero
    cruce: list = []
    cruce_ok = 0
    cruce_alerts = 0
    if numero:
        cruce = pdb.sync_comprobante_to_payments(
            items          = items,
            numero         = numero,
            tipo           = data.get("tipo", "boleta"),
            fecha_emision  = data.get("fecha_emision", ""),
            empresa        = empresa,
            comprobante_id = comp_id,
            medio_pago     = data.get("medio_pago", ""),
            fecha_pago     = data.get("fecha_pago", ""),
        )
        cruce_ok     = sum(1 for r in cruce if r["status"] == "ok")
        cruce_alerts = sum(1 for r in cruce if r["status"] not in ("ok", "ya_pagado"))

    if es_credito:
        pdb.sync_comp_credito_to_payments(comp_id, "debe")
    _anotar_ingreso(items, numero, data, _usuario(request))
    if numero:          # emitida en SOL; la de la plataforma, cuando SUNAT la acepta
        from webapp import consulta_documento
        await _en_hilo(consulta_documento.completar_ficha, comp_id)
        _ingresos.ligar_constancias(comp_id)

    return {"ok": True, "id": comp_id, "estado": estado, "aviso": _ingresos.constancia_repetida(constancias, comp_id),
            "pre_registrado": estado == "pre_registrado",
            "cruce_ok": cruce_ok, "cruce_alerts": cruce_alerts, "cruce_items": cruce}


def _precarga_ingreso(ids: str, solo: str = "") -> dict:
    """/comprobantes?nuevo=1&postulante=<id>,<id>: lo que el constructor llena para registrar el pago de ingreso de uno o
    varios admitidos: sus datos y una línea por cada concepto que aún no pagan. `solo` = «ingreso» o «anual»: solo ese (los pagan por separado)."""
    from webapp.sitio import ordenes as _ord
    oids = [ObjectId(x) for x in dict.fromkeys(ids.split(",")) if ObjectId.is_valid(x)][:40]
    docs = list(pdb.postulantes_col.find({"_id": {"$in": oids}}))
    nombres = pdb.nombres_de_postulantes(docs)
    personas, avisos = [], []
    for d in sorted(docs, key=lambda d: nombres[str(d["_id"])]):
        pid, quien = str(d["_id"]), nombres[str(d["_id"])]
        if d.get("etapa") not in ("aprobado", "socio"):
            avisos.append(f"{quien} todavía no está aprobado.")
            continue
        det = _ord.detalle_ingreso(d)
        if det["faltan"]:
            avisos.append("Falta cargar en Productos: " + ", ".join(det["faltan"]) + ".")
        if det["web_por_verificar"]:
            avisos.append(f"{quien} informó su pago en la página web: confírmalo en Pagos web.")
            continue
        cobrar = [i for i in det["por_pagar"] if solo not in pdb.CONCEPTOS_INGRESO or i["concepto"] == solo]
        if det["por_pagar"] and not cobrar:
            avisos.append(f"{quien} ya tiene registrada su {pdb.CONCEPTOS_INGRESO[solo].lower()}.")
            continue
        if not cobrar:
            avisos.append(f"{quien} ya tiene registrados todos sus pagos de ingreso.")
            continue
        persona = pdb.publico_col.find_one({"_id": ObjectId(d["prospecto_id"])}, {"dni": 1}) or {}
        personas.append({"id": pid, "nombre": quien, "dni": pdb._dni_de_postulante(d, persona), "member_id": d.get("member_id") or "",
                         "categoria": det["categoria"],
                         "lineas": [{"producto_id": i["producto_id"], "monto": i["monto"]} for i in cobrar]})
    return {"personas": personas, "avisos": list(dict.fromkeys(avisos)), "volver": personas[0]["id"] if len(personas) == 1 else ""}


def _anotar_ingreso(items: list, numero: str, data: dict, usuario: str) -> None:
    """Se guardó un comprobante con pagos de ingreso: queda en el historial de cada postulación, se cierra su solicitud
    web sin pagar y, si la boleta es a su nombre, su DNI pasa a su ficha si no lo tenía."""
    ids = list(dict.fromkeys(str(i["postulante_id"]) for i in items or [] if i.get("postulante_id")))
    if not ids:
        return
    from webapp.sitio import ordenes as _ord
    _ord.cerrar_ingreso_pagado(ids, usuario)
    docs = list(pdb.postulantes_col.find({"_id": {"$in": [ObjectId(x) for x in ids]}}, {"prospecto_id": 1}))
    for d in docs:
        monto = sum(_safe_float(i.get("monto"), 0) for i in items if str(i.get("postulante_id") or "") == str(d["_id"]))
        pdb.postulantes_col.update_one({"_id": d["_id"]}, {"$push": {"historial": pdb._hist(
            "pago de ingreso", usuario, f"S/ {monto:,.2f} · comprobante {numero or 'en borrador'}")}})
    dni = (data.get("destinatario_dni") or "").strip()
    if len(docs) == 1 and re.fullmatch(r"\d{8}", dni):
        nombre = pdb.nombres_de_postulantes(docs)[str(docs[0]["_id"])]
        if pdb._nombre_clave(nombre) == pdb._nombre_clave(data.get("destinatario_nombre") or ""):
            pdb.publico_col.update_one({"_id": ObjectId(docs[0]["prospecto_id"]), "dni": {"$in": [None, ""]}}, {"$set": {"dni": dni}})


def _texto_ya_facturado(ya: list[dict]) -> str:
    """Mensaje para quien intenta facturar un pago que ya tiene comprobante o borrador."""
    partes = []
    for c in ya:
        quien = " ".join(x for x in (c.get("member_id"), c.get("periodo")) if x)
        if c.get("borrador"):
            creado = c.get("creado")
            fecha = f" del {creado:%d/%m/%Y}" if hasattr(creado, "strftime") else ""
            partes.append(f"el pago {quien} ya está en un borrador{fecha}: complétalo, emítelo o descártalo "
                          "en Comprobantes")
        else:
            partes.append(f"el pago {quien} ya tiene el comprobante {c.get('numero') or '(sin número)'}: si hay que "
                          "cambiarlo, usa una nota de crédito")
    texto = "; ".join(partes)
    return texto[:1].upper() + texto[1:] + "."


def _trato_de_socio(member_id: str) -> dict:
    """Saludo y nombre de un socio para un correo (variables_correo.trato_de)."""
    m = pdb.members_col.find_one({"member_id": member_id}, {"nombres": 1, "apellidos": 1, "titulo": 1}) if member_id else None
    return vcorreo.trato_de(m) if m else {}


def _correo_de_empresa(empresa: str = "", empresa_id: str = "", comprobante_id: str = "") -> str:
    """El correo registrado de una empresa (Empresas → contacto): por la FK del pago o del comprobante o su RUC
    (pdb.empresa_de; nunca por el nombre). "" si no hay."""
    ruc = ""
    if comprobante_id and pdb.ObjectId.is_valid(str(comprobante_id)):
        c = pdb.comprobantes_col.find_one({"_id": pdb.ObjectId(str(comprobante_id))}, {"empresa_id": 1, "ruc_empresa": 1}) or {}
        empresa_id, ruc = empresa_id or c.get("empresa_id") or "", c.get("ruc_empresa") or ""
    emp = pdb.empresa_de(empresa_id=empresa_id or "", ruc=ruc, campos={"contacto_email": 1})
    return ((emp or {}).get("contacto_email") or "").strip()


def _copias(cc: list | None, para) -> list[str]:
    """Copias de un correo con comprobante: las elegidas más, siempre, la de facturación."""
    para = {p.strip().lower() for p in ([para] if isinstance(para, str) else para or [])}
    res = []
    for e in [*(cc or []), catalogos.copia_comprobantes()]:
        e = (e or "").strip().lower()
        if e and e not in para and e not in res:
            res.append(e)
    return res


def _cuotas_del_formulario(data: dict, tipo: str, fecha_emision: str, total) -> tuple[list, list]:
    """(cuotas, errores) de un comprobante al crédito. Sin crédito: ([], [])."""
    if not data.get("es_credito"):
        return [], []
    cuotas = forma_pago.limpiar(data.get("cuotas_credito"), total)
    if not cuotas and (data.get("fecha_vencimiento") or "").strip():
        cuotas = forma_pago.limpiar([{"monto": total, "fecha_venc": data["fecha_vencimiento"]}], total)
    if not cuotas:
        return [], ["Indica al menos una cuota con su fecha de vencimiento."]
    return cuotas, forma_pago.errores({"tipo": tipo, "fecha_emision": fecha_emision, "monto_total": total}, cuotas)


def _cambia_lo_emitido(actual: dict, data: dict, items: list) -> bool:
    """True si la edición toca algo que SUNAT ya aceptó. Vincular socios y pagos sí se puede."""
    for campo in ("numero", "tipo", "fecha_emision"):
        if campo in data and str(data.get(campo) or "") != str(actual.get(campo) or ""):
            return True
    if "monto_total" in data and tributos.dinero(data.get("monto_total")) != tributos.dinero(actual.get("monto_total")):
        return True
    previos = actual.get("items") or []
    if not items:
        return False
    if len(items) != len(previos):
        return bool(previos)
    for nuevo, viejo in zip(items, previos):
        if tributos.dinero(nuevo.get("monto")) != tributos.dinero(viejo.get("monto")):
            return True
        elegida = nuevo.get("tipo_afectacion")
        if elegida in tributos.AFECTACIONES and elegida != tributos.de_linea(viejo):
            return True
    return False


def _importar_nota_credito_xml(fname: str, data: dict, content: bytes) -> dict:
    """Registra una nota de crédito importada. Su efecto en la cobranza queda por definir:
    lo elige el equipo desde la lista (nunca se cambia un pago al importar)."""
    numero = data["numero"].upper()
    base = {"filename": fname, "numero": numero, "tipo": "nota_credito", "monto": data["monto_total"],
            "empresa": data["razon_social"], "ref_numero": data.get("ref_numero", "")}
    if pdb.comprobantes_col.find_one({"tipo": "nota_credito", "numero": numero, "estado": {"$ne": "anulado"}}):
        return {**base, "status": "duplicado"}
    motivo_codigo = data.get("motivo_codigo") or "10"
    if motivo_codigo not in catalogos.MOTIVOS_NOTA_CREDITO:
        motivo_codigo = "10"
    ref_q = {"numero": data.get("ref_numero") or "-", "tipo": data.get("ref_tipo") or {"$in": ["boleta", "factura"]},
             "estado": "emitido"}
    original = pdb.comprobantes_col.find_one(ref_q)
    xml_raw = content.decode("utf-8", errors="replace")
    if original:
        try:
            nc_id, _ = pdb.registrar_nota_credito(
                str(original["_id"]), numero=numero, fecha_emision=data["fecha_emision"],
                motivo_codigo=motivo_codigo, motivo=data.get("motivo", ""), monto=data["monto_total"],
                lineas_idx=None, efecto="", origen="xml", items_xml=data["items"], xml_raw=xml_raw,
                validar_saldo=False, tributos_xml=data.get("tributos"),
            )
        except ValueError as e:
            return {**base, "status": "error", "msg": str(e)}
        return {**base, "status": "nota_credito", "id": nc_id, "sin_vincular": False}
    # El comprobante que modifica aún no está: se guarda la nota y se une sola cuando se importe.
    nc_id = str(pdb.comprobantes_col.insert_one({
        "numero": numero, "tipo": "nota_credito", "fecha_emision": data["fecha_emision"],
        "fecha_carga": _date_cls.today().isoformat(), "monto_total": data["monto_total"],
        "producto_nombre": catalogos.MOTIVOS_NOTA_CREDITO[motivo_codigo],
        "concepto": data.get("motivo") or catalogos.MOTIVOS_NOTA_CREDITO[motivo_codigo],
        "motivo_codigo": motivo_codigo, "motivo": data.get("motivo", ""),
        "doc_ref_id": None, "doc_ref_numero": data.get("ref_numero", ""), "doc_ref_tipo": data.get("ref_tipo", ""),
        "empresa": data["razon_social"], "ruc_empresa": data["ruc_empresa"], "socios": [],
        "items": [{k: it[k] for k in ("member_id", "producto_nombre", "monto", "codigo_sunat", "tipo_afectacion", "tasa_igv")
                   if k in it} for it in data["items"]],
        **({"tributos": data["tributos"]} if data.get("tributos") else {}),
        "estado": "emitido", "origen": "xml", "efecto_pago": "", "pagos_afectados": [],
        "xml_raw": xml_raw, "created_at": datetime.now(timezone.utc),
    }).inserted_id)
    return {**base, "status": "nota_credito", "id": nc_id, "sin_vincular": True}


def _unir_borrador_de_duplicado(data: dict, existente: dict, usuario: str) -> dict:
    """El XML ya está registrado. Si hay un borrador de «Preparar» de ese mismo documento (sus pagos ya los
    cobra el comprobante registrado, por FK), el borrador sobra: se descarta. Si solo se parece, se avisa."""
    b = pdb.buscar_borrador_para_xml(data)
    if not b or existente.get("estado") == "anulado":
        return {}
    cliente = b.get("destinatario_nombre") or b.get("empresa") or "este cliente"
    lineas = {(str(i.get("payment_id")), i.get("tipo_pago"), i.get("cuota_numero") if i.get("tipo_pago") == "cuota" else None)
              for i in b.get("items") or [] if i.get("payment_id") and i.get("tipo_pago") in ("principal", "cuota")}
    ya = pdb.pagos_ya_facturados(b.get("items") or [], excluir_id=str(b["_id"]))
    cubiertas = {c["comprobante_id"] for c in ya}
    if lineas and len(ya) == len(lineas) and cubiertas == {str(existente["_id"])}:
        pdb.delete_comprobante(str(b["_id"]), registro={
            "motivo": "duplicado_xml", "usuario": usuario,
            "nota": f"Era {data.get('numero')}, que ya estaba registrado (se importó su XML)."})
        return {"borrador_descartado": str(b["_id"]),
                "msg": f"Ya estaba registrado. El borrador de {cliente} era este mismo comprobante: se descartó."}
    return {"msg": f"Ya estaba registrado. Hay un borrador de {cliente} sin completar: revísalo en Comprobantes."}


def _credito_del_xml(data: dict) -> dict:
    """Forma de pago del XML (lo que SUNAT aceptó): cuotas, vencimiento y un texto para el resultado.
    Al crédito, el comprobante queda «por cobrar» igual que si se registrara a mano con sus cuotas."""
    cuotas = forma_pago.limpiar(data.get("cuotas") or [], data.get("monto_total")) if data.get("forma_pago") == "credito" else []
    if data.get("forma_pago") == "credito" and not cuotas:
        cuotas = forma_pago.limpiar([{"monto": data.get("monto_pendiente") or data.get("monto_total"),
                                      "fecha_venc": data.get("fecha_vencimiento") or ""}], data.get("monto_total"))
    if cuotas:
        ultima = cuotas[-1]["fecha_venc"]
        texto = (f"Crédito · {len(cuotas)} cuota{'s' if len(cuotas) != 1 else ''}"
                 + (f" (última vence el {ultima[8:10]}/{ultima[5:7]}/{ultima[:4]})" if ultima else ""))
    else:
        texto = "Contado" if data.get("forma_pago") == "contado" else ""
    if data.get("orden_compra"):
        texto += (" · " if texto else "") + f"OC {data['orden_compra']}"
    return {"cuotas": cuotas, "fecha_vencimiento": cuotas[-1]["fecha_venc"] if cuotas else "", "texto": texto}


def _extras_del_xml(data: dict) -> dict:
    """Orden de compra y observaciones del XML (solo si vienen)."""
    extra = {}
    if data.get("orden_compra"):
        extra["orden_compra"] = data["orden_compra"][:60]
    if data.get("notas"):
        extra["observaciones_xml"] = [n[:500] for n in data["notas"][:5]]
    return extra


@app.post("/comprobantes/import-xml")
async def comprobantes_import_xml(
    request: Request,
    files: List[UploadFile] = File(...),
    items_map: str = Form("{}"),
):
    import json as _json
    from webapp.xml_parser import parse_sunat_xml
    try:
        items_map_dict = _json.loads(items_map)
    except Exception:
        items_map_dict = {}

    # Mapa codigo_sunat → producto para auto-cruce
    prods_sunat = {
        p["codigo_sunat"]: p
        for p in pdb.get_productos()
        if p.get("codigo_sunat")
    }

    results = []

    for file in files:
        fname = file.filename or "desconocido.xml"
        try:
            content = await file.read()
            data = parse_sunat_xml(content)
        except Exception as e:
            results.append({"filename": fname, "status": "error", "msg": str(e)})
            continue

        numero = data["numero"]
        if not numero:
            results.append({"filename": fname, "status": "error", "msg": "No se encontró número de comprobante"})
            continue
        # Solo comprobantes que emitió IPIDET: la factura de un proveedor no es una venta.
        from config.settings import IPIDET_RUC as _RUC_IPIDET
        emisor = (data.get("emisor_ruc") or "").strip()
        if _RUC_IPIDET and emisor and emisor != _RUC_IPIDET.strip():
            results.append({"filename": fname, "numero": numero, "status": "error",
                            "msg": f"Lo emitió otro RUC ({emisor} · {data.get('emisor_nombre') or 'sin nombre'}): "
                                   "aquí solo se cargan los comprobantes que emitió IPIDET."})
            continue
        from webapp.sunat_client import es_serie_plataforma as _es_plat
        origen_xml = "plataforma" if _es_plat(numero) else "sol"
        if data["tipo"] == "nota_debito":
            results.append({"filename": fname, "numero": numero, "status": "error",
                            "msg": "Las notas de débito aún no se registran en la plataforma"})
            continue
        if data["tipo"] == "nota_credito":
            results.append(_importar_nota_credito_xml(fname, data, content))
            continue

        # Deduplicar por número y tipo: una nota de crédito puede compartir serie y número con una factura.
        existente = pdb.comprobantes_col.find_one({"numero": numero, "tipo": {"$ne": "nota_credito"},
                                                   "estado": {"$ne": "pre_registrado"}}, {"estado": 1})
        if existente:
            fila = {"filename": fname, "numero": numero, "status": "duplicado",
                    "tipo": data["tipo"], "empresa": data["razon_social"], "monto": data["monto_total"]}
            fila.update(_unir_borrador_de_duplicado(data, existente, _usuario(request)))
            cred = _credito_del_xml(data)
            fila["forma_pago_texto"] = cred["texto"]
            reg = pdb.comprobantes_col.find_one({"_id": existente["_id"]}, {"cuotas_credito": 1, "fecha_vencimiento": 1})
            if cred["cuotas"] and not forma_pago.es_credito(reg or {}):
                fila["msg"] = ((fila.get("msg") or "") + " El XML dice que es al crédito, pero el registro figura al contado: "
                               "corrígelo en el comprobante (Editar → crédito y cuotas).").strip()
            results.append(fila)
            continue

        xml_ruc  = data["ruc_empresa"]
        xml_tipo = data["tipo"]
        xml_monto = data["monto_total"]

        # Borrador de «Preparar» que este XML completa. Si no se encuentra, se crearía un comprobante
        # nuevo y el borrador quedaría al lado: dos registros del mismo documento.
        pre_match = pdb.buscar_borrador_para_xml(data)

        empresa_nombre = data["razon_social"]
        ruc = xml_ruc
        empresa_nueva = False

        if pre_match:
            # Completar pre-comprobante existente con datos del XML
            pre_comp_id = str(pre_match["_id"])
            con_impuesto = tributos.aplicar_xml([dict(i) for i in pre_match.get("items") or []], data)
            pre_match["items"] = con_impuesto
            pdb.complete_pre_comprobante(
                tributos_xml  = data.get("tributos"),
                items         = con_impuesto,
                comp_id       = pre_comp_id,
                numero        = numero,
                tipo          = xml_tipo,
                fecha_emision = data["fecha_emision"],
                monto_total   = xml_monto,
                ruc           = ruc if ruc and len(ruc) == 11 else None,
            )
            if origen_xml != "sol":
                pdb.update_comprobante(pre_comp_id, {"origen_emision": origen_xml})
            cred = _credito_del_xml(data)
            extra = _extras_del_xml(data)
            if cred["cuotas"]:
                extra.update(cuotas_credito=cred["cuotas"], fecha_vencimiento=cred["fecha_vencimiento"], estado_credito="pendiente")
            if extra:
                pdb.comprobantes_col.update_one({"_id": pre_match["_id"]}, {"$set": extra})
            pdb.vincular_notas_pendientes(pre_comp_id, numero)
            from webapp import consulta_documento
            await _en_hilo(consulta_documento.completar_ficha, pre_comp_id)
            items = list(pre_match.get("items") or data["items"])
            if not items:
                items = data["items"]
            # Enriquecer con codigo_sunat del XML: aplica tanto si el borrador
            # tenía items como si no, para items que aún no tienen payment_id.
            xml_items_by_mid = {it["member_id"]: it for it in data["items"] if it.get("member_id")}
            for idx, it in enumerate(items):
                if it.get("payment_id") or it.get("evento_id"):
                    continue  # ya tiene FK directa (pago o evento), no tocar
                xml_it = xml_items_by_mid.get(it.get("member_id")) or (data["items"][idx] if idx < len(data["items"]) else None)
                if xml_it:
                    cs = xml_it.get("codigo_sunat", "")
                    if cs and cs in prods_sunat:
                        prod = prods_sunat[cs]
                        it["producto_nombre"] = prod["nombre"]
                        if not it.get("producto_id"):
                            it["producto_id"] = str(prod["_id"])
            _resolve_payment_ids(items)
            socios = list({it["member_id"] for it in items if it.get("member_id")})
            cruce = pdb.sync_comprobante_to_payments(
                items          = items,
                numero         = numero,
                tipo           = xml_tipo,
                fecha_emision  = data["fecha_emision"],
                empresa        = pre_match.get("empresa", empresa_nombre),
                comprobante_id = pre_comp_id,
                medio_pago     = pre_match.get("medio_pago", ""),
                fecha_pago     = pre_match.get("fecha_pago", ""),
            )
            if cred["cuotas"]:
                pdb.sync_comp_credito_to_payments(pre_comp_id, "debe")   # igual que al registrarlo a mano al crédito
            from webapp import ingresos as _ingresos
            _ingresos.ligar_constancias(pre_comp_id)
            cruce_ok     = sum(1 for r in cruce if r["status"] == "ok")
            cruce_alerts = sum(1 for r in cruce if r["status"] not in ("ok", "ya_pagado"))
            results.append({
                "forma_pago_texto": cred["texto"],
                "filename":        fname,
                "numero":          numero,
                "tipo":            xml_tipo,
                "status":          "completado",
                "empresa":         pre_match.get("empresa") or empresa_nombre,
                "empresa_nueva":   False,
                "monto":           xml_monto,
                "socios_count":    len(socios),
                "cruce_ok":        cruce_ok,
                "cruce_alerts":    cruce_alerts,
                "cruce_items":     cruce,
                "pre_comp_id":     pre_comp_id,
                "destinatario_doc": xml_ruc if (xml_ruc and len(xml_ruc) == 8) else None,
            })
            continue

        # No pre-match: create new comprobante

        if ruc and len(ruc) == 11 and ruc.isdigit():
            existing_emp = pdb.companies_col.find_one({"ruc": ruc})
            if not existing_emp:
                pdb.add_company(nombre=empresa_nombre or ruc, ruc=ruc, razon_social=empresa_nombre)
                empresa_nueva = True
            else:
                empresa_nombre = existing_emp.get("nombre", empresa_nombre)

        # Items: usar los vinculados por el usuario si existen; si no, los del XML
        user_items = items_map_dict.get(numero)
        if user_items:
            items = tributos.aplicar_xml(user_items, data)
        else:
            items = data["items"]
            # Auto-cruce: código SUNAT → nombre y producto_id en plataforma
            for it in items:
                cs = it.get("codigo_sunat", "")
                if cs and cs in prods_sunat:
                    prod = prods_sunat[cs]
                    it["producto_nombre"] = prod["nombre"]
                    if not it.get("producto_id"):
                        it["producto_id"] = str(prod["_id"])
        _resolve_payment_ids(items)

        descs = [it["producto_nombre"] for it in items if it.get("producto_nombre")]
        prod_nombre = descs[0] if len(descs) == 1 else (", ".join(sorted(set(descs))) if descs else "")
        concepto    = "" if user_items else "; ".join(descs[:3])

        socios = list({it["member_id"] for it in items if it.get("member_id")})
        cred = _credito_del_xml(data)

        comp_id = pdb.create_comprobante(
            numero          = numero,
            tipo            = data["tipo"],
            fecha_emision   = data["fecha_emision"],
            monto_total     = data["monto_total"],
            producto_nombre = prod_nombre,
            concepto        = concepto,
            empresa         = empresa_nombre,
            socios          = socios,
            items           = items,
            ruc             = ruc or "",
            xml_raw         = content.decode("utf-8", errors="replace"),
            tributos_xml    = data.get("tributos"),
            origen_emision  = origen_xml,
            fecha_vencimiento = cred["fecha_vencimiento"],
            estado_credito  = "pendiente" if cred["cuotas"] else "",
            cuotas_credito  = cred["cuotas"] or None,
        )
        if _extras_del_xml(data):
            pdb.comprobantes_col.update_one({"_id": _oid(comp_id)}, {"$set": _extras_del_xml(data)})
        pdb.vincular_notas_pendientes(comp_id, numero)

        cruce = pdb.sync_comprobante_to_payments(
            items          = items,
            numero         = numero,
            tipo           = data["tipo"],
            fecha_emision  = data["fecha_emision"],
            empresa        = empresa_nombre,
            comprobante_id = comp_id,
            medio_pago     = "",
            fecha_pago     = "",
        )
        if cred["cuotas"]:
            pdb.sync_comp_credito_to_payments(comp_id, "debe")   # igual que al registrarlo a mano al crédito
        cruce_ok     = sum(1 for r in cruce if r["status"] == "ok")
        cruce_alerts = sum(1 for r in cruce if r["status"] not in ("ok", "ya_pagado"))

        results.append({
            "forma_pago_texto": cred["texto"],
            "filename":        fname,
            "numero":          numero,
            "tipo":            data["tipo"],
            "status":          "importado",
            "empresa":         empresa_nombre,
            "empresa_nueva":   empresa_nueva,
            "monto":           data["monto_total"],
            "socios_count":    len(socios),
            "cruce_ok":        cruce_ok,
            "cruce_alerts":    cruce_alerts,
            "cruce_items":     cruce,
            "destinatario_doc": xml_ruc if (xml_ruc and len(xml_ruc) == 8) else None,
        })

    return {"results": results}


@app.post("/comprobantes/{comprobante_id}/update")
async def comprobante_update(comprobante_id: str, request: Request):
    actual = pdb.comprobantes_col.find_one({"_id": _oid(comprobante_id)},
                                           {"tipo": 1, "numero": 1, "fecha_emision": 1, "monto_total": 1,
                                            "items": 1, "sunat_estado": 1, "origen_emision": 1, "empresa": 1,
                                            "xml_raw": 1, "estado": 1, "medio_pago": 1, "fecha_pago": 1, "banco_origen": 1})
    if not actual:
        raise HTTPException(404, "Comprobante no encontrado")
    if actual.get("tipo") == "nota_credito":
        return JSONResponse({"ok": False, "error": "Una nota de crédito no se edita: anúlala y regístrala de nuevo."},
                            status_code=400)
    data  = await request.json()
    items = data.get("items", [])
    otro = pdb.numero_ocupado(data.get("tipo") or actual.get("tipo", ""), data.get("numero", ""), excluir_id=comprobante_id)
    if otro:
        return JSONResponse({"ok": False, "error": f"El número {data.get('numero')} ya lo tiene otro comprobante "
                                                   f"({otro.get('empresa') or otro.get('destinatario_nombre') or 'sin nombre'}, "
                                                   f"{otro.get('fecha_emision', '')}). Revisa el número."}, status_code=409)
    # Las líneas que una nota de crédito ya anuló o corrigió conservan su marca al editar.
    previos = actual.get("items") or []
    actual_completo = pdb.comprobantes_col.find_one({"_id": _oid(comprobante_id)},
                                                    {"cuotas_credito": 1, "fecha_vencimiento": 1, "monto_total": 1,
                                                     "estado_credito": 1, "fecha_cobro": 1, "tipo": 1})
    emitido = actual.get("sunat_estado") in ("emitido", "anulado_sunat")
    nuevo_numero = (data.get("numero") or "").strip().upper()
    if "numero" in data and nuevo_numero != (actual.get("numero") or "").upper():
        if actual.get("origen_emision") == "plataforma" or actual.get("sunat_estado"):
            return JSONResponse({"ok": False, "error": "El número de un comprobante de la plataforma lo pone SUNAT al "
                                                       "emitirlo: no se cambia."}, status_code=409)
        error_serie = _error_serie(actual.get("origen_emision") or "sol", nuevo_numero)
        if error_serie and actual.get("estado") != "pre_registrado":
            return JSONResponse({"ok": False, "error": error_serie}, status_code=422)
    en_sunat = emitido or bool(actual.get("xml_raw"))
    if en_sunat and "empresa" in data and (data.get("empresa") or "").strip() != (actual.get("empresa") or "").strip():
        return JSONResponse({"ok": False, "error": "El cliente de un comprobante que ya está en SUNAT no se cambia: "
                                                   "se corrige con una nota de crédito (motivo 02 si es el RUC)."},
                            status_code=409)
    if emitido and _cambia_lo_emitido(actual, data, items):
        return JSONResponse({"ok": False, "error": "Este comprobante ya está en SUNAT: número, fecha, montos e IGV no "
                                                   "se editan. Para corregirlo emite una nota de crédito."},
                            status_code=409)
    if len(items) == len(previos):
        for nuevo, viejo in zip(items, previos):
            if (nuevo.get("producto_nombre") != viejo.get("producto_nombre")
                    or (nuevo.get("member_id") or "") != (viejo.get("member_id") or "")) and not emitido:
                continue     # es otra línea (otro producto u otra persona): no hereda los vínculos de la anterior
            # El formulario no manda todo: estas FK y la foto tributaria no se pierden al editar.
            for clave in ("evento_id", "orden_id", "postulante_id", "tipo_producto", "cuota_numero", "codigo_sunat",
                          "producto_id", "descuento_motivo", "tipo_afectacion", "tasa_igv") + (("nc_id",) if viejo.get("postulante_id") else ()):
                if clave in viejo and not nuevo.get(clave):
                    nuevo[clave] = viejo[clave]
            if emitido:     # lo que vio SUNAT, tal cual
                nuevo["producto_nombre"] = viejo.get("producto_nombre", "")
                for clave in ("tipo_afectacion", "tasa_igv"):
                    if clave in viejo:
                        nuevo[clave] = viejo[clave]
                    else:
                        nuevo.pop(clave, None)
    if not emitido:
        error_ingreso = pdb.validar_lineas_de_ingreso([i for i in items if not i.get("nc_id")], comprobante_id)
        if error_ingreso:
            return JSONResponse({"ok": False, "error": error_ingreso}, status_code=409)
    marcas = {(it.get("payment_id"), it.get("tipo_pago"), it.get("cuota_numero")): it["nc_id"]
              for it in previos if it.get("nc_id") and it.get("payment_id")}
    empresa = data.get("empresa", "").strip()
    cuotas_credito, errores_credito = _cuotas_del_formulario(data, data.get("tipo", "boleta"),
                                                             data.get("fecha_emision", ""), data.get("monto_total"))
    if errores_credito:
        return JSONResponse({"ok": False, "error": " ".join(errores_credito)}, status_code=422)
    if emitido:
        # SUNAT ya tiene sus cuotas: se conservan las fechas y montos, y lo que ya se cobró.
        antes = forma_pago.cuotas_de(actual_completo)
        cambio = [(c["monto"], c["fecha_venc"]) for c in antes] != [(c["monto"], c["fecha_venc"]) for c in cuotas_credito]
        if cambio and (antes or cuotas_credito):
            return JSONResponse({"ok": False, "error": "La forma de pago y las cuotas de un comprobante en SUNAT no se "
                                                       "editan aquí."}, status_code=409)
        cuotas_credito = antes
    else:   # portal SOL: si las cuotas son las mismas, conservan lo ya cobrado (el formulario no lo trae)
        antes = forma_pago.cuotas_de(actual_completo)
        if [(c["monto"], c["fecha_venc"]) for c in antes] == [(c["monto"], c["fecha_venc"]) for c in cuotas_credito]:
            cuotas_credito = antes
    fecha_vencimiento = cuotas_credito[-1]["fecha_venc"] if cuotas_credito else ""

    fields = {
        "numero":            data.get("numero", ""),
        "tipo":              data.get("tipo", "boleta"),
        "fecha_emision":     data.get("fecha_emision", ""),
        "empresa":           empresa,
        "concepto":          data.get("concepto", ""),
        "monto_total":       _safe_float(data.get("monto_total"), 0),
        "medio_pago":        data.get("medio_pago", ""),
        "fecha_pago":        data.get("fecha_pago", ""),
        "fecha_vencimiento": fecha_vencimiento,
        "cuotas_credito":    cuotas_credito,
        "items":             items,
    }
    # El banco de origen y la operación de la constancia no van a SUNAT: se anotan o corrigen cuando sea
    if "banco_origen" in data and (not data["banco_origen"] or data["banco_origen"] in catalogos.get_catalogo("bancos")):
        fields["banco_origen"] = data["banco_origen"] or ""
    from webapp import ingresos as _ingresos
    if "constancias" in data or cuotas_credito:
        try:
            fields["constancias"] = [] if cuotas_credito else _ingresos.limpiar_constancias(
                data["constancias"], fields["monto_total"], fields["fecha_pago"] or fields["fecha_emision"] or "")
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    # La orden de compra va en el XML: una vez en SUNAT no se cambia.
    if "orden_compra" in data and not emitido:
        fields["orden_compra"] = str(data.get("orden_compra") or "").strip()[:20]
    if "empresa_ruc" in data and not en_sunat:
        fields["ruc_empresa"] = "".join(ch for ch in str(data.get("empresa_ruc") or "") if ch.isdigit())[:11]
    if "empresa_id" in data and not en_sunat:
        fields["empresa_id"] = str(data.get("empresa_id") or "")
    if not cuotas_credito:
        fields["estado_credito"] = ""
    if items:
        _resolve_payment_ids(items)
        for it in items:
            clave = (it.get("payment_id"), it.get("tipo_pago"), it.get("cuota_numero"))
            if clave in marcas:
                it["nc_id"] = marcas[clave]
        fields["items"] = items
        fields["socios"] = list({it["member_id"] for it in items if it.get("member_id")})
        prod_names = list({it.get("producto_nombre", "") for it in items if it.get("producto_nombre")})
        fields["producto_nombre"] = prod_names[0] if len(prod_names) == 1 else ", ".join(sorted(prod_names))
    else:
        fields["producto_nombre"] = data.get("producto_nombre", "")
    if cuotas_credito and fields["numero"] and fields.get("fecha_vencimiento"):
        from bson import ObjectId as _ObjId
        existing = pdb.comprobantes_col.find_one({"_id": _ObjId(comprobante_id)}, {"estado_credito": 1})
        if not (existing and existing.get("estado_credito")):
            fields["estado_credito"] = "pendiente"

    pdb.update_comprobante(comprobante_id, fields)
    if not en_sunat:       # se vuelve a poner al emitir, con la empresa que quede
        pdb.comprobantes_col.update_one({"_id": _oid(comprobante_id)}, {"$unset": {"razon_social": ""}})
    # Un borrador nunca marca pagos: lo hace al emitirse (plataforma) o al ponerle su número (SOL)
    borrador = not fields["numero"] or (actual.get("estado") == "pre_registrado"
                                        and (actual.get("sunat_estado") or actual.get("origen_emision") == "plataforma"))
    if items and not borrador:
        pdb.sync_comprobante_to_payments(
            items=items,
            numero=fields["numero"],
            tipo=fields["tipo"],
            fecha_emision=fields["fecha_emision"],
            empresa=empresa,
            comprobante_id=comprobante_id,
            medio_pago=fields.get("medio_pago", ""),
            fecha_pago=fields.get("fecha_pago", ""),
            corregido={k for k in ("medio_pago", "fecha_pago", *(("banco_origen",) if "banco_origen" in fields else ())) if (fields.get(k) or "") != (actual.get(k) or "")},
        )
        if any(c.get("estado") != "pagado" for c in cuotas_credito or []):   # al crédito y sin cobrar: lo debe la empresa
            pdb.sync_comp_credito_to_payments(comprobante_id, "debe")
    from webapp import consulta_documento
    await _en_hilo(consulta_documento.completar_ficha, comprobante_id)
    if fields.get("constancias"):
        _ingresos.ligar_constancias(comprobante_id)

    return {"ok": True, "aviso": _ingresos.constancia_repetida(fields.get("constancias"), comprobante_id)}


@app.post("/comprobantes/{comprobante_id}/descartar-borrador")
async def comprobante_descartar_borrador(comprobante_id: str):
    """Quita un borrador que ya fue emitido con otro registro. Solo actúa sobre borradores: un
    comprobante emitido no se toca por esta vía."""
    b = pdb.comprobantes_col.find_one({"_id": _oid(comprobante_id)}, {"estado": 1, "sunat_estado": 1})
    if not b or b.get("estado") != "pre_registrado" or b.get("sunat_estado") in ("por_verificar", "enviando"):
        return RedirectResponse("/comprobantes?error=" + _quote("Solo se pueden descartar borradores."), status_code=303)
    pdb.delete_comprobante(comprobante_id)
    return RedirectResponse("/comprobantes?ok=" + _quote("Borrador descartado."), status_code=303)


@app.post("/comprobantes/{comprobante_id}/eliminar-registro")
def comprobante_eliminar_registro(comprobante_id: str, request: Request):
    """Elimina un registro anulado que nunca llegó a SUNAT (registro equivocado o duplicado). Acción «billing.eliminar»;
    queda copia en `comprobantes_eliminados`."""
    if not auth.puede_req(request, "billing.eliminar"):
        return _sin_accion("billing.eliminar")
    try:
        comp = pdb.eliminar_registro_comprobante(comprobante_id, request.session.get("user_email", ""))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
    return {"ok": True, "mensaje": f"Registro {comp.get('numero') or 'sin número'} eliminado."}


@app.post("/comprobantes/{comprobante_id}/delete")
async def comprobante_delete(comprobante_id: str, request: Request):
    """Anula en la plataforma. Lo aceptado por SUNAT desde la plataforma no se anula aquí: nota de crédito o baja.
    Lo emitido en el portal SOL pide el motivo (registro equivocado o baja hecha en SOL) y qué pasa con el pago."""
    comp = pdb.comprobantes_col.find_one({"_id": _oid(comprobante_id)})
    if not comp:
        raise HTTPException(404, "Comprobante no encontrado")
    try:
        data = await request.json()
    except Exception:
        data = {}
    if comp.get("sunat_estado") in ("por_verificar", "enviando"):
        return JSONResponse({"ok": False, "error": "No sabemos si SUNAT lo recibió. Usa «Verificar en SUNAT» antes de "
                                                   "anularlo."}, status_code=409)
    if comp.get("estado") == "pre_registrado" or comp.get("estado") == "anulado":
        pdb.delete_comprobante(comprobante_id)
        return {"ok": True}
    if not auth.puede_req(request, "billing.anular"):   # descartar un borrador sí lo hace quien edita Cobranzas
        return _sin_accion("billing.anular")
    if comp.get("tipo") == "nota_credito":
        if comp.get("sunat_estado") == "emitido":
            return JSONResponse({"ok": False, "error": "Esta nota de crédito está aceptada en SUNAT: no se quita de la "
                                                       "plataforma."}, status_code=409)
        pdb.delete_comprobante(comprobante_id)
        return {"ok": True}
    estado_sunat = comp.get("sunat_estado") or ""
    if estado_sunat == "emitido":
        via = ("una nota de crédito (motivo 01) o, dentro de los 7 días, con la baja"
               if comp.get("tipo") == "factura" else "una nota de crédito (motivo 01)")
        return JSONResponse({"ok": False, "error": f"Está aceptado en SUNAT: no se anula en la plataforma. Anúlalo con {via}."},
                            status_code=409)
    if estado_sunat in ("error", "por_verificar", "enviando"):
        return JSONResponse({"ok": False, "error": "No sabemos si SUNAT lo recibió. Usa «Verificar en SUNAT» antes de "
                                                   "anularlo."}, status_code=409)
    motivo = data.get("motivo") or ""
    efecto = data.get("efecto") or ""
    if motivo not in catalogos.MOTIVOS_ANULAR_REGISTRO:
        return JSONResponse({"ok": False, "error": "Indica por qué se anula."}, status_code=422)
    if efecto not in ("reemplazo", "devolucion"):
        return JSONResponse({"ok": False, "error": "Indica qué pasa con el pago vinculado."}, status_code=422)
    tocados = pdb.delete_comprobante(comprobante_id, efecto, {"motivo": motivo, "usuario": _usuario(request),
                                                              "nota": (data.get("nota") or "").strip()[:300]})
    return {"ok": True, "pagos": len(tocados)}


@app.post("/comprobantes/{comprobante_id}/sync")
async def comprobante_sync(comprobante_id: str):
    from bson import ObjectId as _ObjId
    comp = pdb.comprobantes_col.find_one({"_id": _ObjId(comprobante_id)})
    if not comp:
        raise HTTPException(status_code=404, detail="Comprobante no encontrado")
    items = list(comp.get("items") or [])
    if comp.get("tipo") == "nota_credito" or not items:
        return {"ok": True, "cruce_ok": 0, "cruce_alerts": 0, "cruce_items": [],
                "msg": "Este comprobante no tiene líneas de detalle vinculadas"}

    before = [(it.get("payment_id"), it.get("producto_id")) for it in items]
    _resolve_payment_ids(items)
    if any((it.get("payment_id"), it.get("producto_id")) != b for it, b in zip(items, before)):
        pdb.comprobantes_col.update_one(
            {"_id": _ObjId(comprobante_id)}, {"$set": {"items": items}}
        )

    cruce = pdb.sync_comprobante_to_payments(
        items         = items,
        numero        = comp.get("numero", ""),
        tipo          = comp.get("tipo", "boleta"),
        fecha_emision = comp.get("fecha_emision", ""),
        empresa       = comp.get("empresa", ""),
        comprobante_id = comprobante_id,
        fecha_pago    = comp.get("fecha_pago", ""),
    )
    cruce_ok     = sum(1 for r in cruce if r["status"] == "ok")
    cruce_alerts = sum(1 for r in cruce if r["status"] not in ("ok",))
    return {"ok": True, "cruce_ok": cruce_ok, "cruce_alerts": cruce_alerts, "cruce_items": cruce}


@app.post("/comprobantes/{comprobante_id}/credito/cobrar")
async def comprobante_cobrar(comprobante_id: str, request: Request):
    data = await request.json()
    from webapp.sunat_client import hoy_lima
    fecha_cobro = (data.get("fecha_cobro") or "").strip()[:10] or hoy_lima()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha_cobro):
        return JSONResponse({"ok": False, "error": "Fecha de cobro no válida."}, status_code=422)
    numero = _safe_int(data.get("numero"))
    operacion = str(data.get("operacion") or "").strip()
    from webapp import bancos_bcp as _bbcp, ingresos as _ingresos
    if operacion and not _bbcp.normal_operacion(operacion):
        return JSONResponse({"ok": False, "error": "El N.º de operación no es válido."}, status_code=422)
    try:
        r = pdb.cobrar_cuota_credito(comprobante_id, numero, fecha_cobro)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    aviso = ""
    if operacion:   # la cuota cobrada entra al depósito de esa operación del banco
        try:
            _ingresos.registrar([{"comprobante_id": comprobante_id, "cuota": numero}], fecha_cobro, operacion,
                                _usuario(request))
            from webapp import bancos as _bancos
            _bancos.ligar_operacion(operacion, fecha_cobro)
        except ValueError as e:
            aviso = f"La cuota quedó cobrada, pero no se registró el depósito: {e}"
    return {"ok": True, **r, "aviso": aviso}


# ── Depósitos de ingresos: el N.º de operación del banco en los comprobantes (webapp/ingresos.py) ──

@app.get("/comprobantes/api/operacion")
def comprobantes_api_operacion(op: str = ""):
    from webapp import ingresos as _ingresos
    return {"ok": True, "deposito": _ingresos.por_operacion(op)}


@app.get("/comprobantes/api/abonos")
def comprobantes_api_abonos(comprobante_id: str = "", cuota: str = "", q: str = ""):
    """Abonos del banco para un comprobante: sin texto, los que pueden ser; con texto, por N.º de operación,
    descripción, monto o fecha (webapp/cruce.py)."""
    from webapp import cruce as _cruce
    return _cruce.abonos_para(comprobante_id, cuota, q[:80])


@app.post("/comprobantes/{comprobante_id}/deposito")
async def comprobante_deposito(comprobante_id: str, request: Request):
    from webapp import bancos as _bancos, ingresos as _ingresos
    data = await request.json()
    def _listo(msg):   # la ventana sigue abierta con lo que ya tiene: así se agrega otro depósito sin volver a abrirla
        return {"ok": True, "mensaje": msg, "depositos": _ingresos.de_comprobantes([comprobante_id]).get(comprobante_id, [])}
    # Se eligió el abono en la lista del banco y va entero a este comprobante: se ligan en el acto, por el abono mismo
    mov = _bancos.movimientos_col.find_one({"_id": _bancos._oid(data.get("movimiento_id"))}) if data.get("movimiento_id") else None
    try:
        monto = round(float(str(data.get("monto") or 0).replace(",", "")), 2)
    except ValueError:
        monto = 0.0
    if (mov and (mov.get("conciliacion") or {}).get("estado") != "conciliado" and abs(monto - mov["monto"]) < _bancos.TOLERANCIA
            and str(data.get("operacion") or "").strip() == (mov.get("operacion") or "").strip()
            and not _ingresos.por_operacion(mov.get("operacion") or "")):
        try:
            _bancos.conciliar(str(mov["_id"]), [{"tipo": "comprobante", "id": comprobante_id, "cuota": data.get("cuota"), "monto": monto}],
                              usuario=_usuario(request))
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
        return _listo(f"Ligado con el abono del {mov['fecha'][8:10]}/{mov['fecha'][5:7]} en Bancos.")
    try:
        dep, soltado = _ingresos.registrar(
            [{"comprobante_id": comprobante_id, "cuota": data.get("cuota"), "monto": data.get("monto")}],
            data.get("fecha") or "", data.get("operacion") or "", _usuario(request),
            comision=data.get("comision") if str(data.get("comision") or "").strip() != "" else None,
            cuenta=data.get("cuenta") or "", medio=data.get("medio") or "")
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    n = len({p["comprobante_id"] for p in dep.get("partes") or []})
    msg = f"Depósito N.º {dep['numero']} · operación {dep['operacion']}" + (f" · {n} comprobantes" if n > 1 else "")
    if _bancos.ligar_operacion(dep["operacion"], dep.get("fecha") or ""):
        msg += ". Ligado en Bancos con su abono (misma operación y monto)."
    elif _bancos.abonos_de_operacion(dep["operacion"], dep.get("fecha") or "", conciliados=False):
        banco = _bancos.abonos_de_operacion(dep["operacion"], dep.get("fecha") or "", conciliados=False)[0]["monto"]
        queda = round(banco - float(dep.get("abono") or 0), 2)
        msg += (f". Al abono le quedan S/ {queda:,.2f}: agrega los otros comprobantes que pagó y se ligará solo." if queda > 0 else
                ". En Bancos el abono de esa operación sigue sin ligar: el monto no cuadra.")
    elif soltado:
        msg += ". Su conciliación en Bancos volvió a pendiente: vuelve a ligarla."
    return _listo(msg)


@app.post("/comprobantes/depositos/{deposito_id}/editar")
async def comprobante_deposito_editar(deposito_id: str, request: Request):
    from webapp import ingresos as _ingresos
    data = await request.json()
    try:
        dep, soltado = _ingresos.editar(deposito_id, data, _usuario(request))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    from webapp import bancos as _bancos
    ligado = _bancos.ligar_operacion(dep["operacion"], dep.get("fecha") or "")
    return {"ok": True, "mensaje": f"Depósito N.º {dep['numero']} corregido."
                                   + (" Ligado en Bancos con su abono." if ligado else
                                      " Su conciliación en Bancos volvió a pendiente." if soltado else ""),
            "depositos": next(iter(_ingresos.de_comprobantes([str(p.get("comprobante_id")) for p in (data.get("partes") or [])[:1]]).values()), None)}


@app.post("/comprobantes/depositos/{deposito_id}/quitar")
async def comprobante_deposito_quitar(deposito_id: str, request: Request):
    from webapp import ingresos as _ingresos
    data = await request.json()
    try:
        dep, soltado = _ingresos.quitar(deposito_id, data.get("comprobante_id") or "", data.get("cuota"), _usuario(request))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    from webapp import bancos as _bancos
    ligado = dep.get("estado") == "vigente" and _bancos.ligar_operacion(dep["operacion"], dep.get("fecha") or "")
    return {"ok": True, "mensaje": "Quitado del depósito." + (" Ligado en Bancos con su abono." if ligado else
                                                             " Su conciliación en Bancos volvió a pendiente." if soltado else "")}


# ── SUNAT preflight (validación pre-emisión) ──────────────────────────────────

@app.get("/api/sunat/preflight/{comp_id}")
def sunat_preflight(comp_id: str, request: Request):
    """Validates a comprobante before SUNAT emission. Returns errors/warnings + summary."""
    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")
    from webapp.sunat_client import validate_comprobante

    comp = pdb.get_comprobante_by_id(comp_id)
    if not comp:
        raise HTTPException(404, "Comprobante no encontrado")

    tipo = comp.get("tipo", "boleta")
    member = None
    empresa = None

    if tipo == "boleta":
        socios = comp.get("socios") or []
        if socios:
            member = pdb.get_member(socios[0])
    elif tipo == "factura":
        empresa = pdb.empresa_de_comprobante(comp)

    from webapp import consulta_documento
    comp, rev = consulta_documento.con_nombre_del_dni(comp, member)
    if tipo == "factura" and comp.get("origen_emision") != "sol":
        comp, empresa, rev = consulta_documento.con_razon_social_del_ruc(comp, empresa)
    if comp.get("origen_emision") == "sol":
        return {"errores": ["Este comprobante se emite en el portal SOL. Cuando lo emitas, importa su XML o "
                            "regístralo con su número."], "advertencias": [], "puede_emitir": False,
                "resumen": {"tipo": tipo, "numero": comp.get("numero", "")}}
    if not (comp.get("numero") or "").strip() and tipo in _series_plataforma():
        # Borrador: la plataforma le pondrá el siguiente número y la fecha de hoy al emitir. Se valida (y la ventana
        # muestra) el número y la fecha que tendrá, igual que la vista previa del PDF.
        from webapp.sunat_client import hoy_lima as _hoy_emision
        comp = {**comp, "numero": _siguiente_numero_plataforma(tipo), "fecha_emision": _hoy_emision()}
    ultimo_info = None
    try:
        serie = (comp.get("numero") or "").split("-", 1)[0]
        if serie:
            ultimo_info = pdb.get_ultimo_correlativo_info(serie)
    except Exception:
        pass

    res = validate_comprobante(
        comp, member, empresa,
        ultimo_info["numero"] if ultimo_info else None,
        ultimo_info["ambiente"] if ultimo_info else None,
    )
    ya = [c for c in pdb.pagos_ya_facturados(comp.get("items") or [], excluir_id=comp_id) if not c["borrador"]]
    if ya and comp.get("sunat_estado") not in ("error", "por_verificar", "enviando"):
        res.setdefault("errores", []).insert(0, _texto_ya_facturado(ya))
        res["puede_emitir"] = False
    if rev["estado"] in ("otro", "otra"):
        res.setdefault("errores", []).insert(0, rev["mensaje"])
        res["puede_emitir"] = False
    elif rev.get("mensaje"):
        res.setdefault("advertencias", []).append(rev["mensaje"])
    return res


@app.get("/api/sunat/siguiente-correlativo")
def sunat_siguiente_correlativo(tipo: str = "boleta", request: Request = None):
    """Devuelve el siguiente número de correlativo disponible para una serie."""
    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")
    serie = _series_plataforma().get(tipo, _series_plataforma()["boleta"])
    ultimo_info = pdb.get_ultimo_correlativo_info(serie)
    ultimo = ultimo_info["numero"] if ultimo_info else None
    siguiente = (ultimo + 1) if ultimo is not None else 1
    return {
        "serie":           serie,
        "ultimo":          ultimo,
        "siguiente":       siguiente,
        "numero":          f"{serie}-{siguiente:05d}",
    }


def _siguiente_numero_plataforma(tipo: str) -> str:
    serie = _series_plataforma()[tipo]
    info = pdb.get_ultimo_correlativo_info(serie)
    return f"{serie}-{((info['numero'] if info else 0) + 1):05d}"


# ── SUNAT / APISPERU ──────────────────────────────────────────────────────────

@app.post("/comprobantes/{comp_id}/sunat/emitir")
async def sunat_emitir(comp_id: str, request: Request):
    if not auth.puede_req(request, "billing.emitir"):
        return _sin_accion("billing.emitir")
    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")
    from webapp.sunat_client import emitir_boleta, emitir_factura, check_configured, validate_comprobante, ya_registrado

    if not check_configured():
        return {"ok": False, "error": "Integración SUNAT no configurada. Agrega APISPERU_TOKEN e IPIDET_RUC en .env"}

    comp = pdb.get_comprobante_by_id(comp_id)
    if not comp:
        raise HTTPException(404, "Comprobante no encontrado")
    tipo = comp.get("tipo", "boleta")
    if tipo not in _series_plataforma():
        return {"ok": False, "error": f"Tipo '{tipo}' no soportado para emisión electrónica (solo boleta/factura)"}
    if comp.get("estado") == "anulado":
        return {"ok": False, "error": "No se puede emitir un comprobante anulado"}
    if comp.get("sunat_estado") == "emitido":
        return {"ok": False, "error": "Este comprobante ya fue emitido a SUNAT. Si necesitas anularlo, usa el flujo de anulación."}
    if comp.get("origen_emision") == "sol":
        return {"ok": False, "error": "Este comprobante se emite en el portal SOL: luego importa su XML."}
    numero = (comp.get("numero") or "").strip()
    if numero and comp.get("estado") != "pre_registrado" and not comp.get("origen_emision") and not comp.get("sunat_estado"):
        from webapp.sunat_client import es_serie_plataforma
        if not es_serie_plataforma(numero):
            return {"ok": False, "error": "Este comprobante tiene número del portal SOL: ya está emitido allá."}

    if comp.get("sunat_estado") not in ("error", "por_verificar", "enviando"):
        ya = [c for c in pdb.pagos_ya_facturados(comp.get("items") or [], excluir_id=comp_id) if not c["borrador"]]
        if ya:
            return {"ok": False, "error": _texto_ya_facturado(ya)}

    # Se envió antes y no sabemos si llegó: primero se pregunta a SUNAT, para no emitirlo dos veces.
    if numero and comp.get("sunat_estado") in ("error", "por_verificar", "enviando"):
        v = await _en_hilo(_verificar_en_sunat, comp, _usuario(request))
        if v.get("emitido"):
            return {"ok": True, "verificado": True, "numero": numero,
                    "mensaje": f"SUNAT ya tenía {numero}: quedó registrado como emitido, sin enviarlo de nuevo."}
        if v.get("existe") is None and comp.get("sunat_estado") in ("por_verificar", "enviando"):
            return {"ok": False, "error": "No pudimos confirmar con SUNAT si ya recibió " + numero + ". " +
                                          (v.get("mensaje") or "") + " Vuelve a intentarlo en unos minutos."}

    # El nombre de una boleta es el de su DNI: con otro no sale (una vez en SUNAT ya no se corrige).
    if tipo == "boleta":
        from webapp import consulta_documento
        socio_rev = pdb.get_member(comp["socios"][0]) if comp.get("socios") else None
        comp, rev = await _en_hilo(consulta_documento.con_nombre_del_dni, comp, socio_rev)
        if rev["estado"] == "otro":
            return {"ok": False, "error": rev["mensaje"]}
        if rev["estado"] == "parecido":
            pdb.comprobantes_col.update_one({"_id": _oid(comp_id)}, {"$set": {"destinatario_nombre": rev["oficial"]}})

    empresa_pre = None
    if tipo == "factura":      # lo mismo con la empresa: la razón social es la de su RUC
        from webapp import consulta_documento
        comp, empresa_pre, rev = await _en_hilo(consulta_documento.con_razon_social_del_ruc, comp, pdb.empresa_de_comprobante(comp))
        if rev["estado"] == "otra":
            return {"ok": False, "error": rev["mensaje"]}
        if comp.get("razon_social"):
            pdb.comprobantes_col.update_one({"_id": _oid(comp_id)}, {"$set": {"razon_social": comp["razon_social"]}})

    if not pdb.reservar_emision(comp_id):
        return {"ok": False, "error": "Este comprobante ya se está enviando a SUNAT. Espera y vuelve a cargar la página."}
    try:
        borrador = comp.get("estado") == "pre_registrado"
        if not numero:
            # La plataforma numera al emitir: el siguiente de su serie, nunca escrito a mano.
            numero = _siguiente_numero_plataforma(tipo)
            if pdb.numero_ocupado(tipo, numero, excluir_id=comp_id):
                return {"ok": False, "error": f"{numero} ya está tomado. Vuelve a intentarlo."}
            from webapp.sunat_client import hoy_lima
            comp["numero"] = numero
            comp["fecha_emision"] = hoy_lima()
            pdb.update_comprobante(comp_id, {"numero": numero, "fecha_emision": comp["fecha_emision"],
                                             "origen_emision": "plataforma", "sunat_estado": "enviando"})

        member_pre = None
        if tipo == "boleta":
            socios = comp.get("socios") or []
            member_pre = pdb.get_member(socios[0]) if socios else None
        ultimo = None
        try:
            ultimo = pdb.get_ultimo_correlativo_emitido_excepto(numero, comp_id)
        except Exception:
            pass
        val = validate_comprobante(comp, member_pre, empresa_pre, ultimo)
        if not val["puede_emitir"]:
            if borrador and comp.get("sunat_estado") != "error":
                pdb.update_comprobante(comp_id, {"numero": "", "sunat_estado": ""})   # libera el número
            return {"ok": False, "error": "Validación fallida: " + " | ".join(val["errores"])}

        impuestos = {k: v for k, v in tributos.resumen(comp).items() if k not in ("sin_definir", "descuadre")}
        pdb.update_comprobante(comp_id, {"sunat_estado": "enviando", "origen_emision": "plataforma"})
        if tipo == "boleta":
            resultado = await _en_hilo(emitir_boleta, comp, member_pre)
        else:
            resultado = await _en_hilo(emitir_factura, comp, empresa_pre)

        if not resultado["ok"] and (resultado.get("sin_respuesta") or ya_registrado(resultado)):
            # Se cortó o SUNAT dice que ya lo tiene: se le pregunta antes de dejar reintentar.
            v = await _en_hilo(_verificar_en_sunat, {**comp, "sunat_estado": "por_verificar"}, _usuario(request))
            if v.get("emitido"):
                return {"ok": True, "verificado": True, "numero": numero,
                        "mensaje": f"La conexión falló, pero SUNAT sí recibió {numero}: quedó registrado como emitido."}
            pdb.update_sunat_estado(comp_id, estado="por_verificar", error=resultado.get("error", ""))
            return {"ok": False, "por_verificar": True,
                    "error": f"No sabemos si SUNAT recibió {numero}. {resultado.get('error', '')} "
                             "No lo emitas en SOL ni con otro número: vuelve a intentarlo y la plataforma consultará "
                             "a SUNAT primero."}
        if resultado["ok"]:
            pdb.update_sunat_estado(
                comp_id, estado="emitido", xml=resultado.get("xml", ""), hash_=resultado.get("hash", ""),
                cdr_code=resultado.get("cdr_code", ""), cdr_desc=resultado.get("cdr_description", ""),
                accepted=resultado.get("accepted", False))
            pdb.comprobantes_col.update_one({"_id": _oid(comp_id)}, {"$set": {"tributos": impuestos}})
            _al_quedar_emitido(comp_id)
            resultado["numero"] = numero
        else:
            pdb.update_sunat_estado(comp_id, estado="error", error=resultado.get("error", ""))
        return resultado
    finally:
        pdb.comprobantes_col.update_one({"_id": _oid(comp_id)}, {"$set": {"emitiendo_at": None}})


def _al_quedar_emitido(comp_id: str) -> None:
    from webapp import consulta_documento
    """Un comprobante de la plataforma que SUNAT aceptó: deja de ser borrador y recién entonces marca sus pagos."""
    comp = pdb.comprobantes_col.find_one({"_id": _oid(comp_id)})
    if not comp:
        return
    cambios = {"origen_emision": "plataforma"}
    era_borrador = comp.get("estado") == "pre_registrado"
    if era_borrador:
        cambios["estado"] = "emitido"
    pdb.comprobantes_col.update_one({"_id": comp["_id"]}, {"$set": cambios})
    if era_borrador and comp.get("items"):
        pdb.sync_comprobante_to_payments(
            items=comp["items"], numero=comp["numero"], tipo=comp["tipo"],
            fecha_emision=comp.get("fecha_emision", ""), empresa=comp.get("empresa", ""),
            comprobante_id=comp_id, medio_pago=comp.get("medio_pago", ""), fecha_pago=comp.get("fecha_pago", ""))
    if era_borrador and forma_pago.cuotas_de(comp):
        pdb.update_comprobante(comp_id, {"estado_credito": comp.get("estado_credito") or "pendiente"})
        pdb.sync_comp_credito_to_payments(comp_id, "debe")
    consulta_documento.completar_ficha(comp_id)
    from webapp import ingresos as _ingresos
    _ingresos.ligar_constancias(comp_id)   # el abono de su constancia ya puede estar en Bancos


def _verificar_en_sunat(comp: dict, usuario: str) -> dict:
    """Consulta a SUNAT (solo lectura) y guarda lo que respondió. Si lo encuentra aceptado y la plataforma no lo
    tenía como emitido (envío cortado), lo deja emitido. Nunca concluye «no existe» por una respuesta ambigua."""
    from webapp.sunat_client import consultar_estado
    r = consultar_estado(comp)
    comp_id = str(comp["_id"])
    pdb.update_comprobante(comp_id, {"sunat_verificacion": {
        "fecha": datetime.now(timezone.utc), "usuario": usuario, "existe": r.get("existe"),
        "aceptado": r.get("accepted"), "cdr_code": r.get("cdr_code", ""),
        "mensaje": (r.get("cdr_description") or r.get("mensaje") or "")[:300]}})
    r["emitido"] = False
    if r.get("existe") and r.get("accepted") and comp.get("sunat_estado") in ("error", "por_verificar", "enviando"):
        pdb.update_sunat_estado(comp_id, estado="emitido", cdr_code=r.get("cdr_code", ""),
                                cdr_desc=r.get("cdr_description", ""), accepted=True)
        _al_quedar_emitido(comp_id)
        r["emitido"] = True
    elif r.get("existe") is True and not r.get("accepted") and comp.get("sunat_estado") in ("por_verificar", "enviando"):
        pdb.update_sunat_estado(comp_id, estado="error", error=r.get("cdr_description") or "Rechazado por SUNAT")
    return r


@app.post("/comprobantes/{comp_id}/sunat/verificar")
async def sunat_verificar(comp_id: str, request: Request):
    """«Verificar en SUNAT»: pregunta si el comprobante existe y está aceptado. Solo lectura en SUNAT."""
    from webapp.sunat_client import check_configured
    if not check_configured():
        return {"ok": False, "error": "Integración SUNAT no configurada."}
    comp = pdb.get_comprobante_by_id(comp_id)
    if not comp or not (comp.get("numero") or "").strip():
        return JSONResponse({"ok": False, "error": "El comprobante no tiene número."}, status_code=400)
    r = await _en_hilo(_verificar_en_sunat, comp, _usuario(request))
    if not r.get("ok"):
        return {"ok": False, "error": r.get("mensaje") or "No se pudo consultar a SUNAT."}
    if r.get("existe"):
        texto = (f"SUNAT tiene {comp['numero']} y está " + ("aceptado" if r.get("accepted") else "rechazado")
                 + (f" (código {r['cdr_code']})" if r.get("cdr_code") else "") + ".")
        if r.get("emitido"):
            texto += " Quedó registrado como emitido."
    elif r.get("existe") is False:
        texto = f"SUNAT no tiene {comp['numero']}: no está emitido en producción."
    else:
        texto = f"SUNAT no devolvió constancia de {comp['numero']}. " + (r.get("mensaje") or "")
    return {"ok": True, "existe": r.get("existe"), "aceptado": r.get("accepted"), "mensaje": texto.strip()}


@app.get("/comprobantes/{comp_id}/pdf")
def comprobante_pdf(comp_id: str, request: Request, previa: str = ""):
    """Genera y devuelve el PDF del comprobante para visualizar/descargar. Con `previa=1`, un borrador de la
    plataforma se ve con el número y la fecha que tendrá al emitirlo hoy, marcado «VISTA PREVIA» (nada se guarda)."""
    from fastapi.responses import Response as _FResp
    from webapp.pdf_builder import build_comprobante_pdf

    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")

    comp = pdb.get_comprobante_by_id(comp_id)
    if not comp:
        raise HTTPException(404, "Comprobante no encontrado")

    if previa and not (comp.get("numero") or "").strip() and comp.get("tipo") in _series_plataforma():
        from webapp.sunat_client import hoy_lima as _hoy_lima
        comp = {**comp, "numero": _siguiente_numero_plataforma(comp["tipo"]), "fecha_emision": _hoy_lima(),
                "_vista_previa": True}
    elif previa:
        comp = {**comp, "_vista_previa": comp.get("sunat_estado") not in ("emitido", "anulado_sunat")}
    if comp.get("_vista_previa") and comp.get("origen_emision") != "sol":      # el nombre con que saldrá: el de su DNI
        from webapp import consulta_documento
        comp, _ = consulta_documento.con_nombre_del_dni(comp, pdb.get_member(comp["socios"][0]) if comp.get("socios") else None)
        comp, _, _ = consulta_documento.con_razon_social_del_ruc(comp, pdb.empresa_de_comprobante(comp))
    info = pdb.get_comprobante_email_info(comp_id) or {}
    socios_info = info.get("socios_info") or []
    pdf_bytes = build_comprobante_pdf(comp, socios_info)

    numero = (comp.get("numero") or comp_id).replace("/", "-")
    return _FResp(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{numero}.pdf"'},
    )


@app.get("/comprobantes/{comp_id}/sunat/xml")
def sunat_download_xml(comp_id: str, request: Request):
    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")
    import base64 as _b64
    from fastapi.responses import Response as _FResponse
    comp = pdb.get_comprobante_by_id(comp_id)
    if not comp:
        raise HTTPException(404, "Comprobante no encontrado")
    xml_raw = comp.get("sunat_xml") or ""
    if not xml_raw:
        raise HTTPException(404, "XML SUNAT no disponible para este comprobante")
    # APISPERU devuelve el XML en base64; intentar decodificar primero
    xml_bytes: bytes
    raw_bytes = xml_raw.encode("utf-8") if isinstance(xml_raw, str) else xml_raw
    try:
        decoded = _b64.b64decode(raw_bytes)
        xml_bytes = decoded if decoded.lstrip().startswith(b"<") else raw_bytes
    except Exception:
        xml_bytes = raw_bytes
    numero = (comp.get("numero") or comp_id).replace("/", "-")
    return _FResponse(
        content=xml_bytes,
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{numero}.xml"'},
    )


@app.post("/comprobantes/{comp_id}/sunat/anular")
async def sunat_anular(comp_id: str, request: Request):
    """Comunicación de baja de una factura de la plataforma. SUNAT responde con un ticket; la factura queda anulada
    recién cuando SUNAT acepta la baja (se consulta en el acto y con «Consultar baja»). Una boleta se anula con nota
    de crédito."""
    if not auth.puede_req(request, "billing.anular"):
        return _sin_accion("billing.anular")
    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")
    from webapp.sunat_client import anular_factura, check_configured, plazo_baja

    if not check_configured():
        return {"ok": False, "error": "Integración SUNAT no configurada. Agrega APISPERU_TOKEN e IPIDET_RUC en .env"}
    comp = pdb.get_comprobante_by_id(comp_id)
    if not comp:
        raise HTTPException(404, "Comprobante no encontrado")
    if comp.get("sunat_estado") != "emitido":
        return {"ok": False, "error": "Solo se da de baja una factura que la plataforma emitió y SUNAT aceptó."}
    if comp.get("tipo") != "factura":
        return {"ok": False, "error": "Una boleta se anula con una nota de crédito (motivo 01)."}
    baja = comp.get("sunat_baja") or {}
    if baja.get("estado") == "en_proceso":
        return await sunat_consultar_baja(comp_id, request)
    fuera = plazo_baja(comp)
    if fuera:
        return {"ok": False, "error": fuera}
    data = await request.json()
    motivo = (data.get("motivo") or "ERROR EN EMISION").strip().upper()[:100]
    efecto = data.get("efecto") or ""
    if efecto not in ("reemplazo", "devolucion"):
        return {"ok": False, "error": "Indica qué pasa con el pago: se emitirá otro comprobante o se devolvió el dinero."}
    from webapp.sunat_client import hoy_lima
    hoy = hoy_lima()
    # Número de la comunicación: RA-AAAAMMDD-N, correlativo del día.
    correlativo = pdb.comprobantes_col.count_documents({"sunat_baja.fecha_comunicacion": hoy}) + 1
    resultado = await _en_hilo(anular_factura, comp, str(correlativo), motivo)
    if not resultado["ok"]:
        return resultado
    pdb.update_comprobante(comp_id, {"sunat_baja": {
        "ticket": resultado["ticket"], "correlativo": correlativo, "fecha_comunicacion": hoy, "motivo": motivo,
        "efecto": efecto, "estado": "en_proceso", "usuario": _usuario(request), "enviada_at": datetime.now(timezone.utc)}})
    await asyncio.sleep(3)     # SUNAT suele resolverla en segundos
    return await sunat_consultar_baja(comp_id, request)


@app.post("/comprobantes/{comp_id}/sunat/baja/consultar")
async def sunat_consultar_baja(comp_id: str, request: Request):
    """Pregunta a SUNAT por el ticket de la baja. Aceptada → la factura queda anulada y se aplica el efecto elegido
    en los pagos. Rechazada → la factura sigue vigente (corregir con nota de crédito)."""
    from webapp.sunat_client import consultar_baja
    comp = pdb.get_comprobante_by_id(comp_id)
    baja = (comp or {}).get("sunat_baja") or {}
    if not baja.get("ticket"):
        return {"ok": False, "error": "Esta factura no tiene una baja enviada."}
    if baja.get("estado") in ("aceptada", "rechazada"):
        return {"ok": baja["estado"] == "aceptada", "estado": baja["estado"], "mensaje": baja.get("mensaje", ""),
                "error": "" if baja["estado"] == "aceptada" else "SUNAT rechazó la baja: " + baja.get("mensaje", "")}
    r = await _en_hilo(consultar_baja, baja["ticket"])
    if not r.get("ok"):
        return {"ok": False, "error": r.get("mensaje") or "No se pudo consultar la baja.", "estado": "en_proceso"}
    baja.update(estado=r["estado"], cdr_code=r.get("cdr_code", ""), mensaje=r.get("mensaje", ""),
                consultada_at=datetime.now(timezone.utc))
    pdb.update_comprobante(comp_id, {"sunat_baja": baja})
    if r["estado"] == "aceptada":
        pdb.update_comprobante(comp_id, {"sunat_estado": "anulado_sunat"})
        pdb.delete_comprobante(comp_id, baja.get("efecto") or "reemplazo",
                               {"motivo": "baja_sunat", "usuario": baja.get("usuario", ""), "nota": baja.get("motivo", "")})
        return {"ok": True, "estado": "aceptada", "mensaje": "SUNAT aceptó la baja: la factura quedó anulada."}
    if r["estado"] == "rechazada":
        return {"ok": False, "estado": "rechazada",
                "error": "SUNAT rechazó la baja: " + (r.get("mensaje") or "") + " La factura sigue vigente; "
                         "anúlala con una nota de crédito."}
    return {"ok": True, "estado": "en_proceso",
            "mensaje": "SUNAT recibió la baja y la está procesando. Consulta en unos minutos con «Consultar baja»."}


# ── Notas de crédito ──────────────────────────────────────────────────────────

def _lineas_de(data: dict) -> list | None:
    lineas = data.get("lineas")
    if lineas is None:
        return None
    try:
        return [int(i) for i in lineas]
    except (TypeError, ValueError):
        raise HTTPException(400, "Líneas no válidas")


@app.get("/api/comprobantes/{comp_id}/nota-credito")
def api_nota_credito_info(comp_id: str, request: Request):
    """Datos para el formulario de nota de crédito. Acepta el id del comprobante o de una nota
    (en ese caso devuelve la nota y su original, para definir el efecto pendiente)."""
    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")
    nota = None
    doc = pdb.get_comprobante_by_id(comp_id) if _oid_valido(comp_id) else None
    if not doc:
        raise HTTPException(404, "Comprobante no encontrado")
    if doc.get("tipo") == "nota_credito":
        nota = {k: doc.get(k) for k in ("numero", "fecha_emision", "motivo_codigo", "motivo", "monto_total",
                                        "efecto_pago", "doc_ref_numero", "lineas_ref")}
        nota["id"] = doc["_id"]
        nota["sin_vincular"] = not doc.get("doc_ref_id")
        nota["items"] = doc.get("items") or []
        if not doc.get("doc_ref_id"):
            return {"nota": nota, "original": None}
        comp_id = doc["doc_ref_id"]
    original = pdb.info_para_nota_credito(comp_id)
    if not original:
        raise HTTPException(404, "Comprobante no encontrado")
    sunat = None
    if original["sunat_emitido"] and not nota:
        from webapp.sunat_client import serie_nota_credito
        serie = serie_nota_credito(original["numero"].split("-", 1)[0])
        ultimo = pdb.get_ultimo_correlativo_emitido_nc(serie)
        sunat = {"serie": serie, "numero": f"{serie}-{(ultimo or 0) + 1:05d}"}
    return {
        "original": original, "nota": nota, "sunat": sunat,
        "motivos": catalogos.MOTIVOS_NOTA_CREDITO,
        "efectos": catalogos.EFECTOS_NOTA_CREDITO,
        "sugeridos": catalogos.EFECTO_NC_SUGERIDO,
        "hoy": _date_cls.today().isoformat(),
    }


@app.post("/comprobantes/{comp_id}/nota-credito")
async def comprobante_nota_credito(comp_id: str, request: Request):
    """Registra una nota de crédito sobre el comprobante.
    modo «manual»: ya se emitió en SUNAT (portal SOL); se registra con su número.
    modo «sunat»: la plataforma la emite por APISPERU (solo si el original salió por aquí)."""
    if not auth.puede_req(request, "billing.anular"):
        return _sin_accion("billing.anular")
    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")
    data = await request.json()
    original = pdb.get_comprobante_by_id(comp_id) if _oid_valido(comp_id) else None
    if not original:
        raise HTTPException(404, "Comprobante no encontrado")
    modo = data.get("modo") or "manual"
    motivo_codigo = str(data.get("motivo_codigo") or "")
    motivo = (data.get("motivo") or "").strip()
    monto = _safe_float(data.get("monto"), 0)
    efecto = data.get("efecto") or ""
    if not efecto:
        return {"ok": False, "error": "Elige qué pasa con la cobranza"}
    lineas = _lineas_de(data)
    from webapp.sunat_client import hoy_lima
    fecha = (data.get("fecha_emision") or "").strip() or hoy_lima()
    sunat_campos = None
    numero = (data.get("numero") or "").strip().upper()

    if modo == "sunat":
        from webapp.sunat_client import emitir_nota_credito, serie_nota_credito, check_configured
        from config.settings import SUNAT_ENVIRONMENT
        if not check_configured():
            return {"ok": False, "error": "Integración SUNAT no configurada."}
        if original.get("sunat_estado") != "emitido":
            return {"ok": False, "error": "Este comprobante no se emitió desde la plataforma. "
                                         "Emite la nota en el portal de SUNAT y regístrala con su número."}
        # Valida antes de enviar a SUNAT: lo que SUNAT acepta ya no se puede deshacer.
        if tributos.resumen(original).get("gravadas") and not catalogos.get_facturacion().get("emitir_gravados"):
            return {"ok": False, "error": "La emisión con IGV no está habilitada. Emite la nota en el portal SOL y regístrala con su número."}
        if tributos.resumen(original).get("sin_definir"):
            return {"ok": False, "error": "El comprobante original no tiene definido su IGV."}
        info = pdb.info_para_nota_credito(comp_id)
        if motivo_codigo not in catalogos.MOTIVOS_NOTA_CREDITO:
            return {"ok": False, "error": "Elige el motivo de la nota de crédito"}
        if monto <= 0 or monto > info["saldo"] + 0.009:
            return {"ok": False, "error": f"El monto debe ser mayor a cero y no superar S/ {info['saldo']:.2f}"}
        serie = serie_nota_credito(original["numero"].split("-", 1)[0])
        numero = f"{serie}-{(pdb.get_ultimo_correlativo_emitido_nc(serie) or 0) + 1:05d}"
        member = pdb.get_member((original.get("socios") or [None])[0]) if original.get("tipo") == "boleta" and original.get("socios") else None
        empresa = pdb.empresa_de_comprobante(original) if original.get("tipo") == "factura" else None
        resultado = emitir_nota_credito(original, {
            "numero": numero, "fecha_emision": fecha, "motivo_codigo": motivo_codigo,
            "motivo": motivo or catalogos.MOTIVOS_NOTA_CREDITO[motivo_codigo], "monto": monto, "lineas_idx": lineas,
        }, member, empresa)
        if not resultado.get("ok"):
            return {"ok": False, "error": "SUNAT no aceptó la nota: " + (resultado.get("error") or "")}
        sunat_campos = {
            "sunat_estado": "emitido", "sunat_xml": resultado.get("xml", ""), "sunat_hash": resultado.get("hash", ""),
            "sunat_cdr_code": resultado.get("cdr_code", ""), "sunat_cdr_desc": resultado.get("cdr_description", ""),
            "sunat_accepted": resultado.get("accepted", False), "sunat_error": "",
            "sunat_emitido_at": datetime.now(timezone.utc), "sunat_ambiente": SUNAT_ENVIRONMENT,
        }

    try:
        nc_id, tocados = pdb.registrar_nota_credito(
            comp_id, numero=numero, fecha_emision=fecha, motivo_codigo=motivo_codigo, motivo=motivo,
            monto=monto, lineas_idx=lineas, efecto=efecto, origen=modo, sunat=sunat_campos,
            validar_saldo=modo != "sunat",
        )
    except ValueError as e:
        if sunat_campos:
            # SUNAT ya la aceptó: no se puede perder. Se registra sin validar y se avisa.
            nc_id, tocados = pdb.registrar_nota_credito(
                comp_id, numero=numero, fecha_emision=fecha, motivo_codigo=motivo_codigo, motivo=motivo,
                monto=monto, lineas_idx=lineas, efecto="", origen=modo, sunat=sunat_campos, validar_saldo=False)
            return {"ok": True, "id": nc_id, "numero": numero, "pagos": [],
                    "aviso": f"SUNAT aceptó la nota, pero no se aplicó su efecto: {e}"}
        return {"ok": False, "error": str(e)}
    return {"ok": True, "id": nc_id, "numero": numero, "pagos": tocados}


@app.post("/comprobantes/{nc_id}/nota-credito/efecto")
async def nota_credito_efecto(nc_id: str, request: Request):
    """Define qué pasa con la cobranza en una nota que quedó pendiente (importada por XML)."""
    if not auth.puede_req(request, "billing.anular"):
        return _sin_accion("billing.anular")
    if not request.session.get("user_email"):
        raise HTTPException(401, "No autenticado")
    if not _oid_valido(nc_id):
        raise HTTPException(404, "Nota no encontrada")
    data = await request.json()
    try:
        tocados = pdb.aplicar_efecto_nota_credito(nc_id, data.get("efecto") or "", _lineas_de(data))
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "pagos": tocados}


# ── Campañas por lotes ────────────────────────────────────────────────────────

@app.post("/campanas/crear")
async def campana_crear(request: Request):
    data          = await request.json()
    asunto        = (data.get("asunto") or "").strip()
    cuerpo        = (data.get("cuerpo") or "").strip()
    fuente        = (data.get("fuente") or "socios").strip()
    filtros       = data.get("filtros", {})
    destinatarios = data.get("destinatarios", [])
    disclaimer    = data.get("disclaimer", True)
    if not asunto or not cuerpo:
        return JSONResponse({"error": "Asunto y cuerpo son obligatorios."}, status_code=422)
    if not destinatarios:
        return JSONResponse({"error": "Sin destinatarios."}, status_code=422)
    if fuente == "socios":
        _, error = _revisar_envio_socios(asunto, cuerpo, destinatarios, _periodo_de_filtros(filtros))
    else:
        error = ("El mensaje todavía tiene un [COMPLETAR: …]. Reemplázalo por el dato antes de enviar."
                 if vcorreo.falta_completar(asunto, cuerpo) else "")
    if error:
        return JSONResponse({"error": error}, status_code=422)
    campana_id = pdb.create_campana(asunto, cuerpo, fuente, filtros, destinatarios, disclaimer)
    return {"ok": True, "id": campana_id}


@app.get("/comunicaciones/campanas", response_class=HTMLResponse)
def campanas_list(request: Request):
    campanas = pdb.get_campanas()
    return templates.TemplateResponse(request, "campanas.html", _ctx(request, campanas=campanas))


@app.get("/comunicaciones/campanas/{campana_id}", response_class=HTMLResponse)
def campana_detalle(request: Request, campana_id: str):
    campana = pdb.get_campana(campana_id)
    if not campana:
        raise HTTPException(status_code=404, detail="Campaña no encontrada")
    return templates.TemplateResponse(request, "campana_detalle.html", _ctx(request, campana=campana))


@app.post("/campanas/{campana_id}/enviar-lote")
async def campana_enviar_lote(request: Request, campana_id: str):
    if not auth.puede_req(request, "comunicaciones.enviar"):
        return _sin_accion("comunicaciones.enviar")
    from bson import ObjectId
    from datetime import datetime, timezone
    data = await request.json()
    n    = max(1, min(int(data.get("n", 250)), 1000))

    campana = pdb.get_campana(campana_id)
    if not campana:
        return JSONResponse({"error": "Campaña no encontrada"}, status_code=404)
    if campana["estado"] == "completada":
        return JSONResponse({"error": "Campaña ya completada."}, status_code=400)

    pendientes = [d for d in campana["destinatarios"] if d["estado"] == "pendiente"][:n]
    if not pendientes:
        return JSONResponse({"error": "No hay destinatarios pendientes."}, status_code=400)

    ahora_iso  = datetime.now(timezone.utc).isoformat()
    enviados_ok = 0
    fallidos_n  = 0
    es_socios  = (campana.get("fuente") or "socios") == "socios"
    if es_socios:  # la campaña guarda el member_id en «id»
        pendientes = [{**d, "member_id": d.get("id", "")} for d in pendientes]
    valores    = (vcorreo.contexto([d["member_id"] for d in pendientes],
                                   _periodo_de_filtros(campana.get("filtros")))
                  if es_socios else {})
    # Quien pagó desde que se armó la campaña ya no recibe un aviso de deuda.
    ya_pagaron = ({d.get("email") for d in vcorreo.sin_deuda(pendientes, valores, campana["asunto"], campana["cuerpo"])}
                  if es_socios else set())
    retirados  = pdb.retirados_de([d["member_id"] for d in pendientes]) if es_socios else set()

    for d in pendientes:
        email    = d.get("email", "")
        if es_socios and d["member_id"] in retirados:
            fallidos_n += 1
            pdb.campanas_col.update_one(
                {"_id": ObjectId(campana_id)},
                {"$set": {"destinatarios.$[el].estado": "fallido",
                          "destinatarios.$[el].error": "No se envió: ya no es asociado"},
                 "$inc": {"fallidos": 1}},
                array_filters=[{"el.email": email, "el.estado": "pendiente"}],
            )
            continue
        if email in ya_pagaron:
            fallidos_n += 1
            pdb.campanas_col.update_one(
                {"_id": ObjectId(campana_id)},
                {"$set": {"destinatarios.$[el].estado": "fallido",
                          "destinatarios.$[el].error": "No se envió: ya no tiene deuda en el período"},
                 "$inc": {"fallidos": 1}},
                array_filters=[{"el.email": email, "el.estado": "pendiente"}],
            )
            continue
        nombre   = d.get("nombre", "") or "asociado/a"
        apellido = d.get("apellido", "")
        if es_socios:
            v = valores.get(d["member_id"])
            asunto_p = vcorreo.sustituir(campana["asunto"], d, v)
            cuerpo_p = vcorreo.sustituir(campana["cuerpo"], d, v)
        else:
            asunto_p = campana["asunto"].replace("{{nombre}}", nombre).replace("{{apellido}}", apellido)
            # Los datos de Público los escriben terceros: van como texto, nunca como HTML.
            cuerpo_p = (campana["cuerpo"].replace("{{nombre}}", _html_escape(nombre))
                        .replace("{{apellido}}", _html_escape(apellido)))
        html_body = mailer._base_html(
            f'<div style="color:#475569;line-height:1.7">{mailer._render_body(cuerpo_p)}</div>',
            disclaimer=campana.get("disclaimer", True),
        )
        try:
            # send_email no devuelve nada: si el envío falla, lanza una excepción.
            await mailer.send_email(email, asunto_p, html_body)
            enviados_ok += 1
            pdb.campanas_col.update_one(
                {"_id": ObjectId(campana_id)},
                {"$set": {"destinatarios.$[el].estado": "enviado",
                           "destinatarios.$[el].enviado_at": ahora_iso},
                 "$inc": {"enviados": 1}},
                array_filters=[{"el.email": email, "el.estado": "pendiente"}],
            )
        except Exception as exc:
            fallidos_n += 1
            pdb.campanas_col.update_one(
                {"_id": ObjectId(campana_id)},
                {"$set": {"destinatarios.$[el].estado": "fallido",
                           "destinatarios.$[el].error": str(exc)},
                 "$inc": {"fallidos": 1}},
                array_filters=[{"el.email": email, "el.estado": "pendiente"}],
            )

    campana_upd = pdb.get_campana(campana_id)
    pendientes_restantes = sum(1 for d in campana_upd["destinatarios"] if d["estado"] == "pendiente")
    nuevo_estado = "completada" if pendientes_restantes == 0 else "en_progreso"
    pdb.campanas_col.update_one(
        {"_id": ObjectId(campana_id)},
        {"$set": {"estado": nuevo_estado, "updated_at": datetime.now(timezone.utc)}},
    )
    return {"ok": True, "enviados": enviados_ok, "fallidos": fallidos_n,
            "pendientes": pendientes_restantes, "estado": nuevo_estado}


@app.post("/campanas/{campana_id}/delete")
async def campana_delete(campana_id: str):
    pdb.delete_campana(campana_id)
    return RedirectResponse("/comunicaciones/campanas", status_code=303)


# ── Comunicaciones ────────────────────────────────────────────────────────────

@app.get("/comunicaciones", response_class=HTMLResponse)
def comunicaciones(
    request: Request,
    pre_member_id: str = "",
    from_members:  str = "",
    # params forwarded from /members when from_members=1
    search:        str = "",
    estado:        str = "",
    pago:          str = "",
    ubicacion:     str = "",
    tipo_socio:    str = "",
    email_est:     str = "",
    tiene_dni:     str = "",
    tiene_celular: str = "",
    alt_email_est: str = "",
    ingreso_web:   str = "",
):
    history     = pdb.get_comunicaciones_history()
    titulos     = pdb.get_member_titulos()
    from webapp import conexion_web
    ubicaciones = pdb.get_member_ubicaciones()
    empresas    = pdb.get_companies()

    pre_member        = None
    pre_destinatarios = []

    if from_members:
        docs = pdb.get_members_export(
            search=search, estado=estado, pago=pago, ubicacion=ubicacion,
            tipo_socio=tipo_socio, email_est=email_est,
            tiene_dni=tiene_dni, tiene_celular=tiene_celular,
            alt_email_est=alt_email_est, ingreso_web=ingreso_web,
        )
        for m in docs:
            emails = m.get("emails", [])
            email = pdb.correo_principal({"emails": emails})
            if not email:
                continue
            pago_m = m.get("pago_actual") or {}
            pre_destinatarios.append({
                "member_id":   m["member_id"],
                "nombre":      f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip(),
                "email":       email,
                "titulo":      m.get("titulo", ""),
                "ubicacion":   m.get("ubicacion", ""),
                "estado_pago": pago_m.get("estado", "") if pago_m else "",
            })

    elif pre_member_id:
        m = pdb.get_member(pre_member_id)   # ?plantilla=<key> la deja elegida (p. ej. el estado de cuenta)
        if m:
            ep = pdb.correo_principal(m)
            if ep:
                pre_member = {
                    "member_id":  m["member_id"],
                    "nombre":     f"{m.get('nombres','')} {m.get('apellidos','')}".strip(),
                    "email":      ep,
                    "titulo":     m.get("titulo", ""),
                    "ubicacion":  m.get("ubicacion", ""),
                    "estado_pago": "",
                }

    return templates.TemplateResponse(request, "comunicaciones.html", _ctx(request,
        history=history, titulos=titulos, ubicaciones=ubicaciones, empresas=empresas,
        pre_member=pre_member,
        pre_destinatarios=pre_destinatarios,
        from_members=from_members,
        variables_correo=vcorreo.VARIABLES,
        ops_web=list(conexion_web.FILTROS.items()),
        # Para segmentar por evento (socios por inscritos/Zoom; Público por zoom_eventos)
        eventos_lista=[{"id": str(e["_id"]), "titulo": e.get("titulo", ""), "fecha": e.get("fecha", "")}
                       for e in pdb.eventos_col.find({"estado": {"$ne": "cancelado"}}, {"titulo": 1, "fecha": 1})
                                               .sort("fecha", -1).limit(80)],
    ))


@app.get("/api/plantillas")
def api_get_plantillas(tipo: str = ""):
    return pdb.get_plantillas(tipo=tipo)


@app.post("/api/plantillas")
async def api_create_plantilla(request: Request):
    data = await request.json()
    nombre = (data.get("nombre") or "").strip()
    asunto = (data.get("asunto") or "").strip()
    cuerpo = (data.get("cuerpo") or "").strip()
    tipo   = (data.get("tipo") or "socios").strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="nombre requerido")
    pid = pdb.create_plantilla(nombre=nombre, asunto=asunto, cuerpo=cuerpo, tipo=tipo)
    return {"ok": True, "id": pid}


@app.post("/api/plantillas/{plantilla_id}/update")
async def api_update_plantilla(plantilla_id: str, request: Request):
    data = await request.json()
    pdb.update_plantilla(
        plantilla_id,
        nombre=data.get("nombre"),
        asunto=data.get("asunto"),
        cuerpo=data.get("cuerpo"),
        tipo=data.get("tipo"),
    )
    return {"ok": True}


@app.post("/api/plantillas/{plantilla_id}/delete")
async def api_delete_plantilla(plantilla_id: str):
    pdb.delete_plantilla(plantilla_id)
    return {"ok": True}


@app.post("/api/comunicaciones/preview")
async def comunicaciones_preview(request: Request):
    data        = await request.json()
    periodo     = data.get("periodo", "")      # vacío = modo padrón (sin filtro de período)
    estados     = data.get("estados_pago", [])
    empresa     = data.get("empresa", "")
    ubicacion   = data.get("ubicacion", "")
    titulo      = data.get("titulo", "")
    centro_trabajo    = data.get("centro_trabajo", "")
    keywords          = data.get("keywords", "")
    excluir_estados   = data.get("excluir_estados_pago", [])
    excluir_empresa   = data.get("excluir_empresa", "")
    excluir_ubicacion = data.get("excluir_ubicacion", "")
    excluir_titulo    = data.get("excluir_titulo", "")
    excluir_centro    = data.get("excluir_centro_trabajo", "")
    excluir_keywords  = data.get("excluir_keywords", "")
    excluir_ids       = data.get("excluir_ids", [])
    evento_id         = data.get("evento_id", "")
    evento_relacion   = data.get("evento_relacion", "")
    ingreso_web       = data.get("ingreso_web", "")
    if data.get("modo") == "cobranza":
        # Segmento de cobranza sobre los mismos filtros de socio (ubicación, título, centro, evento, excluidos)
        from webapp import cobranza
        base = pdb.get_comunicacion_destinatarios(
            periodo=None, ubicacion=ubicacion, titulo=titulo, centro_trabajo=centro_trabajo, keywords=keywords,
            excluir_ubicacion=excluir_ubicacion, excluir_titulo=excluir_titulo,
            excluir_centro_trabajo=excluir_centro, excluir_keywords=excluir_keywords,
            excluir_ids=excluir_ids or None, evento_id=evento_id, evento_relacion=evento_relacion, ingreso_web=ingreso_web)
        try:
            dias = int(data.get("dias_sin_contacto") if data.get("dias_sin_contacto") not in (None, "") else cobranza.DIAS_SIN_CONTACTO)
            monto_min = float(data.get("monto_min") or 0)
        except (TypeError, ValueError):
            dias, monto_min = cobranza.DIAS_SIN_CONTACTO, 0
        segmento = data.get("segmento") if data.get("segmento") in cobranza.SEGMENTOS else "todos"
        r = cobranza.destinatarios(segmento, max(0, dias), max(0.0, monto_min), base=base)
        return {"total": len(r["destinatarios"]), **r}
    destinatarios = pdb.get_comunicacion_destinatarios(
        periodo=periodo, estados_pago=estados or None,
        empresa=empresa, ubicacion=ubicacion, titulo=titulo,
        centro_trabajo=centro_trabajo, keywords=keywords,
        excluir_estados_pago=excluir_estados or None,
        excluir_empresa=excluir_empresa,
        excluir_ubicacion=excluir_ubicacion,
        excluir_titulo=excluir_titulo,
        excluir_centro_trabajo=excluir_centro,
        excluir_keywords=excluir_keywords,
        excluir_ids=excluir_ids or None,
        evento_id=evento_id, evento_relacion=evento_relacion, ingreso_web=ingreso_web,
    )
    return {"total": len(destinatarios), "destinatarios": destinatarios}


@app.get("/api/cobranza/resumen")
def api_cobranza_resumen(request: Request):
    """Cuánto se debe, por segmento, lo que queda fuera de los envíos y el resultado de las últimas cobranzas."""
    from webapp import cobranza
    return cobranza.resumen()


@app.get("/api/cobranza/socio/{member_id}")
def api_cobranza_socio(request: Request, member_id: str):
    """Estado de cuenta de un socio (ficha, Cobranzas): lo que debe, lo exigible y su último aviso de cobranza."""
    from webapp import cobranza
    c = cobranza.cartera([member_id]).get(member_id) or {"lineas": [], "total": 0, "exigible": 0}
    u = cobranza.ultimo_contacto([member_id]).get(member_id)
    return {**c, "ultimo_contacto": u.isoformat() if u else ""}


@app.get("/api/comunicaciones/excluidos")
def get_excluidos(request: Request):
    return pdb.get_excluidos_comunicaciones()


@app.post("/api/comunicaciones/excluidos/toggle")
async def toggle_excluido(request: Request):
    data = await request.json()
    member_id = data.get("member_id", "").strip()
    excluir   = bool(data.get("excluir", True))
    if not member_id:
        raise HTTPException(status_code=400, detail="member_id requerido")
    pdb.toggle_excluir_comunicaciones(member_id, excluir)
    return {"ok": True, "member_id": member_id, "excluir": excluir}


@app.get("/api/comunicaciones/campanias")
def get_campanias_recientes(request: Request):
    return pdb.get_campanias_recientes(limit=10)


@app.post("/api/comunicaciones/campania-info")
async def get_campania_info(request: Request):
    data   = await request.json()
    nombre = (data.get("nombre") or "").strip()
    return pdb.get_campania_info(nombre)


def _process_inline_images(html: str, imagenesInline: list) -> tuple[str, list]:
    """
    Sustituye data: URLs de imágenes inline por referencias CID.
    Devuelve (html_procesado, inline_attachments).
    inline_attachments contiene {filename, data_b64, mime, content_id}.
    """
    # Brevo no admite CID: cada imagen va por su dirección pública (mailer.imagenes_en_texto, 2026-12-20).
    return mailer.imagenes_en_texto(html, imagenesInline)


def _periodo_de_filtros(filtros: dict | None) -> str | None:
    return ((filtros or {}).get("periodo") or "").strip() or None


def _revisar_envio_socios(asunto: str, cuerpo: str, destinatarios: list, periodo: str | None):
    """(valores por socio, error). Bloquea [COMPLETAR] pendientes y avisos de deuda a quien no debe."""
    if vcorreo.falta_completar(asunto, cuerpo):
        return {}, "El mensaje todavía tiene un [COMPLETAR: …]. Reemplázalo por el dato antes de enviar."
    valores = vcorreo.contexto([d.get("member_id", "") for d in destinatarios], periodo)
    malos = vcorreo.sin_deuda(destinatarios, valores, asunto, cuerpo)
    if malos:
        per = periodo or catalogos.get_periodo_actual()
        nombres = ", ".join(d.get("nombre", "") for d in malos[:5]) + (f" y {len(malos) - 5} más" if len(malos) > 5 else "")
        que = f"la cuota {per}" if "monto" in vcorreo.usadas(asunto, cuerpo) else "nada"
        return valores, (f"El mensaje habla de una deuda, pero {len(malos)} destinatario(s) no deben {que}: "
                         f"{nombres}. Quítalos o filtra por estado «Debe».")
    return valores, ""


def _socio_de_ejemplo() -> str:
    """Un socio activo con deuda vencida, para que la vista previa muestre datos reales aunque aún no se hayan
    elegido destinatarios (el que más debe: así se ven la tabla de deuda y todas las variables llenas)."""
    from webapp import cobranza
    activos = {m["member_id"] for m in pdb.members_col.find(
        {"estado": "activo", "emails": {"$elemMatch": {"estado": "habilitado"}}}, {"member_id": 1})}
    car = cobranza.cartera(list(activos))
    con_deuda = [(c["exigible"], mid) for mid, c in car.items() if c.get("exigible", 0) > 0 and not c.get("solo_fracc_al_dia")]
    return max(con_deuda)[1] if con_deuda else ""


def _valores_muestra(data: dict) -> tuple[dict, dict]:
    """Destinatario y valores para la vista previa y la prueba: el elegido o el primer seleccionado; si no hay
    ninguno y es para socios, un socio real con deuda (nunca etiquetas «variable», que confunden)."""
    periodo = _periodo_de_filtros(data)
    d = data.get("muestra") or {}
    if not d.get("member_id") and data.get("modo") != "publico":
        mid = _socio_de_ejemplo()
        if mid:
            m = pdb.members_col.find_one({"member_id": mid}, {"apellidos": 1, "nombres": 1})
            d = {"member_id": mid, "nombre": f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip(), "ejemplo": True}
    if d.get("member_id"):
        return d, vcorreo.contexto([d["member_id"]], periodo).get(d["member_id"], {})
    return {"nombre": "«nombre»"}, vcorreo.muestra(periodo)


@app.post("/api/comunicaciones/enviar")
async def comunicaciones_enviar(request: Request):
    if not auth.puede_req(request, "comunicaciones.enviar"):
        return _sin_accion("comunicaciones.enviar")
    data          = await request.json()
    asunto        = (data.get("asunto") or "").strip()
    cuerpo        = (data.get("cuerpo") or "").strip()
    plantilla     = data.get("plantilla", "libre")
    destinatarios = data.get("destinatarios", [])
    filtros       = data.get("filtros", {})

    if not asunto or not cuerpo:
        return JSONResponse({"error": "Asunto y mensaje son obligatorios."}, status_code=422)
    if not destinatarios:
        return JSONResponse({"error": "No hay destinatarios seleccionados."}, status_code=422)
    if len(destinatarios) > MAX_BULK_RECIPIENTS:
        return JSONResponse(
            {"error": f"Demasiados destinatarios ({len(destinatarios)}). Máximo {MAX_BULK_RECIPIENTS} por envío. Usa filtros más específicos."},
            status_code=400,
        )
    valores, error = _revisar_envio_socios(asunto, cuerpo, destinatarios, _periodo_de_filtros(filtros))
    if error:
        return JSONResponse({"error": error}, status_code=422)

    disclaimer            = data.get("disclaimer", True)
    plantilla_corporativa = data.get("plantilla_corporativa", True)
    cc_secundario         = bool(data.get("cc_secundario", False))
    attachments_raw       = data.get("attachments", [])
    imagenesInline        = data.get("imagenesInline", [])

    # Si CC secundario está activo, resuelve emails_cc desde la DB en el momento
    # del envío — no confiar en lo que el frontend mandó (puede ser stale si el
    # usuario no refrescó el preview después de modificar emails de un socio).
    if cc_secundario:
        mids = [d.get("member_id") for d in destinatarios if d.get("member_id")]
        if mids:
            from webapp.db import members_col as _mc
            members_map = {
                m["member_id"]: m
                for m in _mc.find({"member_id": {"$in": mids}}, {"member_id": 1, "emails": 1})
            }
            for d in destinatarios:
                mid = d.get("member_id", "")
                if mid in members_map:
                    primary = d.get("email", "")
                    d["emails_cc"] = [
                        e["email"] for e in members_map[mid].get("emails", [])
                        if e.get("estado") == "habilitado" and e.get("email") != primary
                    ]

    mensajes = []
    for d in destinatarios:
        if not d.get("email"):
            continue
        v           = valores.get(d.get("member_id", ""))
        asunto_p    = vcorreo.sustituir(asunto, d, v)
        cuerpo_p    = vcorreo.sustituir(cuerpo, d, v)
        cuerpo_html = mailer._render_body(cuerpo_p)
        full_html   = f'<div style="color:#475569;line-height:1.7">{cuerpo_html}</div>'
        if imagenesInline:
            full_html, inline_atts = _process_inline_images(full_html, imagenesInline)
        else:
            inline_atts = []
        if plantilla_corporativa:
            html_body = mailer._base_html(full_html, disclaimer=disclaimer)
        else:
            html_body = f"""<!DOCTYPE html><html><body style="margin:0;padding:0;font-family:Arial,sans-serif">{full_html}</body></html>"""
        msg = {"to": d["email"], "nombre": d.get("nombre", ""), "subject": asunto_p, "html_body": html_body}
        if cc_secundario and d.get("emails_cc"):
            msg["cc"] = d["emails_cc"]
        mensajes.append(msg)

    logo_att = [mailer.logo_inline_att()] if plantilla_corporativa and mailer.logo_inline_att() else []
    all_attachments = logo_att + list(attachments_raw) + (inline_atts if imagenesInline else [])
    enviados, fallidos, errores, fallidos_detalle = await mailer.send_bulk(
        mensajes, attachments=all_attachments or None
    )

    if enviados == 0 and fallidos > 0:
        return JSONResponse(
            {"error": f"No se pudo enviar ningún correo. Error: {errores[0] if errores else 'desconocido'}"},
            status_code=500,
        )

    usuario  = request.session.get("user_email", "")
    campania = (data.get("campania") or "").strip()
    pdb.save_comunicacion_log(asunto, plantilla, filtros, destinatarios, usuario,
                               fallidos_detalle, campania=campania, cuerpo=cuerpo)

    return {"ok": True, "enviados": enviados, "fallidos": fallidos,
            "errores": errores if errores else [],
            "fallidos_detalle": fallidos_detalle}


@app.get("/api/comunicaciones/buscar-miembro")
def comunicaciones_buscar_miembro(q: str = ""):
    """Busca socios activos con email habilitado para el selector manual de comunicaciones."""
    if len(q.strip()) < 2:
        return []
    docs, _ = pdb.get_members(search=q.strip(), estado="activo", page=1)
    results = []
    for m in docs[:10]:
        ep = next(
            (e["email"] for e in m.get("emails", []) if e.get("estado") == "habilitado"),
            None,
        )
        if ep:
            results.append({
                "member_id":  m["member_id"],
                "nombre":     f"{m.get('nombres','')} {m.get('apellidos','')}".strip(),
                "email":      ep,
                "titulo":     m.get("titulo", ""),
                "ubicacion":  m.get("ubicacion", ""),
                "estado_pago": "",
            })
    return results


@app.post("/api/comunicaciones/preview-html")
async def comunicaciones_preview_html(request: Request):
    """Devuelve el HTML renderizado del email para vista previa."""
    data                  = await request.json()
    cuerpo                = (data.get("cuerpo") or "").strip()
    disclaimer            = data.get("disclaimer", True)
    plantilla_corporativa = data.get("plantilla_corporativa", True)
    d, v = _valores_muestra(data)
    cuerpo_p    = vcorreo.sustituir(cuerpo, d, v)
    cuerpo_html = mailer._render_body(cuerpo_p)
    inner = f'<div style="color:#475569;line-height:1.7">{cuerpo_html}</div>'
    html  = mailer._base_html(inner, disclaimer=disclaimer) if plantilla_corporativa else f"""<!DOCTYPE html><html><body style="margin:0;padding:0;font-family:Arial,sans-serif">{inner}</body></html>"""
    return {"html": html, "asunto": vcorreo.sustituir(data.get("asunto") or "", d, v),
            "de": d.get("nombre", "") if d.get("member_id") else "", "ejemplo": bool(d.get("ejemplo"))}


@app.post("/api/comunicaciones/enviar-prueba")
async def comunicaciones_enviar_prueba(request: Request):
    """Envía un correo de prueba a la dirección indicada."""
    data                  = await request.json()
    email_prueba          = (data.get("email_prueba") or "").strip()
    asunto                = (data.get("asunto") or "").strip()
    cuerpo                = (data.get("cuerpo") or "").strip()
    disclaimer            = data.get("disclaimer", True)
    plantilla_corporativa = data.get("plantilla_corporativa", True)
    attachments           = data.get("attachments", [])

    if not email_prueba or not asunto or not cuerpo:
        return JSONResponse({"error": "Faltan campos obligatorios."}, status_code=400)

    d, v = _valores_muestra(data)
    cuerpo_p = vcorreo.sustituir(cuerpo, d, v)
    asunto   = vcorreo.sustituir(asunto, d, v)
    cuerpo_html = mailer._render_body(cuerpo_p)
    banner = (
        '<div style="background:#f59e0b;color:#fff;text-align:center;'
        'padding:6px 16px;font-size:11px;font-weight:600;letter-spacing:.5px">'
        '✉ CORREO DE PRUEBA — No enviar a destinatarios reales</div>'
    )
    full_html = f'{banner}<div style="color:#475569;line-height:1.7;margin-top:16px">{cuerpo_html}</div>'
    imagenesInline = data.get("imagenesInline", [])
    inline_atts: list = []
    if imagenesInline:
        full_html, inline_atts = _process_inline_images(full_html, imagenesInline)
    if plantilla_corporativa:
        html_body = mailer._base_html(full_html, disclaimer=disclaimer)
    else:
        html_body = f"""<!DOCTYPE html><html><body style="margin:0;padding:0;font-family:Arial,sans-serif">{full_html}</body></html>"""
    regular_atts = [
        {"filename": a["filename"],
         "data": _b64.b64decode(a["data_b64"]),
         "mime": a.get("mime", "application/octet-stream")}
        for a in attachments if a.get("data_b64")
    ]
    # Inline images para send_email usan data_b64 (Brevo API) en lugar de data bytes
    inline_atts_api = [
        {"filename": a["filename"], "data_b64": a["data_b64"],
         "mime": a["mime"], "content_id": a["content_id"]}
        for a in inline_atts
    ]
    logo_att = [mailer.logo_inline_att()] if plantilla_corporativa and mailer.logo_inline_att() else []
    all_atts = logo_att + regular_atts + inline_atts_api
    try:
        await mailer.send_email(
            email_prueba,
            f"[PRUEBA] {asunto}",
            html_body,
            attachments=all_atts or None, copia_asistente=False,
        )
        return {"ok": True}
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


# ── Envíos programados ───────────────────────────────────────────────────────

@app.post("/api/comunicaciones/programar")
async def comunicaciones_programar(request: Request):
    if not auth.puede_req(request, "comunicaciones.enviar"):
        return _sin_accion("comunicaciones.enviar")
    data = await request.json()
    asunto        = (data.get("asunto") or "").strip()
    cuerpo        = (data.get("cuerpo") or "").strip()
    fecha_envio   = (data.get("fecha_envio") or "").strip()
    destinatarios = data.get("destinatarios", [])
    filtros       = data.get("filtros", {})
    disclaimer    = data.get("disclaimer", True)

    if not asunto or not cuerpo or not fecha_envio or not destinatarios:
        return JSONResponse({"error": "Faltan campos obligatorios."}, status_code=400)
    _, error = _revisar_envio_socios(asunto, cuerpo, destinatarios, _periodo_de_filtros(filtros))
    if error:
        return JSONResponse({"error": error}, status_code=422)

    imagenesInline = data.get("imagenesInline", [])
    envio_id = pdb.create_envio_programado(
        asunto=asunto,
        cuerpo=cuerpo,
        filtros=filtros,
        destinatarios=destinatarios,
        fecha_envio=fecha_envio,
        disclaimer=disclaimer,
        imagenes_inline=imagenesInline or None,
    )
    return {"ok": True, "id": envio_id}


@app.post("/api/comunicaciones/programados/{envio_id}/cancelar")
async def comunicaciones_cancelar_programado(envio_id: str):
    pdb.cancel_envio_programado(envio_id)
    return {"ok": True}


@app.get("/api/comunicaciones/programados")
def comunicaciones_list_programados():
    docs = pdb.get_envios_programados(limit=30)
    return docs


# ── Bounce tracking (Brevo webhook) ──────────────────────────────────────────

@app.post("/webhook/brevo/bounce")
async def brevo_bounce(request: Request):
    """Recibe eventos de rebote de Brevo y marca el email en MongoDB."""
    if not BREVO_WEBHOOK_TOKEN:
        return JSONResponse({"error": "Webhook no configurado en servidor"}, status_code=503)
    token = request.headers.get("X-Mailin-Token", "") or request.headers.get("X-Brevo-Token", "")
    if not seguridad.iguales(token, BREVO_WEBHOOK_TOKEN):
        return JSONResponse({"error": "token inválido"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "payload inválido"}, status_code=400)

    email   = payload.get("email", "")
    event   = payload.get("event", "")
    reason  = payload.get("reason", "") or payload.get("description", "")
    if not email or event not in ("hard_bounce", "soft_bounce", "invalid_email",
                                   "blocked", "unsubscribed"):
        return {"ok": True, "skipped": True}

    bounce_type = "hard" if event in ("hard_bounce", "invalid_email", "blocked") else "soft"
    pdb.mark_email_bounce(email, bounce_type, reason=f"{event}: {reason}".strip(": "))
    pdb.marcar_rebote_campana(email)
    return {"ok": True, "email": email, "bounce_type": bounce_type}


# ── Eventos ───────────────────────────────────────────────────────────────────

MESES_ES = {
    "01": "Enero", "02": "Febrero", "03": "Marzo", "04": "Abril",
    "05": "Mayo", "06": "Junio", "07": "Julio", "08": "Agosto",
    "09": "Septiembre", "10": "Octubre", "11": "Noviembre", "12": "Diciembre",
}


@app.get("/eventos", response_class=HTMLResponse)
def eventos_list(
    request: Request,
    search: str = "",
    estado: str = "",
    page: int = 1,
    origen: str = "",
    tipo: str = "",
    anio: str = "",
    vista: str = "",
):
    tipos_evento = catalogos.get_catalogo("tipos_evento")
    if vista == "graficos":
        return templates.TemplateResponse(request, "eventos_graficos.html", _ctx(request,
            st=pdb.estadisticas_eventos(anio=anio, tipo=tipo, origen=origen), anio=anio, tipo=tipo, origen=origen,
            tipos_evento=tipos_evento, meses=MESES_ES))
    eventos, total = pdb.get_eventos(search=search, estado=estado, page=page, origen=origen, tipo=tipo, anio=anio)
    nuevos = pdb.nuevos_por_evento()
    for ev in eventos:
        ev["captacion"] = nuevos.get(str(ev["_id"]))
    # Agrupar por mes
    grupos: dict[str, list] = {}
    for ev in eventos:
        fecha = ev.get("fecha", "")
        clave = fecha[:7] if fecha else "Sin fecha"   # "YYYY-MM"
        if clave not in grupos:
            grupos[clave] = []
        grupos[clave].append(ev)
    # Enriquecer clave con nombre de mes
    grupos_list = []
    for clave, evs in grupos.items():
        if len(clave) == 7:
            anio_g, mes = clave.split("-")
            label = f"{MESES_ES.get(mes, mes)} {anio_g}"
        else:
            label = clave
        grupos_list.append({"clave": clave, "label": label, "eventos": evs})
    # Del mes más reciente al más antiguo, igual que la paginación (los eventos ya vienen en ese orden).
    pages = (total + 39) // 40
    return templates.TemplateResponse(request, "eventos.html", _ctx(request,
        grupos=grupos_list, total=total, page=page, pages=pages,
        search=search, estado=estado, origen=origen, tipo=tipo, anio=anio, tipos_evento=tipos_evento,
        anios=sorted({(e.get("fecha") or "")[:4] for e in pdb.eventos_col.find({}, {"fecha": 1}) if e.get("fecha")}, reverse=True),
    ))


@app.post("/eventos/nuevo")
async def evento_nuevo(
    request: Request,
    titulo:      str = Form(...),
    descripcion: str = Form(""),
    fecha:       str = Form(...),
    hora:        str = Form(""),
    lugar:       str = Form(""),
    cupo_max:    str = Form(""),
):
    cupo = int(cupo_max) if cupo_max.strip() else None
    pdb.create_evento(titulo, descripcion, fecha, hora, lugar, cupo)
    return RedirectResponse("/eventos", status_code=303)


@app.get("/eventos/flyer-tmp/{uid}")
def evento_flyer_tmp(uid: str):
    """Sirve imágenes de flyer subidas como data URI durante el envío de prueba (TTL 30 min)."""
    from fastapi.responses import Response
    entry = _tmp_images.get(uid)
    if not entry or entry["exp"] < _time.time():
        raise HTTPException(status_code=404, detail="Imagen expirada o no encontrada")
    return Response(content=entry["data"], media_type=entry["mime"],
                    headers={"Cache-Control": "public, max-age=1800"})


@app.get("/eventos/{evento_id}", response_class=HTMLResponse)
def evento_detalle(request: Request, evento_id: str):
    evento = pdb.get_evento(evento_id)
    if not evento:
        return RedirectResponse("/eventos", status_code=302)
    stats = pdb.get_evento_stats(evento_id)
    return templates.TemplateResponse(request, "evento_detalle.html", _ctx(request,
        evento=evento, stats=stats,
        ponentes_sugeridos=pdb.contar_sugeridos_evento(evento_id),
        seguimiento=pdb.seguimiento_comercial_evento(evento_id),
        captacion=pdb.nuevos_por_evento().get(evento_id),
        web=_sitio_panel.contexto_evento(evento),
        tipos_evento=catalogos.get_catalogo("tipos_evento"),
        checklist_pre=catalogos.get_catalogo("checklist_evento_pre"),
        checklist_post=catalogos.get_catalogo("checklist_evento_post"),
    ))


@app.post("/eventos/{evento_id}/update")
async def evento_update(
    request: Request,
    evento_id:      str,
    titulo:         str = Form(...),
    descripcion:    str = Form(""),
    fecha:          str = Form(...),
    hora:           str = Form(""),
    lugar:          str = Form(""),
    cupo_max:       str = Form(""),
    estado:         str = Form("activo"),
    modalidad:      str = Form(""),
    link_registro:  str = Form(""),
    link_zoom:      str = Form(""),
    link_grabacion: str | None = Form(None),
    precio:         str = Form(""),
    fecha_limite_inscripcion: str = Form(""),
    tipo_evento:    str | None = Form(None),
):
    cupo = int(cupo_max) if cupo_max.strip() else None
    pdb.update_evento(evento_id, titulo, descripcion, fecha, hora, lugar, cupo, estado,
                      modalidad=modalidad, link_registro=link_registro,
                      link_zoom=link_zoom, link_grabacion=link_grabacion,
                      precio=precio, fecha_limite_inscripcion=fecha_limite_inscripcion, tipo_evento=tipo_evento)
    return RedirectResponse(f"/eventos/{evento_id}", status_code=303)


@app.post("/eventos/{evento_id}/publicar-web")
async def evento_publicar_web(evento_id: str, publicar: str = Form("")):
    """Si el evento sale en ipidet.org. Sin marcar, sale solo si tiene flyer (ver web_publica)."""
    pdb.eventos_col.update_one({"_id": _oid(evento_id)}, {"$set": {"publicar_web": publicar == "1"}})
    return RedirectResponse(f"/eventos/{evento_id}?ok=" + _quote("Publicación en la web actualizada."), status_code=303)


@app.post("/eventos/{evento_id}/agente")
async def evento_agente(evento_id: str, request: Request):
    """Qué puede decir el agente de correos de este evento (y si puede usarlo)."""
    datos = await request.json()
    faqs = datos.get("agente_faqs") if isinstance(datos.get("agente_faqs"), list) else []
    pdb.update_evento_agente(evento_id, bool(datos.get("usar_en_agente")), faqs, str(datos.get("agente_info") or ""))
    return {"ok": True}


@app.post("/eventos/{evento_id}/checklist/{item_id}")
async def evento_checklist_toggle(evento_id: str, item_id: str, request: Request):
    body = await request.json()
    pdb.toggle_checklist_item(evento_id, item_id, bool(body.get("done")))
    return {"ok": True}


@app.post("/eventos/{evento_id}/expositores/add")
async def evento_expositor_add(
    evento_id: str,
    nombre:   str = Form(...),
    titulo:   str = Form(""),
    empresa:  str = Form(""),
    linkedin: str = Form(""),
    bio:      str = Form(""),
):
    ponente_id = pdb.registrar_ponente_desde_evento(nombre, titulo, empresa, linkedin, bio)
    pdb.add_expositor(evento_id, nombre, titulo, empresa, linkedin, bio, ponente_id=ponente_id)
    return RedirectResponse(f"/eventos/{evento_id}#expositores", status_code=303)


@app.post("/eventos/{evento_id}/expositores/{numero}/update")
async def evento_expositor_update(
    evento_id:  str,
    numero:     int,
    nombre:     str = Form(...),
    titulo:     str = Form(""),
    empresa:    str = Form(""),
    linkedin:   str = Form(""),
    bio:        str = Form(""),
    confirmado: str = Form(""),
):
    pdb.update_expositor(evento_id, numero, nombre, titulo, empresa, linkedin, bio,
                         confirmado=bool(confirmado))
    if confirmado:
        pdb.confirmar_ponente_de_expositor(evento_id, numero)
    return RedirectResponse(f"/eventos/{evento_id}#expositores", status_code=303)


@app.post("/eventos/{evento_id}/expositores/{numero}/delete")
async def evento_expositor_delete(evento_id: str, numero: int):
    pdb.delete_expositor(evento_id, numero)
    return RedirectResponse(f"/eventos/{evento_id}#expositores", status_code=303)


@app.post("/eventos/{evento_id}/update-comunicaciones")
async def evento_update_comunicaciones(
    request: Request,
    evento_id:    str,
    flyer_url:    str = Form(""),
    email_asunto: str = Form(""),
    email_cuerpo: str = Form(""),
):
    pdb.update_evento_comunicaciones(evento_id, flyer_url, email_asunto, email_cuerpo)
    return RedirectResponse(f"/eventos/{evento_id}?ok=comms", status_code=303)


@app.post("/eventos/{evento_id}/delete")
async def evento_delete(request: Request, evento_id: str):
    pdb.delete_evento(evento_id)
    return RedirectResponse("/eventos", status_code=303)


@app.post("/eventos/{evento_id}/inscribir")
async def evento_inscribir(
    request: Request,
    evento_id: str,
    member_id: str = Form(...),
):
    error = pdb.inscribir_socio(evento_id, member_id)
    if error:
        return JSONResponse({"error": error}, status_code=422)
    return JSONResponse({"ok": True})


@app.post("/eventos/{evento_id}/desinscribir/{member_id}")
async def evento_desinscribir(request: Request, evento_id: str, member_id: str):
    pdb.desinscribir_socio(evento_id, member_id)
    return RedirectResponse(f"/eventos/{evento_id}", status_code=303)


@app.post("/eventos/{evento_id}/asistencia/{member_id}")
async def evento_asistencia(
    request: Request,
    evento_id: str,
    member_id: str,
    asistio: str = Form(...),
):
    valor: bool | None = None if asistio == "" else (asistio == "true")
    pdb.marcar_asistencia(evento_id, member_id, valor)
    return RedirectResponse(f"/eventos/{evento_id}", status_code=303)


@app.post("/eventos/{evento_id}/enviar-prueba")
async def evento_enviar_prueba(request: Request, evento_id: str):
    data        = await request.json()
    email_dest  = (data.get("email") or "").strip()
    asunto_tmpl = data.get("asunto", "")
    cuerpo_tmpl = data.get("cuerpo", "")

    if not email_dest:
        return {"ok": False, "error": "Ingresa un email de destino"}
    if not asunto_tmpl and not cuerpo_tmpl:
        return {"ok": False, "error": "La plantilla está vacía"}

    evento = pdb.get_evento(evento_id)
    if not evento:
        return {"ok": False, "error": "Evento no encontrado"}

    def _normalize_drive_url(url: str) -> str:
        """Convierte URLs de compartir de Google Drive al formato thumbnail (imagen directa)."""
        if not url:
            return url
        m = re.search(r'drive\.google\.com/file/d/([a-zA-Z0-9_-]+)', url)
        if m:
            return f"https://drive.google.com/thumbnail?id={m.group(1)}&sz=w1600"
        m = re.search(r'drive\.google\.com/open\?.*[?&]id=([a-zA-Z0-9_-]+)', url)
        if m:
            return f"https://drive.google.com/thumbnail?id={m.group(1)}&sz=w1600"
        m = re.search(r'drive\.google\.com/uc\?.*[?&]id=([a-zA-Z0-9_-]+)', url)
        if m:
            return f"https://drive.google.com/thumbnail?id={m.group(1)}&sz=w1600"
        return url

    flyer_url = _normalize_drive_url(evento.get("flyer_url", ""))

    reemplazos = {
        "nombre":        "Carlos",
        "apellido":      "García Ríos",
        "titulo":        "Contador",
        "evento_titulo": evento.get("titulo", ""),
        "evento_fecha":  evento.get("fecha", ""),
        "evento_hora":   evento.get("hora", ""),
        "evento_lugar":  evento.get("lugar", ""),
        "flyer_url":     flyer_url,
    }

    asunto = asunto_tmpl
    cuerpo = cuerpo_tmpl
    for k, v in reemplazos.items():
        asunto = asunto.replace("{{" + k + "}}", v or "")
        cuerpo  = cuerpo.replace("{{" + k + "}}", v or "")

    asunto = f"[PRUEBA] {asunto}"

    # If flyer is a data URI (uploaded file), serve it from our server so Gmail
    # and all email clients can load it as a normal HTTPS image.
    if flyer_url.startswith("data:"):
        try:
            meta, b64data = flyer_url.split(",", 1)
            mime_type = meta.split(":")[1].split(";")[0]
            raw_bytes = _b64.b64decode(b64data)
            uid = _store_tmp_image(raw_bytes, mime_type)
            public_base = (PORTAL_API_BASE or "http://localhost:8000").rstrip("/")
            tmp_url = f"{public_base}/eventos/flyer-tmp/{uid}"
            cuerpo = re.sub(
                r'(<img[^>]*)src="data:[^"]*"([^>]*>)',
                rf'\1src="{tmp_url}"\2',
                cuerpo
            )
        except Exception:
            pass

    plantilla_corporativa = bool(data.get("plantilla_corporativa", True))
    disclaimer            = bool(data.get("disclaimer", True))

    cuerpo_html = mailer._render_body(cuerpo)
    if plantilla_corporativa:
        inner    = f'<div style="color:#475569;line-height:1.7">{cuerpo_html}</div>'
        full_html = mailer._base_html(inner, disclaimer=disclaimer)
        logo_att  = [mailer.logo_inline_att()] if mailer.logo_inline_att() else []
    else:
        full_html = cuerpo_html
        logo_att  = []

    try:
        await mailer.send_email(email_dest, asunto, html_body=full_html,
                                attachments=logo_att or None, copia_asistente=False)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/eventos")
def api_eventos(limit: int = 5):
    """API pública para bots: próximos eventos activos."""
    eventos = pdb.get_eventos_proximos(limit=limit)
    return {"eventos": eventos}


@app.get("/api/eventos/plantillas-email")
def api_eventos_plantillas():
    """Eventos que tienen plantilla de correo guardada (para dropdown en Comunicaciones)."""
    docs_activos,     _ = pdb.get_eventos(search="", estado="activo",     per_page=200)
    docs_finalizados, _ = pdb.get_eventos(search="", estado="finalizado", per_page=200)
    docs_cancelados,  _ = pdb.get_eventos(search="", estado="cancelado",  per_page=200)
    eventos_list = docs_activos + docs_finalizados + docs_cancelados
    resultado = []
    seen = set()
    for e in eventos_list:
        eid = e.get("_id", "")
        if eid in seen:
            continue
        seen.add(eid)
        if e.get("email_asunto") or e.get("email_cuerpo"):
            resultado.append({
                "_id":         eid,
                "titulo":      e.get("titulo", ""),
                "fecha":       e.get("fecha", ""),
                "hora":        e.get("hora", ""),
                "lugar":       e.get("lugar", ""),
                "email_asunto": e.get("email_asunto", ""),
                "email_cuerpo": e.get("email_cuerpo", ""),
                "flyer_url":   e.get("flyer_url", ""),
            })
    resultado.sort(key=lambda x: x["fecha"], reverse=True)
    return resultado


@app.get("/api/eventos/{evento_id}")
def api_evento_detalle(evento_id: str):
    """Detalle de evento con stats para bots."""
    stats = pdb.get_evento_stats(evento_id)
    if not stats:
        return JSONResponse({"error": "No encontrado"}, status_code=404)
    return stats


# ── Zoom Webinar Sync ─────────────────────────────────────────────────────────

@app.get("/api/zoom/webinars")
def zoom_list_webinars_api(request: Request):
    """
    Lista webinars de la cuenta Zoom (todos: pasados, activos y próximos).
    Zoom solo acepta type=scheduled|live|upcoming para este endpoint.
    - scheduled: pasados no expirados + en curso + próximos
    - upcoming:  en curso + próximos (para no perder ninguno reciente)
    Se deduplicam por id y se separan por fecha.
    """
    if not zoom_client.is_configured():
        return JSONResponse({"error": "Zoom no configurado"}, status_code=503)
    try:
        scheduled = zoom_client.list_webinars(webinar_type="scheduled")
        upcoming  = zoom_client.list_webinars(webinar_type="upcoming")
        # Deduplicar por id
        seen: dict = {}
        for w in scheduled + upcoming:
            seen[str(w.get("id", ""))] = w
        todos = sorted(seen.values(), key=lambda w: w.get("start_time", ""), reverse=True)
        from datetime import datetime, timezone
        ahora = datetime.now(timezone.utc).isoformat()
        activos = [w for w in todos if w.get("start_time", "") >= ahora]
        pasados = [w for w in todos if w.get("start_time", "") < ahora]
        return JSONResponse({"activos": activos, "pasados": pasados})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/eventos/{evento_id}/sync-zoom")
async def evento_sync_zoom(request: Request, evento_id: str):
    """
    Importa participantes de un webinar Zoom al campo zoom_registrants del evento.
    Los participantes son público general — NO se mezclan con los socios inscritos.
    Body JSON: {"zoom_webinar_id": "123456789"}
    """
    if not zoom_client.is_configured():
        return JSONResponse({"error": "Zoom no configurado"}, status_code=503)
    body = await request.json()
    webinar_id = str(body.get("zoom_webinar_id", "")).strip()
    if not webinar_id:
        return JSONResponse({"error": "zoom_webinar_id requerido"}, status_code=400)

    evento = pdb.get_evento(evento_id)
    if not evento:
        return JSONResponse({"error": "Evento no encontrado"}, status_code=404)

    try:
        # Obtener info del webinar para guardar el título
        try:
            info = zoom_client.get_webinar(webinar_id)
            zoom_titulo = info.get("topic", webinar_id)
        except Exception:
            zoom_titulo = ""      # se conserva el que ya tenía

        registrants = zoom_client.get_webinar_registrants(webinar_id)
        try:
            participants = zoom_client.get_webinar_participants(webinar_id)
        except Exception:
            participants = None  # en vivo o reporte no disponible: se conserva la asistencia ya guardada

        stats = pdb.sync_zoom_data(evento_id, webinar_id, zoom_titulo, registrants, participants)
        zoom_list = stats.pop("_zoom_list", [])

        # Upsert participantes al pool de público/prospectos (deduplicado por email)
        evento_doc   = pdb.get_evento(evento_id)
        evento_fecha = evento_doc.get("fecha", "") if evento_doc else ""
        publico_stats = pdb.upsert_prospectos_from_zoom(
            evento_id, (evento_doc or {}).get("zoom_titulo") or zoom_titulo, evento_fecha, webinar_id, zoom_list
        )
        stats["publico_insertados"] = publico_stats["insertados"]
        stats["publico_actualizados"] = publico_stats["actualizados"]

        return JSONResponse({"ok": True, "stats": stats})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Pendientes y Atención ─────────────────────────────────────────────────────

@app.get("/pendientes", response_class=HTMLResponse)
def pendientes_list(
    request: Request,
    estado: str  = "",
    prioridad: str = "",
    search: str = "",
):
    items     = pdb.get_pendientes(estado, prioridad, search)
    stats     = pdb.get_pendientes_stats()
    ia_tareas = pdb.get_ia_tareas()
    return templates.TemplateResponse(request, "pendientes.html", _ctx(request,
        items=items, stats=stats, ia_tareas=ia_tareas,
        estado=estado, prioridad=prioridad, search=search,
    ))


@app.post("/pendientes/add")
async def pendiente_add(
    titulo: str = Form(...),
    descripcion: str = Form(""),
    prioridad: str = Form("media"),
    member_id: str = Form(""),
    nombre_miembro: str = Form(""),
):
    if member_id.strip() and not nombre_miembro.strip():
        m = pdb.get_member(member_id.strip())
        if m:
            nombre_miembro = f"{m.get('apellidos','')} {m.get('nombres','')}".strip()
    pdb.create_pendiente(titulo, descripcion, prioridad, member_id, nombre_miembro)
    return RedirectResponse("/pendientes", status_code=303)


@app.post("/pendientes/{pendiente_id}/update")
async def pendiente_update(
    pendiente_id: str,
    titulo: str = Form(...),
    descripcion: str = Form(""),
    prioridad: str = Form("media"),
    estado: str = Form("pendiente"),
    member_id: str = Form(""),
    nombre_miembro: str = Form(""),
    redirect_to: str = Form("/pendientes"),
):
    if member_id.strip() and not nombre_miembro.strip():
        m = pdb.get_member(member_id.strip())
        if m:
            nombre_miembro = f"{m.get('apellidos','')} {m.get('nombres','')}".strip()
    pdb.update_pendiente(pendiente_id, titulo, descripcion, prioridad, estado,
                         member_id, nombre_miembro)
    return RedirectResponse(seguridad.ruta_interna(redirect_to), status_code=303)


@app.post("/pendientes/{pendiente_id}/estado")
async def pendiente_estado(
    pendiente_id: str,
    estado: str = Form(...),
    redirect_to: str = Form("/pendientes"),
):
    p = pdb.pendientes_col.find_one({"_id": _oid(pendiente_id)})
    if p:
        pdb.update_pendiente(
            pendiente_id,
            p.get("titulo", ""), p.get("descripcion", ""),
            p.get("prioridad", "media"), estado,
            p.get("member_id") or "", p.get("nombre_miembro") or "",
        )
    return RedirectResponse(seguridad.ruta_interna(redirect_to), status_code=303)


@app.post("/pendientes/{pendiente_id}/delete")
async def pendiente_delete(
    pendiente_id: str,
    redirect_to: str = Form("/pendientes"),
):
    pdb.delete_pendiente(pendiente_id)
    return RedirectResponse(seguridad.ruta_interna(redirect_to), status_code=303)


# ── Tareas IA ─────────────────────────────────────────────────────────────────

@app.get("/api/ia-tareas")
def api_ia_tareas():
    """Para leer desde la terminal. Devuelve las tareas pendientes en JSON."""
    return pdb.get_ia_tareas(solo_pendientes=True)


@app.post("/ia-tareas/add")
async def ia_tarea_add(texto: str = Form(...)):
    pdb.create_ia_tarea(texto)
    return RedirectResponse("/pendientes", status_code=303)


@app.post("/ia-tareas/{tarea_id}/estado")
async def ia_tarea_estado(tarea_id: str, estado: str = Form(...)):
    pdb.update_ia_tarea(tarea_id, estado=estado)
    return RedirectResponse("/pendientes", status_code=303)


@app.post("/ia-tareas/{tarea_id}/update")
async def ia_tarea_update(tarea_id: str, texto: str = Form(...)):
    pdb.update_ia_tarea(tarea_id, texto=texto)
    return RedirectResponse("/pendientes", status_code=303)


@app.post("/ia-tareas/{tarea_id}/stand-by")
async def ia_tarea_stand_by(tarea_id: str):
    pdb.toggle_ia_tarea_stand_by(tarea_id)
    return RedirectResponse("/pendientes", status_code=303)


@app.post("/ia-tareas/{tarea_id}/delete")
async def ia_tarea_delete(tarea_id: str):
    pdb.delete_ia_tarea(tarea_id)
    return RedirectResponse("/pendientes", status_code=303)


# ── Productos facturables ────────────────────────────────────────────────────

@app.get("/productos", response_class=HTMLResponse)
def productos_list(request: Request, tipo: str = ""):
    productos = pdb.get_productos(tipo=tipo)
    return templates.TemplateResponse(request, "productos.html", _ctx(request, afectaciones=tributos.AFECTACIONES, facturacion=catalogos.get_facturacion(),
        productos=productos, tipo=tipo, tipos=pdb.TIPOS_PRODUCTO,
    ))


# ── Configuración: catálogos, período de trabajo y datos de la organización ──

@app.get("/configuracion", response_class=HTMLResponse)
def configuracion(request: Request):
    return templates.TemplateResponse(request, "configuracion.html", _ctx(request,
        catalogos_def=catalogos.CATALOGOS,
        facturacion=catalogos.get_facturacion(),
        copia_comprobantes=catalogos.copia_comprobantes(),
        afectaciones=tributos.AFECTACIONES,
        catalogos_valores={k: catalogos.get_catalogo(k) for k in catalogos.CATALOGOS},
        campos_org=catalogos.CAMPOS_ORGANIZACION,
        periodo_fijado=catalogos.es_periodo_fijado(),
    ))


@app.post("/configuracion/catalogos/{key}")
async def configuracion_catalogo(key: str, request: Request):
    if key not in catalogos.CATALOGOS:
        raise HTTPException(status_code=404, detail="Catálogo desconocido")
    data = await request.json()
    return {"ok": True, "valores": catalogos.set_catalogo(key, data.get("valores", []))}


@app.post("/configuracion/organizacion")
async def configuracion_organizacion(request: Request):
    catalogos.set_organizacion(await request.json())
    return {"ok": True}


@app.post("/configuracion/facturacion")
async def configuracion_facturacion(request: Request):
    """Tasa e IGV por tipo de venta (acción «configuracion.facturacion»): decide qué impuesto sale en cada comprobante."""
    if not auth.puede_req(request, "configuracion.facturacion"):
        return _sin_accion("configuracion.facturacion", "/configuracion")
    form = await request.form()
    volver = lambda **q: RedirectResponse("/configuracion?" + urlencode(q), status_code=303)  # noqa: E731
    tasa = _safe_float(str(form.get("tasa_igv") or "").replace(",", "."), 0)
    if not 0 < tasa <= 30:
        return volver(error="La tasa de IGV debe ser mayor a 0 y hasta 30.")
    actual = catalogos.get_facturacion()
    por_tipo = {}
    for tipo in actual["afectacion_por_tipo"]:
        valor = str(form.get(f"afectacion_{tipo}") or "")
        por_tipo[tipo] = valor if valor in tributos.AFECTACIONES else ""
        if tipo in tributos.TIPOS_QUE_SALDAN_CUOTA and not por_tipo[tipo]:
            return volver(error="Las cuotas necesitan una afectación.")
    emitir = form.get("emitir_gravados") == "1"
    copia = str(form.get("copia_comprobantes") or "").strip().lower()
    if copia and not email_valido(copia):
        return volver(error="La copia de comprobantes debe ser un correo válido.")
    campos = {"tasa_igv": tasa, "afectacion_por_tipo": por_tipo, "emitir_gravados": emitir,
              "copia_comprobantes": copia}
    if emitir and not actual.get("emitir_gravados"):
        if form.get("contador_reviso") != "1":
            return volver(error="Para habilitar la emisión con IGV confirma que el contador revisó una prueba.")
        campos.update(habilitado_por=request.session.get("user_email"),
                      habilitado_at=datetime.now(timezone.utc))
    catalogos.set_facturacion(campos)
    return volver(ok="Facturación guardada.")


@app.post("/configuracion/periodo")
async def configuracion_periodo(request: Request):
    data = await request.json()
    catalogos.set_periodo_actual(data.get("valor", ""))
    return {"ok": True, "periodo_actual": catalogos.get_periodo_actual()}


@app.post("/productos/add")
async def producto_add(
    nombre:        str = Form(...),
    tipo:          str = Form(...),
    precio:        str = Form(""),
    periodo:       str = Form(""),
    descripcion:   str = Form(""),
    codigo_wc:     str = Form(""),
    codigo_sunat:  str = Form(""),
    cuota_numero:  str = Form(""),
    wc_product_id: str = Form(""),
    tipo_afectacion: str = Form(""),
):
    precio_val     = _safe_float(precio) if precio.strip() else None
    cuota_num_val  = int(cuota_numero) if cuota_numero.strip().isdigit() else None
    wc_id_val      = int(wc_product_id) if wc_product_id.strip().isdigit() else None
    pdb.create_producto(nombre, tipo, precio_val, periodo, descripcion,
                        codigo_wc, codigo_sunat, cuota_num_val, wc_id_val, tipo_afectacion)
    return RedirectResponse("/productos", status_code=303)


@app.post("/productos/{producto_id}/update")
async def producto_update(
    producto_id:   str,
    nombre:        str = Form(...),
    tipo:          str = Form(...),
    precio:        str = Form(""),
    periodo:       str = Form(""),
    descripcion:   str = Form(""),
    activo:        str = Form("on"),
    wc_product_id: str = Form(""),
    codigo_wc:     str = Form(""),
    codigo_sunat:  str = Form(""),
    cuota_numero:  str = Form(""),
    tipo_afectacion: str | None = Form(None),
):
    precio_val    = _safe_float(precio) if precio.strip() else None
    wc_id_val     = int(wc_product_id) if wc_product_id.strip().isdigit() else None
    cuota_num_val = int(cuota_numero) if cuota_numero.strip().isdigit() else None
    pdb.update_producto(producto_id, nombre, tipo, precio_val, periodo, descripcion,
                        activo == "on", wc_id_val, codigo_wc, codigo_sunat, cuota_num_val, tipo_afectacion)
    return RedirectResponse("/productos", status_code=303)


@app.post("/productos/{producto_id}/toggle")
async def producto_toggle(producto_id: str):
    doc = pdb.productos_col.find_one({"_id": _oid(producto_id)})
    if doc:
        pdb.productos_col.update_one(
            {"_id": _oid(producto_id)},
            {"$set": {"activo": not doc.get("activo", True)}},
        )
    return RedirectResponse("/productos", status_code=303)


@app.post("/productos/{producto_id}/delete")
async def producto_delete(producto_id: str):
    pdb.delete_producto(producto_id)
    return RedirectResponse("/productos", status_code=303)


# ── Rebotes (bounces) ─────────────────────────────────────────────────────────

@app.get("/comunicaciones/rebotes", response_class=HTMLResponse)
def comunicaciones_rebotes(request: Request):
    from webapp import agente_correo as _ac, brevo_rebotes
    rebotes = pdb.get_bounced_emails()
    avisos_pendientes = agente_db.correos_col.count_documents(
        {**_ac._Q_AVISOS_REBOTE, "rebote_revisado": {"$ne": True}})
    return templates.TemplateResponse(request, "rebotes.html", _ctx(
        request, rebotes=rebotes, avisos_pendientes=avisos_pendientes,
        brevo=brevo_rebotes.ultima_revision()))


@app.post("/comunicaciones/rebotes/revisar-brevo")
async def rebotes_revisar_brevo():
    """Pregunta ahora a Brevo qué correos rebotaron (lo mismo que hace solo una vez al día)."""
    from webapp import brevo_rebotes
    return await asyncio.to_thread(brevo_rebotes.revisar)


@app.post("/comunicaciones/rebotes/revisar-cola")
async def rebotes_revisar_cola():
    """Una tanda de avisos de no entrega ya guardados en la cola: los relee de Gmail y los aplica."""
    from webapp import agente_correo as _ac
    return await asyncio.to_thread(_ac.revisar_rebotes_anteriores, 25)


@app.post("/comunicaciones/rebotes/inhabilitar")
async def rebote_inhabilitar(request: Request):
    form = await request.form()
    member_id = form.get("member_id", "")
    email     = form.get("email", "")
    if member_id and email:
        pdb.update_email_status(member_id, email, "rebotado")
    return RedirectResponse("/comunicaciones/rebotes", status_code=303)


@app.post("/comunicaciones/rebotes/restaurar")
async def rebote_restaurar(email: str = Form(...), member_id: str = Form(""), prospecto_id: str = Form("")):
    """Falso positivo: el email vuelve a recibir comunicaciones."""
    pdb.restaurar_email_rebotado(email, member_id=member_id, prospecto_id=prospecto_id)
    return RedirectResponse("/comunicaciones/rebotes?ok=" + _quote(f"{email} vuelve a recibir correos"),
                            status_code=303)


# ── Portal de socios ──────────────────────────────────────────────────────────
def _portal_autorizado(request: Request, secreto: str) -> bool:
    ip = seguridad.ip_cliente(request)
    if not _portal_fallos.permitido(ip):
        return False
    if seguridad.iguales(request.headers.get("authorization", ""), f"Bearer {secreto}" if secreto else ""):
        return True
    _portal_fallos.sumar(ip)
    return False


def _avisar_cambio_portal(que: str) -> None:
    """Todo cambio de identidad que llega por el portal lo ve el equipo."""
    try:
        agente_correo._tg("sendMessage", chat_id=agente_correo.TELEGRAM_CHAT_ID,
                          text=f"🔐 El portal cambió el {que}. Si el socio no lo pidió, revísalo hoy.")
    except Exception as e:  # noqa: BLE001
        print(f"[portal] no se pudo avisar el cambio: {e}")


@app.get("/api/portal/member-status")
def portal_member_status(
    request: Request,
    email: str = Query(...),
    wp_user_id: int = Query(None),
):
    from config.settings import PORTAL_SECRET
    if not _portal_autorizado(request, PORTAL_SECRET):
        return JSONResponse({"error": "No autorizado"}, status_code=401)
    if not email or "@" not in email:
        return JSONResponse({"error": "Email inválido"}, status_code=400)
    return portal_routes.build_member_status(email, wp_user_id=wp_user_id)


@app.post("/webhook/woocommerce/order")
async def portal_wc_webhook(request: Request):
    return await portal_routes.handle_wc_webhook(request)


# ── WooCommerce orders ─────────────────────────────────────────────────────────

@app.get("/wc-orders", response_class=HTMLResponse)
def wc_orders_page(
    request: Request,
    page: int = Query(1, ge=1),
    status: str = Query("any"),
    search: str = Query(""),
    year: str = Query(""),
):
    from webapp.wc_client import get_orders
    wc_map = portal_db.get_wc_product_map()

    error = None
    orders_out = []
    total_pages = 1

    after = f"{year}-01-01T00:00:00" if year else None
    before = f"{year}-12-31T23:59:59" if year else None

    try:
        raw_orders, total_pages = get_orders(
            page=page,
            per_page=50,
            status=status if status != "any" else None,
            after=after,
            before=before,
            search=search or None,
        )

        for o in raw_orders:
            order_id      = o["id"]
            customer_id   = o.get("customer_id") or 0
            billing_email = o.get("billing", {}).get("email", "")
            billing_name  = f"{o.get('billing',{}).get('first_name','')} {o.get('billing',{}).get('last_name','')}".strip()
            total         = o.get("total", "0.00")
            date_str      = (o.get("date_created") or "")[:10]
            wc_status     = o.get("status", "")
            payment_method = o.get("payment_method_title", "")

            # Productos comprados
            productos = []
            for item in o.get("line_items", []):
                pid = item.get("product_id")
                cfg = wc_map.get(pid, {})
                productos.append({
                    "nombre":      item.get("name", ""),
                    "product_id":  pid,
                    "descripcion": cfg.get("descripcion", ""),
                    "periodo":     cfg.get("periodo"),
                    "action":      cfg.get("action") or "",
                })

            periodo_guess = next((p["periodo"] for p in productos if p["periodo"]), None)

            # Cruce con MongoDB:
            # 1) por WC#id (webhook ya lo vinculó)
            # 2) por wp_user_id del cliente (más fiable que email)
            # 3) por email de facturación + período (fallback)
            mongo_pay = pdb.get_wc_payment(order_id)
            if not mongo_pay and customer_id:
                mongo_pay = pdb.get_wc_payment_by_wp_user_id(customer_id, periodo_guess)
            if not mongo_pay and billing_email:
                mongo_pay = pdb.get_wc_payment_by_email(billing_email, periodo_guess)
                # Persistir el wp_user_id la primera vez que se cruza por email
                if mongo_pay and customer_id:
                    pdb.auto_set_wp_user_id(mongo_pay["member_id"], customer_id)

            orders_out.append({
                "order_id":      order_id,
                "date":          date_str,
                "billing_name":  billing_name,
                "billing_email": billing_email,
                "total":         total,
                "wc_status":     wc_status,
                "payment_method": payment_method,
                "productos":     productos,
                "mongo":         mongo_pay,
            })

    except Exception as exc:
        error = str(exc)

    return templates.TemplateResponse(request, "wc_orders.html", _ctx(request,
        orders=orders_out,
        page=page,
        total_pages=total_pages,
        status=status,
        search=search,
        year=year,
        error=error,
    ))


@app.get("/sync-usuarios", response_class=HTMLResponse)
def sync_usuarios_page(
    request: Request,
    page: int = Query(1, ge=1),
    filtro: str = Query("sin_match"),
    search: str = Query(""),
):
    from webapp.wc_client import get_customers

    error = None
    customers_out = []
    total_pages = 1

    try:
        raw, total_pages = get_customers(page=page, per_page=100)
        for c in raw:
            email = (c.get("email") or "").strip().lower()
            nombre = f"{c.get('first_name','')} {c.get('last_name','')}".strip()
            wc_id = c.get("id")
            fecha_reg = (c.get("date_created") or "")[:10]

            if search and search.lower() not in email and search.lower() not in nombre.lower():
                continue

            mongo = pdb.get_member_by_email_exact(email) if email else None
            status = "match" if mongo else "sin_match"

            # Persistir wp_user_id automáticamente cuando hay match por email
            if mongo and wc_id:
                pdb.auto_set_wp_user_id(mongo["member_id"], wc_id)

            if filtro == "match" and status != "match":
                continue
            if filtro == "sin_match" and status != "sin_match":
                continue

            customers_out.append({
                "wc_id":    wc_id,
                "email":    email,
                "nombre":   nombre,
                "fecha_reg": fecha_reg,
                "status":   status,
                "mongo":    mongo,
            })
    except Exception as exc:
        error = str(exc)

    return templates.TemplateResponse(request, "sync_usuarios.html", _ctx(request,
        customers=customers_out,
        page=page,
        total_pages=total_pages,
        filtro=filtro,
        search=search,
        error=error,
    ))


@app.post("/sync-usuarios/vincular")
async def sync_vincular_usuario(request: Request):
    body = await request.json()
    wc_email    = (body.get("wc_email")  or "").strip()
    member_id   = (body.get("member_id") or "").strip()
    wp_user_id  = body.get("wp_user_id") or None
    if wp_user_id:
        wp_user_id = int(wp_user_id)
    if not wc_email or not member_id:
        return JSONResponse({"ok": False, "error": "wc_email y member_id requeridos"}, status_code=400)
    result = pdb.vincular_wp_usuario(wc_email, member_id, wp_user_id=wp_user_id)
    return JSONResponse(result)


@app.post("/wc-orders/{order_id}/vincular")
async def wc_vincular(order_id: int, request: Request):
    body = await request.json()
    member_id    = (body.get("member_id") or "").strip()
    wc_email     = (body.get("wc_email")  or "").strip()
    periodo      = (body.get("periodo")   or "").strip()
    cuota_numero = body.get("cuota_numero")
    if cuota_numero is not None:
        cuota_numero = int(cuota_numero)
    if not member_id:
        return JSONResponse({"ok": False, "error": "member_id es requerido"}, status_code=400)
    result = pdb.vincular_wc_order(order_id, member_id, wc_email, periodo, cuota_numero)
    return JSONResponse(result)


@app.post("/api/portal/update-alternative-email")
async def portal_update_alt_email(request: Request):
    from config.settings import PORTAL_SECRET
    if not _portal_autorizado(request, PORTAL_SECRET):
        return JSONResponse({"error": "No autorizado"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "JSON inválido"}, status_code=400)
    primary_email     = (body.get("primary_email") or "").strip().lower()
    alternative_email = (body.get("alternative_email") or "").strip().lower()
    wp_user_id        = body.get("wp_user_id") or None
    if wp_user_id:
        wp_user_id = int(wp_user_id)
    if not primary_email or "@" not in primary_email:
        return JSONResponse({"error": "primary_email inválido"}, status_code=400)
    if not alternative_email or "@" not in alternative_email:
        return JSONResponse({"error": "alternative_email inválido"}, status_code=400)
    if not email_valido(alternative_email):
        return JSONResponse({"error": "alternative_email inválido"}, status_code=400)
    result = portal_routes.update_alternative_email(primary_email, alternative_email, wp_user_id=wp_user_id)
    if result.get("ok"):
        _avisar_cambio_portal(f"correo alternativo de {result.get('member_id')} → {alternative_email}")
    return result


@app.post("/api/portal/update-dni")
async def portal_update_dni(request: Request):
    from config.settings import PORTAL_SECRET
    if not _portal_autorizado(request, PORTAL_SECRET):
        return JSONResponse({"error": "No autorizado"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "JSON inválido"}, status_code=400)
    primary_email = (body.get("primary_email") or "").strip().lower()
    dni           = (body.get("dni") or "").strip()
    wp_user_id    = body.get("wp_user_id") or None
    if wp_user_id:
        wp_user_id = int(wp_user_id)
    if not primary_email or "@" not in primary_email:
        return JSONResponse({"error": "primary_email inválido"}, status_code=400)
    if not dni:
        return JSONResponse({"error": "dni vacío"}, status_code=400)
    if not re.fullmatch(r"[A-Za-z0-9-]{8,15}", dni):
        return JSONResponse({"error": "dni inválido"}, status_code=400)
    result = portal_routes.update_member_dni_by_email(primary_email, dni, wp_user_id=wp_user_id)
    if result.get("ok"):
        _avisar_cambio_portal(f"DNI de {result.get('member_id')}")
    return result


# ── Auth ──────────────────────────────────────────────────────────────────────
# Dos formas de entrar con la misma cuenta (users): contraseña, si tiene, o un código de 6 dígitos a su correo,
# como en la página web. El código del panel es aparte (propósito «panel»): uno de la web nunca abre el panel,
# y la sesión de la web (cookie ipidet_web) tampoco. Solo recibe código un correo con cuenta activa en Usuarios;
# la respuesta es la misma exista o no, para no revelar quién tiene acceso.

def _abrir_sesion_panel(request: Request, user: dict, metodo: str, next_: str) -> RedirectResponse:
    _clear_login_attempts(user["email"])
    request.session.clear()  # evita fijar la sesión
    request.session["user_email"] = user["email"]
    request.session["user_role"] = user["role"]
    try:
        auth.registrar_ingreso(user["email"], seguridad.ip_cliente(request), metodo)
    except Exception as e:  # noqa: BLE001 — anotar el ingreso nunca impide entrar
        print(f"[auth] No se anotó el ingreso: {e}")
    return RedirectResponse(seguridad.ruta_interna(next_), status_code=302)


def _login(request: Request, **kw):
    datos = {"next": "/", "error": "", "paso": "", "email": "", "reto": "", "aviso": ""}
    datos.update(kw)
    return templates.TemplateResponse(request, "login.html", datos)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", error: str = ""):
    if request.session.get("user_email"):
        return RedirectResponse("/", status_code=302)
    return _login(request, next=next, error=error)


@app.post("/login")
async def login_post(
    request: Request,
    email: str = Form(...),
    password: str = Form(""),
    next: str = Form("/"),
):
    email_norm = email.strip().lower()
    ip = seguridad.ip_cliente(request)
    if not _login_por_ip.permitido(ip) or not _check_login_allowed(email_norm):
        return _login(request, next=next, email=email_norm,
                      error="Demasiados intentos fallidos. Intenta de nuevo en 15 minutos.")
    user = auth.get_user(email)
    if not user or not auth.verify_password(password, user.get("password_hash")):
        _login_por_ip.sumar(ip)
        count = _record_login_failure(email_norm)
        remaining = max(0, 5 - count)
        msg = "Correo o contraseña incorrectos. Si tu cuenta no tiene contraseña, pide un código a tu correo."
        if remaining < 3:
            msg += f" {remaining} intento(s) restante(s) antes del bloqueo."
        return _login(request, next=next, email=email_norm, error=msg)
    return _abrir_sesion_panel(request, user, "contraseña", next)


@app.post("/login/codigo")
def login_codigo(request: Request, tareas: BackgroundTasks, email: str = Form(...), next: str = Form("/")):
    """Manda un código de 6 dígitos al correo, si tiene una cuenta activa del panel."""
    from webapp.sitio import avisos as _avisos_web, cuentas as _cuentas_web
    email_norm = email.strip().lower()[:200]
    ip = seguridad.ip_cliente(request)
    if not _cuentas_web.permitido(f"panel-codigo-ip:{ip}", 10, 3600) or \
            not _cuentas_web.permitido(f"panel-codigo:{email_norm}", 5, 3600):
        return _login(request, next=next, email=email_norm,
                      error="Pediste varios códigos seguidos. Espera unos minutos e inténtalo de nuevo.")
    reto, numero = _cuentas_web.crear_codigo(email_norm, proposito="panel")
    if auth.get_user(email_norm):
        tareas.add_task(_avisos_web.correo, email_norm, f"{numero} es tu código para el panel de IPIDET", [
            "Usa este código para entrar al panel de administración de IPIDET.",
            f"Vence en {_cuentas_web.MINUTOS_CODIGO} minutos y sirve una sola vez. Si no lo pediste, ignora este correo "
            "y avisa al equipo: nadie puede entrar sin el código.",
        ], None, numero)
    resp = _login(request, next=next, email=email_norm, reto=reto, paso="codigo",
                  aviso="Si ese correo tiene acceso al panel, te llegó un código. Revisa también la carpeta de spam.")
    resp.background = tareas
    return resp


@app.post("/login/verificar")
def login_verificar(request: Request, reto: str = Form(...), codigo: str = Form(...), email: str = Form(""),
                    next: str = Form("/")):
    from webapp.sitio import cuentas as _cuentas_web
    ip = seguridad.ip_cliente(request)
    if not _cuentas_web.permitido(f"panel-verificar-ip:{ip}", 30, 3600):
        return _login(request, next=next, email=email, error="Demasiados intentos. Espera unos minutos.")
    correo = _cuentas_web.verificar_codigo(reto[:80], re.sub(r"\D", "", codigo), proposito="panel")
    user = auth.get_user(correo) if correo else None
    if not user:
        return _login(request, next=next, email=email, reto=reto, paso="codigo",
                      error="El código no es correcto o ya venció. Puedes pedir otro.")
    return _abrir_sesion_panel(request, user, "código al correo", next)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=302)


# ── Mi cuenta (cualquier usuario del panel) ───────────────────────────────────

def _fecha_hora_lima(valor) -> str:
    if not isinstance(valor, datetime):
        return ""
    from zoneinfo import ZoneInfo
    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)   # MongoDB devuelve las fechas sin zona (UTC)
    return valor.astimezone(ZoneInfo("America/Lima")).strftime("%d/%m/%Y %H:%M")


def _ingresos_txt(doc: dict, n: int = 10) -> list[dict]:
    return [{"fecha": _fecha_hora_lima(i.get("fecha")), "metodo": i.get("metodo") or "", "ip": i.get("ip") or ""}
            for i in reversed((doc.get("ingresos") or [])[-n:])]


@app.get("/mi-cuenta", response_class=HTMLResponse)
def mi_cuenta(request: Request):
    email = request.session.get("user_email", "")
    doc = auth.users_col.find_one({"email": email}) or {}
    acc = auth.acceso(email) or {"role": "viewer", "permisos": {}, "acciones": [], "por_cargo": []}
    return templates.TemplateResponse(request, "mi_cuenta.html", _ctx(
        request, cuenta_acc=acc, tiene_clave=bool(doc.get("password_hash")), min_clave=auth.MIN_CLAVE,
        ingresos_txt=_ingresos_txt(doc), acciones_etiqueta=auth.ACCION_ETIQUETA, niveles=auth.NIVELES))


@app.post("/mi-cuenta/clave")
async def mi_cuenta_clave(request: Request):
    """Cambia la contraseña propia. Si ya tiene una, pide la actual; si entra solo con código, puede crear una."""
    form = await request.form()
    email = request.session.get("user_email", "")
    doc = auth.users_col.find_one({"email": email}, {"password_hash": 1})
    if not doc:
        return RedirectResponse("/login", status_code=302)
    actual, nueva = str(form.get("actual") or ""), str(form.get("nueva") or "")
    if doc.get("password_hash") and not auth.verify_password(actual, doc["password_hash"]):
        return RedirectResponse("/mi-cuenta?error=" + _quote("La contraseña actual no es correcta."), status_code=303)
    if not nueva:
        return RedirectResponse("/mi-cuenta?error=" + _quote("Escribe la contraseña nueva."), status_code=303)
    if nueva != str(form.get("repetir") or ""):
        return RedirectResponse("/mi-cuenta?error=" + _quote("Las dos contraseñas nuevas no coinciden."), status_code=303)
    try:
        auth.set_password(str(doc["_id"]), nueva)
    except ValueError as e:
        return RedirectResponse("/mi-cuenta?error=" + _quote(str(e)), status_code=303)
    return RedirectResponse("/mi-cuenta?ok=" + _quote("Contraseña guardada."), status_code=303)


# ── Admin: gestión de usuarios ────────────────────────────────────────────────

def _niveles_del_form(form) -> dict:
    """Un <select name="nivel_<seccion>"> por sección: "" (sin acceso), "ver" o "editar"."""
    return {k: form.get(f"nivel_{k}") for k in auth.ALL_SECTIONS if form.get(f"nivel_{k}") in auth.NIVELES}


def _permisos_del_form(form) -> list[str]:
    """Secciones con su nivel y las acciones delicadas marcadas (<input name="accion">)."""
    return auth.escribir_permisos(_niveles_del_form(form), form.getlist("accion"))


def _solo_admin_usuarios(request: Request) -> bool:
    return request.session.get("user_role") == "admin"


def _volver_usuarios(ok: str = "", error: str = "") -> RedirectResponse:
    return RedirectResponse("/admin/users?" + urlencode({"error": error} if error else {"ok": ok}), status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request, email: str = ""):
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    users = auth.list_users()
    permisos_cargos = auth.get_permisos_cargos()
    for u in users:
        u["niveles"] = auth.leer_permisos(u.get("permisos"))
        u["acciones"] = sorted(auth.leer_acciones(u.get("permisos")))
        a = auth.acceso(u["email"]) if u.get("active", True) else None
        u["por_cargo"] = (a or {}).get("por_cargo") or []
        u["efectivos"] = (a or {}).get("permisos") or u["niveles"]
        u["acciones_efectivas"] = (a or {}).get("acciones") or u["acciones"]
        # Permisos propios que su cargo ya le da: los conservaría al terminar su gestión (aviso ámbar)
        u["repetidos"] = (auth.repetidos_con_cargo(u["email"], u.get("permisos"), permisos_cargos)
                          if u["por_cargo"] and u.get("role") != "admin" else {})
        u["ultimo_txt"] = _fecha_hora_lima(u.get("ultimo_ingreso"))
        u["ingresos_txt"] = _ingresos_txt(u)
        u.pop("ingresos", None)
        u.pop("ultimo_ingreso", None)
        u.pop("clave_cambiada_at", None)
    # Activos primero; dentro, administradores primero y luego por correo.
    users.sort(key=lambda u: (u.get("active") is False, u.get("role") != "admin", u["email"]))
    # El panel está en desarrollo: partes nuevas sin sección (solo las usa un administrador hasta asignarlas).
    sin_seccion = auth.rutas_sin_seccion(app, lambda r: r in _PUBLIC_PATHS or r.startswith(_PUBLIC_PREFIXES))
    acciones_por = {}
    for acc, sec, etiqueta in auth.ACCIONES:
        acciones_por.setdefault(sec, []).append((acc, etiqueta))
    grupos: dict = {}
    for k, label, icon, grupo in auth.SECCIONES:
        grupos.setdefault(grupo, []).append((k, label, icon, acciones_por.get(k, [])))
    return templates.TemplateResponse(request, "users.html", _ctx(request,
        users=users, grupos_secciones=grupos, niveles=auth.NIVELES, perfiles=auth.get_perfiles(),
        secciones_orden=[[k, label, [list(a) for a in acciones_por.get(k, [])]] for k, label, _i, _g in auth.SECCIONES],
        acciones_etiqueta=auth.ACCION_ETIQUETA, min_clave=auth.MIN_CLAVE, sin_seccion=sin_seccion,
        inactivos=sum(1 for u in users if u.get("active") is False),
        cargos_consejo=_cargos_del_consejo(), email_nuevo=(email or "").strip()[:200]))


def _cargos_del_consejo() -> list[dict]:
    """Una fila por cargo (del catálogo y los vigentes que no están en él) con quién lo ocupa hoy, su cuenta del
    panel y lo que ve el cargo. Pocas consultas: consejo, socios y usuarios de una vez."""
    from webapp import organizacion
    catalogo = [c for c in catalogos.get_catalogo("cargos_consejo") if c]
    filas = [f for f in organizacion.consejo_col.find({}, {"member_id": 1, "cargo": 1, "desde": 1, "hasta": 1})
             if organizacion.es_vigente(f)]
    socios = {m["member_id"]: m for m in pdb.members_col.find(
        {"member_id": {"$in": [f.get("member_id") for f in filas]}},
        {"member_id": 1, "apellidos": 1, "nombres": 1, "emails": 1})}
    correos = {e["email"].strip().lower() for m in socios.values() for e in m.get("emails") or [] if e.get("email")}
    cuentas = {u["email"]: u for u in auth.users_col.find({"email": {"$in": list(correos)}},
                                                          {"email": 1, "role": 1, "active": 1})}
    permisos = auth.get_permisos_cargos()
    nombres = list(dict.fromkeys(catalogo + [f.get("cargo") or "" for f in filas if f.get("cargo")]))
    res, vistos = [], set()
    for cargo in nombres:
        clave = auth._clave_cargo(cargo)
        if clave in vistos:
            continue
        vistos.add(clave)
        ocupantes = []
        for f in filas:
            if auth._clave_cargo(f.get("cargo")) != clave:
                continue
            m = socios.get(f.get("member_id")) or {}
            emails = [e["email"].strip().lower() for e in m.get("emails") or []
                      if e.get("email") and e.get("estado") != "inhabilitado"]
            cuenta = next((cuentas[e] for e in emails if e in cuentas), None)
            ocupantes.append({
                "member_id": f.get("member_id"), "hasta": f.get("hasta") or "",
                "nombre": f"{(m.get('nombres') or '').strip()} {(m.get('apellidos') or '').strip()}".strip() or f.get("member_id"),
                "cuenta": cuenta["email"] if cuenta else "", "admin": bool(cuenta and cuenta.get("role") == "admin"),
                "inactiva": bool(cuenta and cuenta.get("active") is False),
                "email_sugerido": emails[0] if emails else ""})
        pc = permisos.get(clave) or {"permisos": {}, "acciones": []}
        res.append({"cargo": cargo, "clave": clave, "plazas": sum(1 for c in catalogo if auth._clave_cargo(c) == clave),
                    "fuera_catalogo": clave not in {auth._clave_cargo(c) for c in catalogo},
                    "ocupantes": ocupantes, "niveles": pc["permisos"], "acciones": pc["acciones"]})
    return res


@app.post("/admin/cargos")
async def admin_cargos(request: Request):
    """Qué ve quien ocupe hoy un cargo del consejo (Usuarios → Cargos del consejo)."""
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    cargo = str(form.get("cargo") or "").strip()
    validos = {c["clave"] for c in _cargos_del_consejo()}
    if auth._clave_cargo(cargo) not in validos:
        return _volver_usuarios(error="Ese cargo no está en el catálogo ni en el consejo vigente.")
    auth.set_permisos_cargo(cargo, _niveles_del_form(form), form.getlist("accion"))
    return RedirectResponse("/admin/users?" + urlencode({"ok": f"Permisos del cargo {cargo} guardados"}) + "#cargos",
                            status_code=303)


@app.post("/admin/users/add")
async def admin_add_user(request: Request):
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    role = "admin" if form.get("role") == "admin" else "viewer"
    permisos = _permisos_del_form(form) if role == "viewer" else []
    try:
        auth.create_user(str(form.get("email") or ""), str(form.get("password") or ""), role, permisos)
    except ValueError as e:
        return _volver_usuarios(error=str(e))
    return _volver_usuarios("Usuario creado. Puede entrar con un código a su correo"
                            + (" o con la contraseña que le diste." if form.get("password") else "."))


@app.post("/admin/users/{user_id}/permisos")
async def admin_update_permisos(request: Request, user_id: str):
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    auth.update_user_permisos(user_id, _permisos_del_form(form))
    return _volver_usuarios("Permisos guardados")


def _no_a_si_mismo(request: Request, user_id: str) -> str:
    u = auth.users_col.find_one({"_id": _oid(user_id)}, {"email": 1}) if _oid(user_id) else None
    if not u:
        return "No existe esa cuenta."
    if u["email"] == request.session.get("user_email"):
        return "No puedes cambiar tu propia cuenta desde aquí: pídeselo a otro administrador."
    return ""


@app.post("/admin/users/{user_id}/rol")
async def admin_user_rol(request: Request, user_id: str):
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    error = _no_a_si_mismo(request, user_id)
    if not error:
        try:
            auth.set_role(user_id, str(form.get("role") or ""))
        except ValueError as e:
            error = str(e)
    return _volver_usuarios("Rol cambiado", error)


@app.post("/admin/users/{user_id}/activo")
async def admin_user_activo(request: Request, user_id: str):
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    activo = form.get("activo") == "1"
    error = _no_a_si_mismo(request, user_id)
    if not error:
        try:
            auth.set_active(user_id, activo)
        except ValueError as e:
            error = str(e)
    return _volver_usuarios("Cuenta reactivada" if activo else "Cuenta desactivada", error)


@app.post("/admin/users/{user_id}/clave")
async def admin_user_clave(request: Request, user_id: str):
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    form = await request.form()
    error = _no_a_si_mismo(request, user_id)
    quitar = form.get("quitar") == "1"
    clave = "" if quitar else str(form.get("password") or "")
    if not error and not quitar and not clave:
        error = "Escribe la contraseña nueva."
    if not error:
        try:
            auth.set_password(user_id, clave)
        except ValueError as e:
            error = str(e)
    return _volver_usuarios("Contraseña quitada: entrará solo con código." if quitar else "Contraseña guardada.", error)


@app.post("/admin/perfiles")
async def admin_perfiles(request: Request):
    """Perfiles de acceso (JSON {perfiles: [{id, nombre, cargos, permisos: {seccion: nivel}, acciones: [..]}]})."""
    if not _solo_admin_usuarios(request):
        return JSONResponse({"ok": False, "error": "Solo un administrador edita los perfiles"}, status_code=403)
    data = await request.json()
    return {"ok": True, "perfiles": auth.set_perfiles(data.get("perfiles") or [])}


@app.post("/admin/users/{user_id}/quitar-repetidos")
async def admin_user_quitar_repetidos(request: Request, user_id: str):
    """Deja solo en el cargo los permisos que la cuenta repite con él (no cambia lo que hoy puede hacer)."""
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    try:
        rep = auth.quitar_repetidos_con_cargo(user_id)
    except ValueError as e:
        return _volver_usuarios(error=str(e))
    if not rep:
        return _volver_usuarios("No había permisos repetidos con su cargo.")
    return _volver_usuarios("Listo: esos permisos ahora vienen solo de su cargo y se irán cuando termine su gestión.")


@app.post("/admin/users/{user_id}/delete")
async def admin_delete_user(request: Request, user_id: str):
    if not _solo_admin_usuarios(request):
        return RedirectResponse("/", status_code=302)
    error = _no_a_si_mismo(request, user_id)
    if not error:
        try:
            auth.delete_user(user_id)
        except ValueError as e:
            error = str(e)
    return _volver_usuarios("Usuario eliminado", error)


# ── Cola de emails (agente de correos) ────────────────────────────────────────
# La lógica vive en webapp/agente_correo.py; estas rutas solo la exponen. IMAP, SMTP y
# Claude bloquean, así que corren en un hilo aparte para no frenar el servidor.

import asyncio
from functools import partial as _partial
from webapp import agente_correo, agente_db, firmas_correo
from webapp.agente_contexto import fecha_lima as _fecha_lima

templates.env.filters["fecha_hora_lima"] = lambda v: _fecha_lima(v, "%d/%m/%Y %H:%M") if v else "—"


async def _en_hilo(fn, *args, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(None, _partial(fn, *args, **kwargs))


def _usuario(request: Request) -> str:
    return request.session.get("user_email", "") or "equipo"


def _volver(request: Request, correo_id: str = "", **params) -> RedirectResponse:
    """A la cola con los mismos filtros; `correo_id` = el correo que queda abierto (vacío: el siguiente)."""
    from urllib.parse import urlencode, urlparse, parse_qsl
    url = urlparse(request.headers.get("referer") or "/inbox")
    query = {k: v for k, v in parse_qsl(url.query) if k not in ("ok", "msg", "error", "ver")}
    if correo_id:
        query["ver"] = correo_id
    query.update({k: v for k, v in params.items() if v})
    destino = url.path if url.path.startswith("/inbox") else "/inbox"
    return RedirectResponse(destino + ("?" + urlencode(query) if query else ""), status_code=303)


@app.get("/inbox", response_class=HTMLResponse)
def inbox_page(request: Request, vista: str = "atender", categoria: str = "",
               search: str = "", page: int = 1, ver: str = "", cuenta: str = ""):
    """Solo la lista: cada correo se lee al abrirlo (`/inbox/{id}/ficha`)."""
    from webapp import agente_aprendizaje
    if vista == "faqs":   # enlaces antiguos: las propuestas viven en FAQs
        return RedirectResponse("/faqs", status_code=302)
    if vista not in (*agente_db.VISTAS, "todos"):
        vista = "atender"
    cuentas_agente = list(agente_correo.cuentas())
    cuenta = cuenta.strip().lower() if cuenta.strip().lower() in cuentas_agente else ""
    correos, hay_mas = agente_db.listar(vista, categoria, search, page, cuenta=cuenta,
                                        principal=cuenta == agente_correo.cuenta_principal())
    conteos, por_categoria = agente_db.contar(vista)
    return templates.TemplateResponse(request, "inbox.html", _ctx(request,
        correos=correos, hay_mas=hay_mas, page=max(page, 1), vista=vista, categoria=categoria, search=search,
        ver=ver if re.fullmatch(r"[0-9a-f]{24}", ver) else "", conteos=conteos, por_categoria=por_categoria,
        categorias=catalogos.CATEGORIAS_CORREO, estados_correo=catalogos.ESTADOS_CORREO,
        agente_cfg=catalogos.get_agente_config(), agente_estado=agente_db.get_estado(), rehaciendo=conteos["rehaciendo"],
        preguntas=agente_aprendizaje.preguntas_con_correos() if vista == "atender" and page <= 1 else [],
        cuentas_agente=cuentas_agente, cuenta=cuenta, firmas_datos=_firmas_datos(firmas_correo.listar()),
    ))


def _firmas_datos(firmas: list[dict]) -> dict:
    return {"vistas": {f["id"]: firmas_correo.como_html(f, "/org/logo") for f in firmas},
            "por_cuenta": firmas_correo.por_cuenta(firmas), "general": firmas_correo.general()[1]}


@app.get("/inbox/{correo_id}/ficha", response_class=HTMLResponse)
def inbox_ficha(request: Request, correo_id: str):
    """Un correo con su borrador y acciones (HTML para el panel de la cola)."""
    c = agente_db.get_correo(correo_id)
    if not c:
        raise HTTPException(404)
    # A qué buzón llegó y desde cuál se responde (los anteriores a la multicuenta, la principal).
    c["cuenta_recibida"] = agente_correo.cuenta_de(c)
    c["cuenta_envio"] = c.get("enviado_desde") or agente_correo.cuenta_respuesta(c)
    c["chat_vista"] = _chat_vista(c)
    firmas = firmas_correo.listar()
    archivos = []
    if c.get("estado") in ("pendiente", "error"):
        c["copias_original"] = agente_correo.copias_del_original(c)
        c["borrador_vista"] = firmas_correo.sin_firma(c.get("respuesta_borrador"), firmas)
        c["firma_vista"] = firmas_correo.de_correo(c, c["cuenta_envio"], firmas)
        archivos = agente_db.archivos_de(correo_id)
    id_socio = c.get("member_id") or c.get("posible_member_id")
    socio = pdb.members_col.find_one({"member_id": id_socio}, {"apellidos": 1, "nombres": 1}) if id_socio else None
    evento = pdb.eventos_col.find_one({"_id": pdb.ObjectId(c["evento_id"])}, {"titulo": 1}) if c.get("evento_id") else None
    prospecto, postulacion = None, None
    if not c.get("member_id") and pdb.ObjectId.is_valid(c.get("prospecto_id") or ""):
        prospecto = pdb.publico_col.find_one({"_id": pdb.ObjectId(c["prospecto_id"])},
                                             {"nombre": 1, "apellido": 1, "estado": 1})
        postulacion = pdb.postulaciones_por_prospecto([c["prospecto_id"]]).get(c["prospecto_id"])
    return templates.TemplateResponse(request, "_inbox_ficha.html", {
        "c": c, "cid": correo_id, "archivos": archivos, "socio": socio, "evento": evento, "pr": prospecto, "po": postulacion,
        "categorias": catalogos.CATEGORIAS_CORREO, "estados_correo": catalogos.ESTADOS_CORREO,
        "agente_cfg": catalogos.get_agente_config(), "admin_forward": agente_correo.ADMIN_FORWARD_EMAIL,
        "cuentas_agente": list(agente_correo.cuentas()), "firmas": firmas, "firma_general": firmas_correo.general()[1],
        "estados_publico": catalogos.ESTADOS_PUBLICO, "etapas_postulante": catalogos.ETAPAS_POSTULANTE,
        "abiertas_postulante": catalogos.ETAPAS_POSTULANTE_ABIERTAS,
        # Solo personas: nada de avisos automáticos, proveedores ni el propio equipo.
        "puede_publico": bool(not c.get("member_id") and not c.get("filtrado_sin_ia") and c.get("categoria")
                              and c["categoria"] not in _CATEGORIAS_SIN_PUBLICO),
        "ext_adjunto": sorted(_EXT_ADJUNTO), "ext_imagen": sorted(_EXT_IMAGEN)})


@app.get("/inbox/{correo_id}/persona", response_class=HTMLResponse)
def inbox_persona(request: Request, correo_id: str):
    """Formulario para agregar a Público a quien escribió, o cambiar su estado y etiquetas (se pide al abrirlo)."""
    c = agente_db.get_correo(correo_id)
    if not c:
        raise HTTPException(404)
    pr = None
    if pdb.ObjectId.is_valid(c.get("prospecto_id") or ""):
        pr = pdb.publico_col.find_one({"_id": pdb.ObjectId(c["prospecto_id"])}, {"estado": 1, "tags": 1})
    return templates.TemplateResponse(request, "_inbox_persona.html", {
        "c": c, "cid": correo_id, "pr": pr, "estados_publico": catalogos.ESTADOS_PUBLICO,
        "sug": {} if pr else agente_correo.datos_para_publico(c, agente_correo._titulo_evento(c)),
        "etiquetas_publico": [t["tag"] for t in pdb.get_all_tags()],
        "titulos_publico": [] if pr else sorted(set(pdb.get_member_titulos()) | set(pdb.get_publico_titulos()))})


_CATEGORIAS_SIN_PUBLICO = ("automatico", "interno", "proveedor")


@app.get("/inbox/configuracion", response_class=HTMLResponse)
async def inbox_configuracion(request: Request):
    estado_tg = await _en_hilo(agente_correo.estado_webhook)
    return templates.TemplateResponse(request, "inbox_configuracion.html", _ctx(request,
        cfg=catalogos.get_agente_config(), estado=agente_db.get_estado(), uso=agente_db.resumen_uso(),
        categorias=catalogos.CATEGORIAS_CORREO, modos=catalogos.MODOS_AGENTE, modelos=catalogos.MODELOS_AGENTE,
        avisos_telegram=catalogos.TELEGRAM_AVISOS, esfuerzos=catalogos.ESFUERZOS_AGENTE,
        cuentas_estado=[{"cuenta": c, "principal": c == agente_correo.cuenta_principal(),
                         **agente_db.get_estado_cuenta(c, principal=c == agente_correo.cuenta_principal())}
                        for c in agente_correo.cuentas()],
        cuenta_2=agente_correo.cuenta_2(), cuenta_principal=agente_correo.cuenta_principal(),
        telegram=estado_tg, url_publica=agente_correo.url_plataforma(),
        bloqueados=agente_db.patrones_bloqueados(),
        firmas=firmas_correo.listar(), firmas_cuentas=_cuentas_de_firmas(),
    ))


def _chat_vista(doc: dict) -> list[dict]:
    return [{"rol": t.get("rol"), "texto": t.get("texto", ""), "usuario": t.get("usuario", ""),
             "fecha": _fecha_lima(t.get("fecha"), "%d/%m %H:%M") if t.get("fecha") else ""}
            for t in doc.get("chat") or []]


def _lista_lineas(texto: str) -> list[str]:
    return [l.strip().lower() for l in re.split(r"[\n,;]+", texto or "") if l.strip()]


@app.post("/inbox/encendido")
async def inbox_encendido(request: Request, activo: str = Form("")):
    """Botón Encender / Apagar: solo cambia si el agente revisa solo; el modo de envío no se toca."""
    encender = activo == "1"
    catalogos.set_agente_config({"activo": encender})
    cfg = catalogos.get_agente_config()
    if encender:
        modo = "solo prepara borradores" if cfg.get("modo") != "automatico" else "envía solo lo autorizado"
        msg = f"Agente encendido: revisará el correo cada {cfg.get('intervalo_min') or 20} min y {modo}"
    else:
        msg = "Agente apagado: ya no revisa el correo solo"
    destino = "/inbox/configuracion" if "/configuracion" in (request.headers.get("referer") or "") else "/inbox"
    from urllib.parse import urlencode
    return RedirectResponse(f"{destino}?{urlencode({'ok': msg})}", status_code=303)


@app.post("/inbox/configuracion")
async def inbox_configuracion_guardar(request: Request):
    form = await request.form()
    actual = catalogos.get_agente_config()

    def numero(clave, minimo, maximo, tipo=float):
        try:
            return max(minimo, min(maximo, tipo(form.get(clave))))
        except (TypeError, ValueError):
            return actual[clave]

    campos = {
        "activo": form.get("activo") == "1",
        "modo": form.get("modo") if form.get("modo") in catalogos.MODOS_AGENTE else "borrador",
        "esfuerzo": form.get("esfuerzo") if form.get("esfuerzo") in catalogos.ESFUERZOS_AGENTE else "medium",
        "telegram_avisos": form.get("telegram_avisos") if form.get("telegram_avisos") in catalogos.TELEGRAM_AVISOS else actual["telegram_avisos"],
        "telegram_hora": numero("telegram_hora", 0, 23, int),
        "intervalo_min": numero("intervalo_min", 1, 60, int),
        "max_por_ciclo": numero("max_por_ciclo", 1, 50, int),
        "umbral_auto": numero("umbral_auto", 0.5, 1.0),
        "max_auto_por_remitente_dia": numero("max_auto_por_remitente_dia", 1, 10, int),
        "max_auto_dia": numero("max_auto_dia", 1, 500, int),
        "firma": (form.get("firma") or "").strip(),
        "estilo": (form.get("estilo") or "").strip(),
        "informacion_adicional": (form.get("informacion_adicional") or "").strip(),
        "remitentes_internos": _lista_lineas(form.get("remitentes_internos")),
        "remitentes_ignorar": _lista_lineas(form.get("remitentes_ignorar")),
        "remitentes_permitidos": _lista_lineas(form.get("remitentes_permitidos")),
    }
    modelo = form.get("modelo") or ""
    if modelo in catalogos.MODELOS_AGENTE and modelo != actual["modelo"]:
        campos["modelo"] = modelo
        campos.update(zip(("precio_entrada", "precio_salida", "precio_cache_lectura", "precio_cache_escritura"),
                          catalogos.MODELOS_AGENTE[modelo][1]))
    if form.get("matricular_publico_presente"):
        campos["matricular_publico"] = form.get("matricular_publico") == "1"
        campos["telegram_consultas_publico"] = form.get("telegram_consultas_publico") == "1"
        campos["datos_socio_en_borradores"] = form.get("datos_socio_en_borradores") == "1"
        campos["aprender_de_respuestas"] = form.get("aprender_de_respuestas") == "1"
        campos["automejorar_faqs"] = form.get("automejorar_faqs") == "1"
    if form.get("categorias_cuenta_2_presente"):
        campos["categorias_cuenta_2"] = [k for k in form.getlist("categorias_cuenta_2")
                                         if k in catalogos.CATEGORIAS_CORREO]
    catalogos.set_agente_config(campos)
    return RedirectResponse("/inbox/configuracion?ok=Configuración guardada", status_code=303)


@app.post("/inbox/revisar-ahora")
async def inbox_revisar_ahora(request: Request, recientes: int = Form(0)):
    if recientes > 0:
        try:
            await _en_hilo(agente_correo.retroceder, recientes)
        except Exception as e:
            return _volver(request, error=f"No se pudo conectar con Gmail: {e}")
    resumen = await _en_hilo(agente_correo.ciclo, True)
    if resumen.get("omitido"):
        return _volver(request, msg=resumen["omitido"])
    if resumen.get("error"):
        return _volver(request, error=f"La revisión falló: {resumen['error']}")
    return _volver(request, ok=(f"Revisión lista: {resumen.get('nuevos', 0)} correos nuevos, "
                                f"{resumen.get('analizados', 0)} por atender, "
                                f"{resumen.get('enviados_solos', 0)} respondidos por el agente."))


@app.post("/inbox/telegram/conectar")
async def inbox_telegram_conectar(request: Request):
    ok, detalle = await _en_hilo(agente_correo.configurar_webhook)
    destino = "/inbox/configuracion?" + (urlencode({"ok": "Telegram conectado"}) if ok else urlencode({"error": detalle}))
    return RedirectResponse(destino, status_code=303)


@app.post("/inbox/{correo_id}/enviar")
async def inbox_enviar(request: Request, correo_id: str, respuesta: str = Form(""), desde: str = Form(""),
                       cc: str = Form(""), cco: str = Form(""), firma: str = Form("")):
    desde = desde.strip().lower()
    copias, malas = agente_correo.leer_copias(cc)
    ocultas, malas_o = agente_correo.leer_copias(cco)
    if malas or malas_o:
        agente_db.actualizar(correo_id, {"respuesta_borrador": respuesta.strip()})
        return _volver(request, correo_id, error=f"Revisa estas direcciones: {', '.join(malas + malas_o)}")
    agente_db.actualizar(correo_id, {"respuesta_cc": copias, "respuesta_cco": ocultas})
    doc = agente_db.get_correo(correo_id)
    if doc and desde in agente_correo.cuentas() and desde != agente_correo.cuenta_respuesta(doc):
        agente_db.actualizar(correo_id, {"cuenta_respuesta": desde, "cuenta_respuesta_manual": True},
                             accion="cuenta de respuesta cambiada", usuario=_usuario(request), detalle=desde)
    if doc and firma and firmas_correo.valida(firma, firmas_correo.listar()):
        agente_db.actualizar(correo_id, {"firma": firma})
    ok, detalle = await _en_hilo(agente_correo.enviar_respuesta, correo_id, respuesta, _usuario(request),
                                 cc=copias, cco=ocultas)
    if not ok:
        agente_db.actualizar(correo_id, {"respuesta_borrador": respuesta.strip()})
    return _volver(request, "" if ok else correo_id, **({"ok": detalle} if ok else {"error": detalle}))


@app.post("/inbox/{correo_id}/copias")
async def inbox_copias(request: Request, correo_id: str):
    """Guarda CC y CCO del borrador mientras se escriben: así también salen si se aprueba desde Telegram."""
    datos = await request.json()
    copias, malas = agente_correo.leer_copias(datos.get("cc") or "")
    ocultas, malas_o = agente_correo.leer_copias(datos.get("cco") or "")
    doc = agente_db.get_correo(correo_id)
    if not doc or doc.get("estado") not in ("pendiente", "error"):
        return JSONResponse({"ok": False, "error": "Este correo ya no está por atender"}, status_code=400)
    agente_db.actualizar(correo_id, {"respuesta_cc": copias, "respuesta_cco": ocultas})
    return {"ok": True, "cc": copias, "cco": ocultas, "invalidos": malas + malas_o}


@app.post("/inbox/{correo_id}/firma")
async def inbox_firma(request: Request, correo_id: str):
    """Guarda la firma elegida para la respuesta: así también sale si se aprueba desde Telegram."""
    firma = str((await request.json()).get("firma") or "")
    doc = agente_db.get_correo(correo_id)
    if not doc or doc.get("estado") not in ("pendiente", "error"):
        return JSONResponse({"ok": False, "error": "Este correo ya no está por atender"}, status_code=400)
    if not firmas_correo.valida(firma, firmas_correo.listar()):
        return JSONResponse({"ok": False, "error": "Esa firma ya no existe: recarga la página"}, status_code=400)
    agente_db.actualizar(correo_id, {"firma": firma})
    return {"ok": True}


def _cuentas_de_firmas() -> list[str]:
    """Cuentas que pueden tener firma propia: las del servidor y las ya asignadas."""
    return list(dict.fromkeys([*agente_correo.cuentas(), *firmas_correo.por_cuenta(firmas_correo.listar())]))


@app.post("/inbox/configuracion/firmas")
async def inbox_firmas_guardar(request: Request):
    """JSON {firmas: [...], probar}: con `probar` solo devuelve cómo se ven; sin él, las guarda."""
    datos = await request.json()
    firmas, errores = firmas_correo.validar(datos.get("firmas"), _cuentas_de_firmas())
    if datos.get("probar"):
        return {"ok": True, "vistas": [firmas_correo.como_html(f, "/org/logo") for f in firmas], "errores": errores}
    if errores:
        return JSONResponse({"ok": False, "error": "Revisa los campos marcados", "errores": errores}, status_code=400)
    firmas_correo.guardar(firmas)
    return {"ok": True, "firmas": firmas}


@app.post("/inbox/{correo_id}/reescribir")
async def inbox_reescribir(request: Request, correo_id: str):
    datos = await request.json()
    instruccion = (datos.get("instruccion") or "").strip()
    completados = [d for d in (datos.get("datos") or []) if isinstance(d, dict)]
    if not instruccion and not any((d.get("respuesta") or "").strip() for d in completados):
        return JSONResponse({"ok": False, "error": "Escribe un dato o qué cambiar."}, status_code=400)
    borrador = (datos.get("borrador") or "").strip()
    if borrador:
        agente_db.actualizar(correo_id, {"respuesta_borrador": borrador})
    ok, resultado, nota = await _en_hilo(agente_correo.reescribir, correo_id, instruccion, _usuario(request), completados)
    if not ok:
        return JSONResponse({"ok": False, "error": resultado}, status_code=502)
    doc = agente_db.get_correo(correo_id) or {}
    return {"ok": True, "respuesta": firmas_correo.sin_firma(resultado), "nota": nota, "datos_faltantes": doc.get("datos_faltantes") or [],
            "chat": _chat_vista(doc)}


@app.post("/inbox/{correo_id}/reenviar")
async def inbox_reenviar(request: Request, correo_id: str, destino: str = Form(""), nota: str = Form("")):
    ok, detalle = await _en_hilo(agente_correo.reenviar, correo_id, destino, nota.strip(), _usuario(request))
    return _volver(request, "" if ok else correo_id, **({"ok": detalle} if ok else {"error": detalle}))


@app.post("/inbox/descartar")
async def inbox_descartar_varios(request: Request, ids: List[str] = Form(default=[])):
    """Los elegidos en la lista dejan de esperar respuesta. No se borran: quedan en «Sin respuesta» y se pueden reabrir."""
    ids = [i for i in ids if re.fullmatch(r"[0-9a-f]{24}", i)][:100]
    hechos = await _en_hilo(agente_correo.descartar_varios, ids, _usuario(request))
    return _volver(request, ok=f"{hechos} correo{'s' if hechos != 1 else ''} sin respuesta pendiente")


@app.post("/inbox/rehacer")
async def inbox_rehacer(request: Request):
    """Vuelve a redactar los borradores que nadie del equipo tocó, con las FAQs y datos de hoy. Nada se envía."""
    n = agente_db.marcar_para_rehacer()
    if n:
        agente_correo.rehacer_en_segundo_plano()
    return _volver(request, ok=f"Rehaciendo {n} borradores: tarda unos segundos por correo y puedes seguir trabajando" if n else "",
                   msg="" if n else "No hay borradores por rehacer")


@app.post("/inbox/{correo_id}/descartar")
async def inbox_descartar(request: Request, correo_id: str, bloquear: str = Form("")):
    await _en_hilo(agente_correo.descartar, correo_id, _usuario(request), bloquear == "1")
    return _volver(request, ok="Remitente bloqueado" if bloquear == "1" else "Correo descartado")


@app.post("/inbox/{correo_id}/reabrir")
async def inbox_reabrir(request: Request, correo_id: str):
    agente_db.actualizar(correo_id, {"estado": "pendiente"}, accion="reabierto", usuario=_usuario(request))
    return _volver(request, correo_id, ok="El correo volvió a la cola")


@app.post("/inbox/{correo_id}/reprocesar")
async def inbox_reprocesar(request: Request, correo_id: str):
    resultado = await _en_hilo(agente_correo.reprocesar, correo_id)
    if resultado == "errores":
        doc = agente_db.get_correo(correo_id) or {}
        return _volver(request, correo_id, error=doc.get("error") or "No se pudo analizar")
    return _volver(request, correo_id, ok="Correo analizado de nuevo")


@app.post("/inbox/{correo_id}/vincular-socio")
async def inbox_vincular_socio(request: Request, correo_id: str, member_id: str = Form("")):
    member_id = member_id.strip().upper()
    if member_id and not pdb.members_col.find_one({"member_id": member_id}, {"_id": 1}):
        return _volver(request, correo_id, error=f"No existe el socio {member_id}")
    agente_db.actualizar(correo_id, {"member_id": member_id or None, "posible_member_id": None},
                         accion="socio vinculado", usuario=_usuario(request), detalle=member_id)
    return _volver(request, correo_id, ok="Socio vinculado al correo")


@app.post("/inbox/{correo_id}/publico")
async def inbox_publico(request: Request, correo_id: str):
    """Agrega a Público a quien escribió (o cambia su estado y etiquetas) y une sus correos a la ficha."""
    form = await request.form()
    try:
        r = agente_correo.registrar_remitente(
            correo_id, usuario=_usuario(request),
            datos={k: str(form.get(k) or "") for k in ("nombre", "apellido", "celular", "titulo", "empresa", "ciudad", "notas")},
            estado=str(form.get("estado") or ""), tags=[t for t in form.getlist("tags") if isinstance(t, str)])
    except ValueError as e:
        return _volver(request, correo_id, error=str(e))
    texto = "Agregado a Público" if r["publico_creado"] else "Ficha en Público actualizada"
    if r.get("postulante_id"):
        texto += " y registrado en Postulantes" if r.get("postulacion_creada") else "; ya estaba en Postulantes"
    return _volver(request, correo_id, ok=texto)


@app.post("/inbox/{correo_id}/postulante")
async def inbox_postulante(request: Request, correo_id: str):
    """Registra en Postulantes a quien escribió (y en Público si aún no estaba): mismo camino que el agente."""
    try:
        r = agente_correo.registrar_remitente(correo_id, usuario=_usuario(request), postular=True)
    except ValueError as e:
        return _volver(request, correo_id, error=str(e))
    return _volver(request, correo_id, ok="Registrado en Postulantes" if r.get("postulacion_creada") else "Ya estaba en Postulantes")


# Lo que acepta Brevo como adjunto (rechaza el envío completo si llega otro tipo).
_EXT_ADJUNTO = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "rtf", "txt", "csv",
                "jpg", "jpeg", "png", "gif", "zip", "ics"}
_EXT_IMAGEN = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif"}
_MAX_ARCHIVO = 8 * 1024 * 1024        # por archivo
_MAX_TOTAL_RESPUESTA = 15 * 1024 * 1024  # todo lo de una respuesta (Brevo admite hasta 20 MB por correo)


@app.post("/inbox/{correo_id}/archivos")
async def inbox_archivo_subir(request: Request, correo_id: str, archivo: UploadFile = File(...),
                              tipo: str = Form("adjunto")):
    """Carga un adjunto o una imagen para la respuesta. Devuelve JSON con lo cargado."""
    doc = agente_db.get_correo(correo_id)
    if not doc or doc.get("estado") not in ("pendiente", "error"):
        return JSONResponse({"ok": False, "error": "Este correo ya no está por atender"}, status_code=400)
    tipo = "imagen" if tipo == "imagen" else "adjunto"
    nombre = re.sub(r"[\\/:*?\"<>|\[\]\r\n]+", "_", (archivo.filename or "archivo").strip())[:120] or "archivo"
    ext = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
    if tipo == "imagen" and ext not in _EXT_IMAGEN:
        return JSONResponse({"ok": False, "error": "Para el texto usa una imagen JPG, PNG o GIF"}, status_code=400)
    if tipo == "adjunto" and ext not in _EXT_ADJUNTO:
        return JSONResponse({"ok": False, "error": f"No se puede adjuntar un .{ext or 'sin extensión'}. "
                             "Usa PDF, Word, Excel, PowerPoint, imagen o ZIP."}, status_code=400)
    datos = await archivo.read()
    if not datos:
        return JSONResponse({"ok": False, "error": "El archivo está vacío"}, status_code=400)
    if len(datos) > _MAX_ARCHIVO:
        return JSONResponse({"ok": False, "error": "El archivo pesa más de 8 MB"}, status_code=400)
    existentes = agente_db.archivos_de(correo_id)
    if sum(a["tamano"] for a in existentes) + len(datos) > _MAX_TOTAL_RESPUESTA:
        return JSONResponse({"ok": False, "error": "Entre todos los archivos pasan los 15 MB que admite un correo"},
                            status_code=400)
    # Nombres únicos dentro de la respuesta: la marca [imagen: nombre] tiene que apuntar a una sola.
    usados = {a["nombre"].lower() for a in existentes}
    base, punto, extension = nombre.rpartition(".")
    base = base if punto else nombre
    n = 2
    while nombre.lower() in usados:
        nombre = f"{base} ({n}){punto}{extension}"
        n += 1
    mime = _EXT_IMAGEN.get(ext) if tipo == "imagen" else (archivo.content_type or "application/octet-stream")
    url_base = agente_correo.url_plataforma() or str(request.base_url)
    vista = agente_db.guardar_archivo(correo_id, tipo, nombre, mime, datos, url_base, _usuario(request))
    return {"ok": True, "archivo": vista, "marca": f"[imagen: {nombre}]" if tipo == "imagen" else ""}


@app.post("/inbox/{correo_id}/archivos/{archivo_id}/borrar")
async def inbox_archivo_borrar(request: Request, correo_id: str, archivo_id: str):
    return {"ok": agente_db.borrar_archivo(correo_id, archivo_id)}


@app.get("/inbox/{correo_id}/archivos/{archivo_id}")
def inbox_archivo_ver(request: Request, correo_id: str, archivo_id: str):
    """El equipo revisa lo que cargó (con sesión)."""
    for a in agente_db.archivos_de(correo_id, con_datos=True):
        if a["id"] == archivo_id:
            from urllib.parse import quote
            return Response(a["datos"], media_type=a["mime"],
                            headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(a['nombre'])}"})
    raise HTTPException(404)


@app.get("/correo-img/{nombre}")
def correo_imagen_publica(nombre: str):
    """Imágenes insertadas en respuestas enviadas: las ve quien recibe el correo, sin sesión.
    Brevo no admite imágenes incrustadas, así que el correo las carga desde aquí."""
    doc = agente_db.imagen_publica(nombre.rsplit(".", 1)[0])
    if not doc:
        raise HTTPException(404)
    return Response(doc["datos"], media_type=doc.get("mime") or "image/png",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.post("/inbox/{correo_id}/faq")
async def inbox_guardar_faq(request: Request, correo_id: str, pregunta: str = Form(""), respuesta: str = Form("")):
    if not pregunta.strip() or not respuesta.strip():
        return _volver(request, correo_id, error="La pregunta y la respuesta son obligatorias")
    pdb.save_faq(pregunta.strip(), respuesta.strip(), "Correos")
    agente_db.actualizar(correo_id, {"faq_creada": True}, accion="guardado como FAQ", usuario=_usuario(request))
    return _volver(request, correo_id, ok="Guardado en FAQs: el agente lo usará en las próximas respuestas")


@app.get("/inbox/{correo_id}/adjunto/{n}")
async def inbox_adjunto(correo_id: str, n: int):
    from fastapi.responses import Response
    from urllib.parse import quote
    doc = agente_db.get_correo(correo_id)
    if not doc or not doc.get("gm_msgid"):
        raise HTTPException(404)

    def _leer():
        import email as _email
        raw = agente_correo._gmail(agente_correo.cuenta_de(doc)).original(doc["gm_msgid"])
        if not raw:
            return None
        partes = [p for p in _email.message_from_bytes(raw).walk() if not p.is_multipart()]
        from gmail.client import parsear
        adjuntos = parsear(raw)["adjuntos"]
        if not (0 <= n < len(adjuntos)):
            return None
        adjunto = adjuntos[n]
        if adjunto.get("datos") is None:
            # Archivo grande o de otro tipo: se extrae completo de la parte con el mismo nombre.
            for p in partes:
                datos = p.get_payload(decode=True) or b""
                if len(datos) == adjunto["tamano"]:
                    adjunto["datos"] = datos
                    break
        return adjunto

    adjunto = await _en_hilo(_leer)
    if not adjunto or adjunto.get("datos") is None:
        raise HTTPException(404, "El adjunto ya no está disponible en Gmail")
    seguro = adjunto["tipo"] in ("application/pdf", "image/jpeg", "image/png", "image/gif", "image/webp")
    return Response(adjunto["datos"], media_type=adjunto["tipo"] if seguro else "application/octet-stream", headers={
        "Content-Disposition": f"{'inline' if seguro else 'attachment'}; filename*=UTF-8''{quote(adjunto['nombre'])}",
        "X-Content-Type-Options": "nosniff",
    })


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request):
    import hmac
    recibido = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not agente_correo.TELEGRAM_BOT_TOKEN or not hmac.compare_digest(recibido, agente_correo.secreto_webhook()):
        raise HTTPException(403)
    update = await request.json()
    # Telegram reintenta si no recibe 200 enseguida: se responde y se procesa en otro hilo.
    asyncio.get_running_loop().run_in_executor(None, agente_correo.procesar_update_telegram, update)
    return {"ok": True}


# ── Público (Prospectos) ───────────────────────────────────────────────────────

@app.get("/publico", response_class=HTMLResponse)
def publico_list(
    request: Request,
    search:   str = "", estado: str = "", ciudad: str = "",
    titulo:   str = "", empresa: str = "", fuente: str = "",
    tags: List[str] = Query(default=[]), es_socio: str = "",
    zoom_evento_id: List[str] = Query(default=[]),
    zoom_asistio: str = "", page: int = 1,
    interes: str = "", asistencias_min: str = "", actividad: str = "",
    nuevos_evento: str = "",
):
    nuevos_evento = nuevos_evento if _oid_valido(nuevos_evento) else ""
    docs, total = pdb.get_prospectos(search=search, estado=estado, ciudad=ciudad,
                                     titulo=titulo, empresa=empresa, fuente=fuente,
                                     tags=tags, es_socio=es_socio,
                                     zoom_evento_ids=zoom_evento_id,
                                     zoom_asistio=zoom_asistio, page=page,
                                     interes=interes, asistencias_min=_safe_int(asistencias_min, 0),
                                     actividad=actividad, nuevos_evento=nuevos_evento)
    for d in docs:  # interés comercial y asistencias, calculados de sus eventos
        d["interes"] = pdb.interes_prospecto(d)
    stats             = pdb.get_publico_stats()
    titulos_members   = set(pdb.get_member_titulos())
    titulos_publico   = set(pdb.get_publico_titulos())
    titulos           = sorted(titulos_members | titulos_publico)
    zoom_eventos_disp = pdb.get_zoom_eventos_disponibles()
    all_tags          = pdb.get_all_tags()
    return templates.TemplateResponse(request, "publico.html", _ctx(request,
        prospectos=docs, total=total, page=page,
        stats_publico=stats,
        titulos=titulos,
        zoom_eventos_disp=zoom_eventos_disp,
        all_tags=all_tags,
        search=search, estado=estado, ciudad=ciudad,
        titulo=titulo, empresa=empresa, fuente=fuente,
        tags=tags, es_socio=es_socio,
        zoom_evento_ids=zoom_evento_id, zoom_asistio=zoom_asistio,
        interes=interes, asistencias_min=asistencias_min, actividad=actividad,
        nuevos_evento=nuevos_evento,
        nuevos_evento_titulo=(pdb.eventos_col.find_one({"_id": _oid(nuevos_evento)}, {"titulo": 1}) or {}).get("titulo", "")
        if nuevos_evento else "",
    ))


# Columnas de la plantilla de Público: (campo, encabezado, ancho, explicación).
# El importador también acepta los encabezados del Exportar y sinónimos comunes (_alias_columna).
_COLUMNAS_PUBLICO = [
    ("nombre",         "Nombre",               18, "Nombres de la persona."),
    ("apellido",       "Apellido",             20, "Apellidos."),
    ("email",          "Email *",              30, "Obligatorio. Identifica a la persona: si ya está en Público, se completa su ficha."),
    ("celular",        "Celular",              15, "Con o sin código de país."),
    ("titulo",         "Título",               18, "Profesión. Elige de la lista o escribe otra."),
    ("empresa",        "Empresa",              26, "Centro de trabajo."),
    ("ciudad",         "Ciudad",               14, "Ciudad o región."),
    ("estado",         "Estado",               13, "nuevo, interesado, postulante o inactivo. Vacío = nuevo."),
    ("notas",          "Notas",                32, "Comentarios internos."),
    ("fuente_detalle", "Detalle de la fuente", 24, "De dónde viene la lista (p. ej. el nombre de la feria o del evento)."),
    ("tags",           "Etiquetas",            22, "Separadas por coma."),
]
_ALIAS_COLUMNA_PUBLICO = {
    "nombre": "nombre", "nombres": "nombre",
    "apellido": "apellido", "apellidos": "apellido",
    "email": "email", "e_mail": "email", "correo": "email", "correo_electronico": "email", "mail": "email",
    "celular": "celular", "telefono": "celular", "movil": "celular", "whatsapp": "celular",
    "titulo": "titulo", "profesion": "titulo",
    "empresa": "empresa", "centro_de_trabajo": "empresa", "centro_trabajo": "empresa", "institucion": "empresa",
    "ciudad": "ciudad", "ubicacion": "ciudad", "region": "ciudad",
    "estado": "estado",
    "notas": "notas", "nota": "notas", "comentarios": "notas",
    "fuente_detalle": "fuente_detalle", "detalle_de_la_fuente": "fuente_detalle",
    "detalle_fuente": "fuente_detalle", "origen": "fuente_detalle",
    "tags": "tags", "etiquetas": "tags",
}


def _alias_columna(encabezado) -> str:
    """«Título *» → titulo; «Correo electrónico» → email. Vacío si la columna no se importa."""
    import unicodedata
    t = unicodedata.normalize("NFKD", str(encabezado or "")).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\(.*?\)|\*", "", t).strip()
    t = re.sub(r"[^a-z0-9]+", "_", t).strip("_")
    return _ALIAS_COLUMNA_PUBLICO.get(t, "")


def _celda_texto(v) -> str:
    """Valor de una celda como texto: 999000001.0 → «999000001», fechas en ISO."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if hasattr(v, "isoformat"):
        return v.isoformat()[:10]
    return str(v).strip()


def _encabezado_excel(ws, headers: list, anchos: list | None = None) -> None:
    hfill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    hfont = Font(color="FFFFFF", bold=True)
    for ci, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=ci, value=h)
        cell.fill = hfill
        cell.font = hfont
        cell.alignment = Alignment(horizontal="center")
        ws.column_dimensions[openpyxl.utils.get_column_letter(ci)].width = (anchos[ci - 1] if anchos else 20)
    ws.freeze_panes = "A2"


@app.get("/publico/template-excel")
def publico_template_excel():
    from openpyxl.worksheet.datavalidation import DataValidation
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Público"
    _encabezado_excel(ws, [c[1] for c in _COLUMNAS_PUBLICO], [c[2] for c in _COLUMNAS_PUBLICO])
    filas = 1000
    letra = {c[0]: openpyxl.utils.get_column_letter(i) for i, c in enumerate(_COLUMNAS_PUBLICO, 1)}
    # Celular como texto: Excel no se come los ceros ni el «+51».
    ws.column_dimensions[letra["celular"]].number_format = "@"

    # Listas desplegables con los valores de la base (R10): estados y títulos en uso.
    listas = wb.create_sheet("Listas")
    estados = [k for k in catalogos.ESTADOS_PUBLICO if k != "convertido"]
    titulos = sorted(set(pdb.get_member_titulos()) | set(pdb.get_publico_titulos()))
    listas["A1"], listas["B1"] = "Estado", "Título"
    for i, v in enumerate(estados, 2):
        listas[f"A{i}"] = v
    for i, v in enumerate(titulos, 2):
        listas[f"B{i}"] = v
    listas.sheet_state = "hidden"
    dv_estado = DataValidation(type="list", formula1=f"=Listas!$A$2:$A${len(estados) + 1}", allow_blank=True,
                               showErrorMessage=True, errorTitle="Estado",
                               error="Usa un estado de la lista o deja la celda vacía.")
    dv_estado.add(f"{letra['estado']}2:{letra['estado']}{filas + 1}")
    ws.add_data_validation(dv_estado)
    if titulos:
        # Sugerencia, no obligación: se puede escribir un título que aún no esté en la lista.
        dv_titulo = DataValidation(type="list", formula1=f"=Listas!$B$2:$B${len(titulos) + 1}",
                                   allow_blank=True, showErrorMessage=False)
        dv_titulo.add(f"{letra['titulo']}2:{letra['titulo']}{filas + 1}")
        ws.add_data_validation(dv_titulo)

    ins = wb.create_sheet("Instrucciones")
    _encabezado_excel(ins, ["Columna", "Qué poner"], [24, 90])
    for _, h, _, ayuda in _COLUMNAS_PUBLICO:
        ins.append([h, ayuda])
    ins.append([])
    for linea in (
        "Llena una fila por persona en la hoja «Público», a partir de la fila 2. No cambies los encabezados.",
        "Solo el email es obligatorio. Las filas sin email o con un email no válido se informan y no se cargan.",
        "Si el email ya está en Público, solo se completan los datos que su ficha tiene vacíos y se suman las etiquetas: no se borra ni se pisa nada.",
        "Si el email es de un socio (cualquiera de sus correos), queda marcado como socio y unido a su ficha, igual que los asistentes de Zoom. Al terminar se muestra qué socios eran. Para ver solo a los no socios, usa el filtro «Solo prospectos».",
        "También puedes importar un archivo descargado con «Exportar»: las columnas que no están aquí se ignoran.",
        "Máximo 5000 filas por archivo.",
    ):
        ins.append(["", linea])
    for row in ins.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=plantilla_publico.xlsx"},
    )


@app.get("/publico/export")
def publico_export(
    request: Request,
    search:   str = "", estado: str = "", ciudad: str = "",
    titulo:   str = "", empresa: str = "", fuente: str = "",
    tags: List[str] = Query(default=[]), es_socio: str = "",
    zoom_evento_id: List[str] = Query(default=[]),
    zoom_asistio: str = "",
):
    docs = pdb.get_prospectos_all(
        search=search, estado=estado, ciudad=ciudad,
        titulo=titulo, empresa=empresa, fuente=fuente,
        tags=tags, es_socio=es_socio,
        zoom_evento_ids=zoom_evento_id,
        zoom_asistio=zoom_asistio,
    )
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Público"
    # Mismas columnas que la plantilla (se puede volver a importar) + datos solo de lectura al final.
    headers = [c[1].rstrip(" *") for c in _COLUMNAS_PUBLICO] + ["Fuente", "Es socio", "Eventos Zoom"]
    _encabezado_excel(ws, headers, [c[2] for c in _COLUMNAS_PUBLICO] + [12, 10, 40])
    fuentes = catalogos.FUENTES_PUBLICO
    for d in docs:
        zoom_str = "; ".join(
            ze.get("evento_titulo") or ze.get("evento_id") or ""
            for ze in (d.get("zoom_eventos") or [])
        )
        fila = [", ".join(d.get("tags") or []) if campo == "tags" else (d.get(campo) or "")
                for campo, *_ in _COLUMNAS_PUBLICO]
        ws.append(fila + [fuentes.get(d.get("fuente") or "", d.get("fuente") or ""),
                          "Sí" if d.get("es_socio") else "No", zoom_str])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    from datetime import date as _date
    fname = f"publico_{_date.today().isoformat()}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@app.post("/publico/importar")
async def publico_importar(request: Request, archivo: UploadFile = File(...)):
    filename = (archivo.filename or "").lower()
    if not filename.endswith(".xlsx"):
        return RedirectResponse("/publico?error=tipo_invalido", status_code=303)
    _MAX_UPLOAD = 5 * 1024 * 1024  # 5 MB
    contents = await archivo.read(_MAX_UPLOAD + 1)
    if len(contents) > _MAX_UPLOAD:
        return RedirectResponse("/publico?error=archivo_grande", status_code=303)
    try:
        wb = openpyxl.load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
    except Exception:
        return RedirectResponse("/publico?error=archivo_invalido", status_code=303)
    # La hoja con datos: «Público» si existe (plantilla), si no la primera.
    ws = wb["Público"] if "Público" in wb.sheetnames else wb.worksheets[0]
    rows_iter = ws.iter_rows(values_only=True)
    # Encabezados: la primera de las 10 primeras filas que tenga una columna de email.
    campos, n_fila = None, 0
    for row in rows_iter:
        n_fila += 1
        cand = [_alias_columna(h) for h in (row or ())]
        if "email" in cand:
            campos = cand
            break
        if n_fila >= 10:
            break
    if campos is None:
        return RedirectResponse("/publico?error=sin_columna_email", status_code=303)
    rows = []
    for row in rows_iter:
        n_fila += 1
        if not row or not any(_celda_texto(v) for v in row):
            continue
        if len(rows) >= 5000:
            return RedirectResponse("/publico?error=demasiadas_filas", status_code=303)
        d = {"_fila": n_fila}
        for i, v in enumerate(row):
            if i < len(campos) and campos[i] and not d.get(campos[i]):
                d[campos[i]] = _celda_texto(v)
        rows.append(d)
    wb.close()
    if not rows:
        return RedirectResponse("/publico?error=archivo_vacio", status_code=303)
    result = pdb.import_prospectos_bulk(rows)
    detalle = "; ".join(f"fila {f}: {m}" for f, m in result["detalle_errores"][:8])
    if len(result["detalle_errores"]) > 8:
        detalle += f"; y {len(result['detalle_errores']) - 8} más"
    socios = result["socios"]
    socios_txt = ", ".join(mid for _, mid in socios[:10]) + (f" y {len(socios) - 10} más" if len(socios) > 10 else "")
    return RedirectResponse("/publico?" + urlencode({
        "ok": "importado", "insertados": result["insertados"], "actualizados": result["actualizados"],
        "sin_cambios": result["sin_cambios"], "errores": result["errores"], "detalle": detalle,
        "socios": len(socios), "socios_detalle": socios_txt,
    }), status_code=303)


@app.post("/publico/nuevo")
async def publico_nuevo(
    request:         Request,
    nombre:          str = Form(...),
    apellido:        str = Form(""),
    email:           str = Form(...),
    celular:         str = Form(""),
    titulo:          str = Form(""),
    empresa:         str = Form(""),
    ciudad:          str = Form(""),
    notas:           str = Form(""),
    fuente:          str = Form("manual"),
    fuente_detalle:  str = Form(""),
    tags:            str = Form(""),
):
    tags_list = [t.strip() for t in tags.split(",") if t.strip()]
    try:
        pid = pdb.create_prospecto(
            nombre=nombre, apellido=apellido, email=email.lower().strip(),
            celular=celular, titulo=titulo, empresa=empresa,
            ciudad=ciudad, notas=notas, fuente=fuente,
            fuente_detalle=fuente_detalle, tags=tags_list,
        )
    except Exception:
        return RedirectResponse("/publico?error=duplicado", status_code=303)
    socio = pdb.socios_por_email([email]).get(email.lower().strip())
    if socio:  # queda marcado como socio, igual que lo que llega de Zoom
        pdb.update_prospecto(pid, {"es_socio": True, "member_id": socio})
        return RedirectResponse(f"/publico/{pid}?" + urlencode(
            {"ok": f"Guardado. Ese email es del socio {socio}: quedó marcado como socio."}), status_code=303)
    return RedirectResponse(f"/publico/{pid}?ok=creado", status_code=303)


@app.get("/publico/{prospecto_id}", response_class=HTMLResponse)
def publico_detalle(request: Request, prospecto_id: str):
    p = pdb.get_prospecto(prospecto_id)
    if not p:
        return RedirectResponse("/publico", status_code=303)
    titulos  = pdb.get_member_titulos()
    all_tags = pdb.get_all_tags()
    postulaciones = [_cl for _cl in pdb._clean(list(pdb.postulantes_col.find(
        {"prospecto_id": prospecto_id}, {"etapa": 1, "created_at": 1, "tipo_socio": 1, "motivo_cierre": 1}
    ).sort("created_at", -1)))]
    return templates.TemplateResponse(request, "publico_detalle.html", _ctx(request,
        prospecto=p, titulos=titulos, all_tags=all_tags, postulaciones=postulaciones,
        etapas_postulante=catalogos.ETAPAS_POSTULANTE,
        abiertas_postulante=catalogos.ETAPAS_POSTULANTE_ABIERTAS,
        correos_recibidos=agente_db.correos_de_remitente([p.get("email", ""), *(p.get("emails_alternos") or [])]),
        categorias_correo=catalogos.CATEGORIAS_CORREO, estados_correo=catalogos.ESTADOS_CORREO,
    ))


@app.post("/publico/{prospecto_id}/tags/add")
async def publico_tag_add(request: Request, prospecto_id: str):
    data = await request.json()
    tag  = (data.get("tag") or "").strip()
    if tag:
        pdb.publico_col.update_one(
            {"_id": ObjectId(prospecto_id)},
            {"$addToSet": {"tags": tag}},
        )
    return {"ok": True}


@app.post("/publico/{prospecto_id}/tags/remove")
async def publico_tag_remove(request: Request, prospecto_id: str):
    data = await request.json()
    tag  = (data.get("tag") or "").strip()
    if tag:
        pdb.publico_col.update_one(
            {"_id": ObjectId(prospecto_id)},
            {"$pull": {"tags": tag}},
        )
    return {"ok": True}


@app.get("/api/publico/tags")
def api_publico_tags():
    return pdb.get_all_tags()


@app.post("/publico/{prospecto_id}/update")
async def publico_update(
    request:        Request,
    prospecto_id:   str,
    nombre:         str = Form(...),
    apellido:       str = Form(""),
    email:          str = Form(...),
    celular:        str = Form(""),
    dni:            str = Form(""),
    titulo:         str = Form(""),
    empresa:        str = Form(""),
    ciudad:         str = Form(""),
    notas:          str = Form(""),
    fuente:         str = Form(""),
    fuente_detalle: str = Form(""),
):
    # Tags gestionados via /tags/add y /tags/remove — no se tocan desde este form
    try:
        pdb.update_prospecto(prospecto_id, {
            "nombre": nombre, "apellido": apellido, "email": email.lower().strip(),
            "celular": celular, "dni": dni, "titulo": titulo.strip(), "empresa": empresa,
            "ciudad": ciudad, "notas": notas, "fuente": fuente,
            "fuente_detalle": fuente_detalle,
        })
    except ValueError as e:
        return RedirectResponse(f"/publico/{prospecto_id}?error={_quote(str(e))}", status_code=303)
    return RedirectResponse(f"/publico/{prospecto_id}?ok=actualizado", status_code=303)


@app.post("/publico/{prospecto_id}/estado")
async def publico_estado(request: Request, prospecto_id: str, estado: str = Form(...)):
    if estado not in catalogos.ESTADOS_PUBLICO or estado == "convertido":
        return RedirectResponse(f"/publico/{prospecto_id}?error=" + _quote("Estado no válido"), status_code=303)
    if estado == "postulante":
        # «Postulante» en Público es tener una postulación abierta: se abre aquí.
        try:
            pid, _ = pdb.crear_postulacion(prospecto_id, origen="publico", usuario=_usuario(request))
        except ValueError as e:
            return RedirectResponse(f"/publico/{prospecto_id}?error=" + _quote(str(e)), status_code=303)
        return RedirectResponse(f"/postulantes/{pid}?ok=" + _quote("Postulación abierta"), status_code=303)
    pdb.update_prospecto(prospecto_id, {"estado": estado})
    return RedirectResponse(f"/publico/{prospecto_id}?ok=estado", status_code=303)


@app.post("/publico/{prospecto_id}/postular")
async def publico_postular(request: Request, prospecto_id: str,
                           tipo_socio: str = Form(""), nota: str = Form("")):
    """Abre la postulación de esta persona (o lleva a la que ya tiene abierta)."""
    try:
        pid, creada = pdb.crear_postulacion(prospecto_id, origen="publico", usuario=_usuario(request),
                                            tipo_socio=tipo_socio, nota=nota)
    except ValueError as e:
        return RedirectResponse(f"/publico/{prospecto_id}?error=" + _quote(str(e)), status_code=303)
    msg = "Postulación abierta" if creada else "Ya tenía una postulación abierta"
    return RedirectResponse(f"/postulantes/{pid}?ok=" + _quote(msg), status_code=303)


@app.post("/publico/{prospecto_id}/convertir")
async def publico_convertir(
    request:       Request,
    prospecto_id:  str,
    periodo_actual: str = Form(""),
    dni:           str = Form(""),
):
    try:
        pub = pdb.publico_col.find_one({"_id": ObjectId(prospecto_id)}, {"nombre": 1, "apellido": 1, "dni": 1}) or {}
        if pub:
            await _en_hilo(_prospecto_con_su_dni, pub, pdb.documento_de_socio(dni or pub.get("dni")), True)
        member_id = pdb.convert_prospecto_to_member(prospecto_id, periodo_actual=periodo_actual or None)
    except Exception as exc:
        return RedirectResponse(f"/publico/{prospecto_id}?error=" + _quote(str(exc)), status_code=303)
    return RedirectResponse(f"/members/{member_id}?ok=convertido", status_code=303)


@app.post("/publico/{prospecto_id}/delete")
async def publico_delete(request: Request, prospecto_id: str):
    pdb.delete_prospecto(prospecto_id)
    return RedirectResponse("/publico?ok=eliminado", status_code=303)


# ── Postulantes (proceso de admisión) ─────────────────────────────────────────
# Personas de Público que quieren asociarse. No son socios: el padrón solo cambia con «Dar de alta».

def _usuarios_equipo() -> list[str]:
    emails = {u.get("email") for u in auth.users_col.find({"active": {"$ne": False}}, {"email": 1}) if u.get("email")}
    return sorted(emails | set(pdb.get_responsables_postulantes()))


# Pestañas de la lista: una por paso del proceso, en su orden. Cada una muestra solo lo que sirve en ese paso.
_PESTANAS_POSTULANTES = ("consulta", "documentos", "evaluacion", "aprobado", "socio", "cerradas")
_TOPE_LISTA_POSTULANTES = 1000


def _ordenar_postulantes(filas: list) -> list:
    """Primero a quien hay que responder, luego a quien le falta menos, luego el contacto más reciente."""
    filas = sorted(filas, key=lambda d: (d.get("ultima_comunicacion") or {}).get("fecha") or "", reverse=True)
    return sorted(filas, key=lambda d: ("responder" not in d["acciones"], -d["req_hechos"]))


def _con_pago(d: dict) -> bool:
    ing = d.get("ingreso") or {}
    return bool(ing.get("ingreso") or ing.get("anual") or ing.get("web_por_verificar"))


def _grupos_postulantes(docs: list) -> list[dict]:
    """[{etapa, titulo, filas}] en el orden del proceso, con lo más avanzado primero. Los aprobados se parten en
    tres: con sus dos pagos completos (dar de alta), con algo ya pagado o en borrador, y sin ningún pago."""
    grupos = []
    for et in ("aprobado", "evaluacion", "documentos", "consulta", "socio", *catalogos.ETAPAS_POSTULANTE_CIERRE):
        filas = _ordenar_postulantes([d for d in docs if d.get("etapa") == et])
        if et == "consulta":
            grupos += [{"etapa": et, "titulo": "Consultas por responder", "filas": [d for d in filas if "responder" in d["acciones"]]},
                       {"etapa": et, "titulo": "Consultas ya atendidas", "filas": [d for d in filas if "responder" not in d["acciones"]]}]
        elif et == "aprobado":
            listos = [d for d in filas if "alta" in d["acciones"]]
            grupos += [{"etapa": et, "titulo": "Listos para dar de alta", "filas": listos},
                       {"etapa": et, "titulo": "Pago en curso: les falta una parte",
                        "filas": [d for d in filas if d not in listos and _con_pago(d)]},
                       {"etapa": et, "titulo": "Aún no pagan", "filas": [d for d in filas if not _con_pago(d)]}]
        else:
            grupos.append({"etapa": et, "titulo": catalogos.ETAPAS_POSTULANTE[et][0], "filas": filas})
    return [g for g in grupos if g["filas"]]


def _resumen_admision(conv: dict, docs: list) -> dict:
    """Cómo va esa convocatoria, para la dirección: sus admitidos (aprobados y ya socios), cuánto de su ingreso se cobró
    y cuántas personas interesadas aún no se presentan. Lo pagado sale de Comprobantes; lo que falta, de Productos."""
    from webapp.sitio import ordenes as _ord
    suyos = [d for d in docs if d.get("convocatoria_id") == conv["_id"] and d.get("etapa") in ("aprobado", "socio")]
    precios: dict = {}
    cobrado = esperado = 0.0
    for d in suyos:
        sede = "provincia" if d.get("sede") == "provincia" else "lima"
        if sede not in precios:
            precios[sede] = {i["concepto"]: i["monto"] for i in
                             _ord.detalle_ingreso({"sede": sede, "convocatoria_id": conv["_id"]})["items"]}
        for k in ("ingreso", "anual"):
            x = (d.get("ingreso") or {}).get(k)
            esperado += x["monto"] if x else precios[sede].get(k, 0)
            if x and (x["estado"] in ("emitido", "sin_comprobante") or x.get("web")):
                cobrado += x["monto"]
    socios = sum(d["etapa"] == "socio" for d in suyos)
    parte = sum(d["etapa"] == "aprobado" and _con_pago(d) for d in suyos)
    interesados = [d for d in docs if d.get("etapa") in ("consulta", "documentos")]
    return {"admitidos": len(suyos), "socios": socios, "parte": parte, "sin_pago": len(suyos) - socios - parte,
            "cobrado": round(cobrado, 2), "esperado": round(esperado, 2),
            "avance": int(100 * cobrado / esperado) if esperado else 0,
            "consultas": sum(d["etapa"] == "consulta" for d in interesados),
            "reuniendo": sum(d["etapa"] == "documentos" for d in interesados),
            "evaluacion": sum(d.get("etapa") == "evaluacion" for d in docs)}


@app.get("/postulantes", response_class=HTMLResponse)
def postulantes_list(request: Request, search: str = "", etapa: str = "", tipo_socio: str = "",
                           responsable: str = "", seguimiento: str = "", origen: str = "",
                           convocatoria: str = "", entrevista: str = "", falta: str = "", accion: str = ""):
    accion = accion if accion in pdb.ACCIONES_POSTULANTE else ""
    # Una sola lectura para toda la pantalla: resumen, «Qué toca hoy», pasos y la lista sin filtros
    todas, _, conteo = pdb.get_postulantes(etapa="todas", per_page=_TOPE_LISTA_POSTULANTES)
    tablero = pdb.tablero_postulantes(todas)
    lista_conv = _convocatorias.listar()
    cronograma = _convocatorias.resumen(lista=lista_conv)
    if search:
        etapa = "todas"            # buscar a una persona no depende de la pestaña en la que esté
    elif accion:
        etapa = "abiertas"         # «Qué toca hoy» junta a todos los que están en proceso
    elif not etapa:                # al entrar: el paso más avanzado que tenga a alguien
        etapa = next((e for e in ("aprobado", "evaluacion", "documentos", "consulta") if conteo.get(e)), "consulta")
    filtros = {"search": search, "tipo_socio": tipo_socio, "responsable": responsable, "seguimiento": seguimiento,
               "origen": origen, "convocatoria": convocatoria, "entrevista": entrevista, "falta": falta}
    en_vista = {"abiertas": catalogos.ETAPAS_POSTULANTE_ABIERTAS, "cerradas": catalogos.ETAPAS_POSTULANTE_CIERRE,
                "reuniendo": ("consulta", "documentos"), "todas": tuple(catalogos.ETAPAS_POSTULANTE)}.get(etapa, (etapa,))
    if not any(filtros.values()):
        docs = [d for d in todas if d.get("etapa") in en_vista]   # ya leídas
        total = len(docs)
    else:
        docs, total, conteo = pdb.get_postulantes(etapa=etapa, per_page=_TOPE_LISTA_POSTULANTES, **filtros)
    if accion:
        docs = [d for d in docs if accion in d["acciones"]]
    requisitos = catalogos.get_catalogo("requisitos_admision")
    return templates.TemplateResponse(request, "postulantes.html", _ctx(request,
        grupos=_grupos_postulantes(docs), mostrados=len(docs), total=total, conteo=conteo, tope=_TOPE_LISTA_POSTULANTES,
        tablero=tablero, acciones_def=pdb.ACCIONES_POSTULANTE, pestanas=_PESTANAS_POSTULANTES,
        etapas=catalogos.ETAPAS_POSTULANTE, cierre=catalogos.ETAPAS_POSTULANTE_CIERRE,
        abiertas=catalogos.ETAPAS_POSTULANTE_ABIERTAS, origenes=catalogos.ORIGENES_POSTULANTE,
        usuarios=_usuarios_equipo(), requisitos=requisitos,
        f={**filtros, "etapa": etapa, "accion": accion},
        cronograma=cronograma, convocatorias=lista_conv,
        resumen=_resumen_admision(cronograma["conv"], todas) if cronograma else None,
    ))


@app.post("/postulantes/etapa")
async def postulantes_etapa(request: Request):
    """Cambia de etapa a los elegidos en la lista (JSON {ids, etapa, motivo}) o los pasa a otra convocatoria
    ({ids, convocatoria_id}). Nunca da de alta («socio» no se elige)."""
    data = await request.json()
    ids = [str(x) for x in data.get("ids") or [] if ObjectId.is_valid(str(x))][:500]
    if not ids:
        return JSONResponse({"ok": False, "error": "Elige al menos a una persona."}, status_code=400)
    campos = ({"convocatoria_id": str(data["convocatoria_id"])} if data.get("convocatoria_id") else
              {"etapa": str(data.get("etapa") or ""), "motivo_cierre": str(data.get("motivo") or "")})
    hechos, errores = 0, []
    for pid in ids:
        try:
            pdb.actualizar_postulante(pid, campos, _usuario(request))
            hechos += 1
        except ValueError as e:
            errores.append(str(e))
    if not hechos:
        return JSONResponse({"ok": False, "error": errores[0]}, status_code=400)
    return {"ok": True, "hechos": hechos, "errores": errores[:3]}


@app.get("/postulantes/export")
def postulantes_export(search: str = "", etapa: str = "abiertas", tipo_socio: str = "",
                             responsable: str = "", seguimiento: str = "", origen: str = "",
                             convocatoria: str = "", entrevista: str = "", falta: str = "", accion: str = ""):
    """Excel con los mismos filtros de la lista: una columna por requisito (Sí / Falta) con su sustento."""
    docs, _, _ = pdb.get_postulantes(search=search, etapa=etapa, tipo_socio=tipo_socio, responsable=responsable,
                                     seguimiento=seguimiento, origen=origen, page=1, per_page=10000,
                                     convocatoria=convocatoria, entrevista=entrevista, falta=falta)
    if accion in pdb.ACCIONES_POSTULANTE:
        docs = [d for d in docs if accion in d["acciones"]]
    requisitos = catalogos.get_catalogo("requisitos_admision")
    nombre_conv = {c["_id"]: c["nombre"] for c in _convocatorias.listar()}
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Postulantes"
    cab = ["Apellido", "Nombre", "Email", "Celular", "Título", "Empresa", "Ciudad", "Convocatoria", "Etapa",
           "Días en la etapa", "Requisitos cumplidos"]
    anchos = [18, 16, 28, 14, 16, 22, 12, 18, 18, 10, 12]
    for r in requisitos:
        etiqueta = r.get("label") or r["id"]
        cab += [etiqueta, "Sustento: " + (r.get("corto") or (etiqueta if len(etiqueta) <= 30 else etiqueta[:29] + "…"))]
        anchos += [12, 34]
    cab += ["Le falta", "Última comunicación", "Quién escribió último", "Entrevista", "Categoría", "Responsable", "Próxima acción", "Seguimiento",
            "Última nota", "Carpeta de documentos", "Origen", "Desde", "Cuota de ingreso", "Primera cuota anual"]
    anchos += [40, 14, 16, 16, 14, 24, 30, 12, 50, 40, 16, 12, 24, 24]

    def _pago_txt(x):
        if not x:
            return ""
        estado = {"borrador": "borrador por emitir", "credito": "al crédito, por cobrar", "sin_comprobante": "pagado, sin comprobante"}
        return f"{x['monto']:.2f} · {estado.get(x['estado']) or x['numero']}"
    _encabezado_excel(ws, cab, anchos)
    verde = PatternFill("solid", fgColor="DCFCE7")
    ambar = PatternFill("solid", fgColor="FEF3C7")
    for d in docs:
        pe = d["persona"]
        fila = [pe["apellido"], pe["nombre"], "; ".join([pe["email"], *pe["emails_alternos"]]), pe["celular"], pe["titulo"], pe["empresa"], pe["ciudad"],
                nombre_conv.get(d.get("convocatoria_id") or "", ""),
                catalogos.ETAPAS_POSTULANTE.get(d.get("etapa"), (d.get("etapa"),))[0], d.get("dias_en_etapa"),
                f"{d['req_hechos']}/{d['req_total']}" if d["req_total"] else ""]
        for r in d["req_detalle"]:
            fila += ["Sí" if r["hecho"] else "Falta", r["nota"]]
        nota = d.get("ultima_nota") or {}
        entrevista_txt = " ".join(x for x in ((d.get("entrevista_fecha") or ""), (d.get("entrevista_hora") or "")) if x)
        uc = d.get("ultima_comunicacion") or {}
        fila += ["; ".join(r["label"] for r in d["req_detalle"] if not r["hecho"]), uc.get("fecha") or "",
                 {"postulante": "La persona", "ipidet": "IPIDET"}.get(uc.get("de"), ""), entrevista_txt,
                 "Filial" if d.get("sede") == "provincia" else "Ordinario", d.get("responsable") or "",
                 d.get("proxima_accion") or "", d.get("fecha_seguimiento") or "", nota.get("texto") or "",
                 d.get("documentos_url") or "", catalogos.ORIGENES_POSTULANTE.get(d.get("origen"), d.get("origen") or ""),
                 _celda_texto(d.get("created_at")), _pago_txt((d.get("ingreso") or {}).get("ingreso")),
                 _pago_txt((d.get("ingreso") or {}).get("anual"))]
        ws.append(fila)
        for i, r in enumerate(d["req_detalle"]):
            ws.cell(row=ws.max_row, column=12 + 2 * i).fill = verde if r["hecho"] else ambar
    ws.freeze_panes = "C2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f"attachment; filename=postulantes_{_date_cls.today().isoformat()}.xlsx"})


@app.post("/postulantes/nuevo")
async def postulantes_nuevo(request: Request, email: str = Form(...), nombre: str = Form(""),
                            apellido: str = Form(""), celular: str = Form(""), tipo_socio: str = Form(""),
                            nota: str = Form(""), otros_correos: list[str] = Form([])):
    """Registra a alguien que quiere asociarse: lo crea en Público si no está y abre su postulación."""
    email = (email or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return RedirectResponse("/postulantes?error=" + _quote("Email no válido"), status_code=303)
    if pdb._socio_con_email(email):
        return RedirectResponse("/postulantes?error=" + _quote("Ese correo ya es de un socio: no se registra como postulante"),
                                status_code=303)
    try:
        prospecto_id = pdb.create_prospecto(nombre=nombre.strip() or email.split("@")[0], apellido=apellido,
                                            email=email, celular=celular, fuente="manual")
        pid, creada = pdb.crear_postulacion(prospecto_id, origen="manual", usuario=_usuario(request),
                                            tipo_socio=tipo_socio, nota=nota)
    except ValueError as e:
        return RedirectResponse("/postulantes?error=" + _quote(str(e)), status_code=303)
    msg = "Postulante registrado" if creada else "Ya tenía una postulación abierta"
    problemas = []
    for otro in (e.strip() for e in otros_correos if e.strip()):
        try:
            pdb.agregar_correo_alterno(pid, otro, _usuario(request))
        except ValueError as e:
            problemas.append(f"{otro}: {e}")
    if problemas:
        return RedirectResponse(f"/postulantes/{pid}?error=" + _quote(f"{msg}, pero no se agregó " + "; ".join(problemas)),
                                status_code=303)
    return RedirectResponse(f"/postulantes/{pid}?ok=" + _quote(msg), status_code=303)


def _linea_tiempo(d: dict) -> list[dict]:
    """Historial de la postulación + notas + correos que escribió, del más reciente al más antiguo."""
    def _fecha(v):
        if isinstance(v, datetime):
            return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
        try:
            return datetime.fromisoformat(str(v)).replace(tzinfo=timezone.utc) if v else None
        except ValueError:
            return None
    items = [{"fecha": _fecha(h.get("fecha")), "tipo": "historial", "titulo": h.get("accion", ""),
              "detalle": h.get("detalle", ""), "usuario": h.get("usuario", "")} for h in d.get("historial") or []]
    items += [{"fecha": _fecha(n.get("fecha")), "tipo": "nota", "titulo": "nota", "detalle": n.get("texto", ""),
               "usuario": n.get("usuario", "")} for n in d.get("notas") or []]
    for c in agente_db.correos_de_remitente([d["persona"]["email"], *d["persona"]["emails_alternos"]], limite=30):
        items.append({"fecha": _fecha(c.get("fecha")), "tipo": "correo", "titulo": c.get("asunto") or "(sin asunto)",
                      "detalle": c.get("resumen") or "", "de": c.get("de_email") or "", "estado": c.get("estado", ""), "categoria": c.get("categoria", ""),
                      "id": str(c["_id"])})
    minimo = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(items, key=lambda i: i["fecha"] or minimo, reverse=True)


@app.get("/postulantes/{postulante_id}", response_class=HTMLResponse)
def postulante_detalle(request: Request, postulante_id: str):
    d = pdb.get_postulante(postulante_id)
    if not d:
        return RedirectResponse("/postulantes?error=" + _quote("Postulación no encontrada"), status_code=303)
    return templates.TemplateResponse(request, "postulante_detalle.html", _ctx(request,
        pos=d, pe=d["persona"], linea=_linea_tiempo(d), etapas=catalogos.ETAPAS_POSTULANTE,
        abiertas=catalogos.ETAPAS_POSTULANTE_ABIERTAS, cierre=catalogos.ETAPAS_POSTULANTE_CIERRE,
        origenes=catalogos.ORIGENES_POSTULANTE, requisitos=catalogos.get_catalogo("requisitos_admision"),
        usuarios=_usuarios_equipo(), categorias_correo=catalogos.CATEGORIAS_CORREO,
        estados_correo=catalogos.ESTADOS_CORREO, hoy=_date_cls.today().isoformat(),
        convocatorias=_convocatorias.listar(),
        conv_estado=(lambda c: _convocatorias.estado(c) if c else None)(_convocatorias.por_id(d.get("convocatoria_id") or "")),
        web=_expediente_web(postulante_id),
        ingreso=_ingreso_de_postulante(d), falta_alta=pdb.falta_para_alta(d.get("ingreso")),
        fecha_ingreso=(_convocatorias.por_id(d.get("convocatoria_id") or "") or {}).get("fecha_ingreso") or "",
        socio_ingreso=(pdb.members_col.find_one({"member_id": d["member_id"]}, {"fecha_ingreso": 1}) or {}).get("fecha_ingreso")
                      if d.get("member_id") else None,
        repetidas=pdb.posibles_repetidas(d), titulos=pdb.get_member_titulos(),
        tiene_doc=bool(pdb._dni_de_postulante(d, d["persona"]) or pdb._otro_documento_de_postulante(d)),
    ))


def _ingreso_de_postulante(d: dict) -> dict:
    """Lo que paga al ingresar (cuota de ingreso + primera cuota anual de su categoría), lo ya registrado en
    Comprobantes o en la página web y, si algo falta, los comprobantes sin dueño que podrían ser el suyo."""
    from webapp.sitio import ordenes as _ord
    if d.get("etapa") not in ("evaluacion", "aprobado", "socio"):
        return {}
    det = _ord.detalle_ingreso({**d, "_id": ObjectId(d["_id"])})
    por_vincular = (pdb.comprobantes_por_vincular_ingreso(d, det["periodo"])
                    if d["etapa"] in ("aprobado", "socio") and det["por_pagar"] else [])
    return {**det, "por_vincular": por_vincular}


@app.post("/postulantes/{postulante_id}/vincular-comprobante")
def postulante_vincular_comprobante(request: Request, postulante_id: str, comprobante_id: str = Form("")):
    """El pago de ingreso ya estaba en Comprobantes sin decir de quién era: una persona lo elige aquí."""
    volver = f"/postulantes/{postulante_id}"
    if auth.nivel(request.session.get("user_email", ""), "billing") != "editar":
        return RedirectResponse(volver + "?error=" + _quote("Para vincular un comprobante necesitas permiso de edición en Cobranzas"),
                                status_code=303)
    if not (ObjectId.is_valid(postulante_id) and ObjectId.is_valid(comprobante_id)):
        return RedirectResponse(volver + "?error=" + _quote("Elige un comprobante"), status_code=303)
    try:
        n = pdb.vincular_ingreso(postulante_id, comprobante_id, _usuario(request))
    except ValueError as e:
        return RedirectResponse(volver + "?error=" + _quote(str(e)), status_code=303)
    from webapp.sitio import ordenes as _ord
    _ord.cerrar_ingreso_pagado([postulante_id], _usuario(request))
    return RedirectResponse(volver + "?ok=" + _quote("Comprobante vinculado: " + ("sus dos pagos" if n == 2 else "un pago")), status_code=303)


def _expediente_web(postulante_id: str) -> dict:
    from webapp.sitio import admision
    crudo = pdb.postulantes_col.find_one({"_id": ObjectId(postulante_id)}) if ObjectId.is_valid(postulante_id) else None
    return {**admision.resumen_panel(crudo), "bloques": admision.SOLICITUD, "cv_secciones": admision.CV_SECCIONES,
            "estados_firma": admision.ESTADOS_FIRMA} if crudo else {}


def _pos_crudo(postulante_id: str) -> dict:
    d = pdb.postulantes_col.find_one({"_id": ObjectId(postulante_id)}) if ObjectId.is_valid(postulante_id) else None
    if not d:
        raise HTTPException(404, "Postulación no encontrada")
    return d


@app.get("/postulantes/{postulante_id}/expediente", response_class=HTMLResponse)
def postulante_expediente(request: Request, postulante_id: str):
    """Solicitud, CV, documentos y firmas digitales en una hoja para imprimir o guardar en PDF (reemplaza el papel)."""
    from webapp.sitio import admision
    d = _pos_crudo(postulante_id)
    return templates.TemplateResponse(request, "postulante_expediente.html", _ctx(request,
        pos=pdb.get_postulante(postulante_id), web=_expediente_web(postulante_id),
        nombre=admision.nombre_postulante(d), reglas_texto=admision.texto_reglas()))


@app.get("/postulantes/{postulante_id}/avales")
def postulante_avales(postulante_id: str, q: str = ""):
    """Para invitar desde el panel: asociados que hoy pueden firmar."""
    from webapp.sitio import admision
    d = _pos_crudo(postulante_id)
    ya = {f["member_id"] for f in d.get("proponentes") or [] if f["estado"] in ("invitado", "firmado")}
    return {"ok": True, "resultados": admision.buscar_avales(q[:80], ya, limite=10)}


@app.post("/postulantes/{postulante_id}/proponentes")
async def postulante_invitar(request: Request, postulante_id: str, tareas: BackgroundTasks):
    from webapp.sitio import admision, avisos as avisos_web
    data = await request.json()
    d = _pos_crudo(postulante_id)
    try:
        inv = admision.invitar(d, str(data.get("member_id") or "")[:40], "equipo", _usuario(request))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    tareas.add_task(avisos_web.invitacion_firma, inv["member_id"], admision.nombre_postulante(d), inv["id"])
    return JSONResponse({"ok": True, "nombre": inv["nombre"]}, background=tareas)


@app.post("/postulantes/{postulante_id}/proponentes/{inv_id}/retirar")
def postulante_retirar(request: Request, postulante_id: str, inv_id: str):
    from webapp.sitio import admision
    try:
        admision.retirar(_pos_crudo(postulante_id), inv_id, _usuario(request))
    except ValueError as e:
        return RedirectResponse(f"/postulantes/{postulante_id}?error=" + _quote(str(e)), status_code=303)
    return RedirectResponse(f"/postulantes/{postulante_id}?ok=" + _quote("Invitación retirada") + "#expediente-web", status_code=303)


@app.post("/postulantes/{postulante_id}/solicitud/reabrir")
def postulante_reabrir(request: Request, postulante_id: str, tareas: BackgroundTasks, motivo: str = Form("")):
    from webapp.sitio import admision, avisos as avisos_web
    try:
        d = admision.reabrir_solicitud(postulante_id, motivo, _usuario(request))
    except ValueError as e:
        return RedirectResponse(f"/postulantes/{postulante_id}?error=" + _quote(str(e)), status_code=303)
    email = (pdb.publico_col.find_one({"_id": ObjectId(d["prospecto_id"])}, {"email": 1}) or {}).get("email")
    if email:
        tareas.add_task(avisos_web.correo, email, "Corrige tu solicitud de admisión a IPIDET", [
            "El equipo de IPIDET revisó tu solicitud y te pide corregir lo siguiente:", motivo.strip()[:500],
            "Entra a tu postulación, corrige y vuelve a enviarla. Si el contenido cambia, tus proponentes deberán firmar otra vez."],
            ("Ir a mi postulación", "/postulacion"))
    return RedirectResponse(f"/postulantes/{postulante_id}?ok=" + _quote("Solicitud devuelta para corregir"), status_code=303)


@app.post("/postulantes/{postulante_id}/actualizar")
async def postulante_actualizar(request: Request, postulante_id: str):
    form = await request.form()
    campos = {k: str(form.get(k)) for k in ("etapa", "motivo_cierre", "tipo_socio", "responsable",
                                            "proxima_accion", "fecha_seguimiento", "convocatoria_id",
                                            "entrevista_fecha", "entrevista_hora", "sede", "documentos_url") if k in form}
    try:
        pdb.actualizar_postulante(postulante_id, campos, _usuario(request))
    except ValueError as e:
        return RedirectResponse(f"/postulantes/{postulante_id}?error=" + _quote(str(e)), status_code=303)
    return RedirectResponse(f"/postulantes/{postulante_id}", status_code=303)


@app.post("/postulantes/{postulante_id}/correo")
def postulante_correo(request: Request, postulante_id: str, email: str = Form(""), accion: str = Form("agregar")):
    try:
        msg = (pdb.agregar_correo_alterno(postulante_id, email, _usuario(request)) if accion == "agregar"
               else pdb.cambiar_correo_alterno(postulante_id, email, accion, _usuario(request)))
    except ValueError as e:
        return RedirectResponse(f"/postulantes/{postulante_id}?error=" + _quote(str(e)), status_code=303)
    return RedirectResponse(f"/postulantes/{postulante_id}?ok=" + _quote(msg), status_code=303)


@app.post("/postulantes/consulta-dni")
def postulante_consulta_dni(request: Request, datos: dict = Body(...)):
    """Nombre oficial de un DNI mientras se escribe en la ficha del postulante. No guarda nada."""
    return member_consulta_dni(request, datos)


@app.post("/postulantes/{postulante_id}/datos")
def postulante_datos(request: Request, postulante_id: str, datos: dict = Body(...)):
    """Datos personales del postulante: se guardan en su ficha de Público, la única que los tiene. Con DNI, el nombre
    queda como en su DNI (así sale en la boleta); si el DNI es de otra persona o de un socio, no se guarda."""
    from webapp import consulta_documento
    d = pdb.get_postulante(postulante_id)
    if not d or d.get("member_id"):
        return JSONResponse({"error": "Ya es socio: sus datos se cambian en su ficha del padrón" if d else "Postulación no encontrada"},
                            status_code=409 if d else 404)
    v = {k: " ".join(str(datos.get(k) or "").split())[:120]
         for k in ("nombre", "apellido", "dni", "celular", "titulo", "empresa", "ciudad")}
    errores = {} if v["nombre"] else {"nombre": "Escribe sus nombres"}
    if v["dni"]:
        try:
            v["dni"] = pdb.documento_de_socio(v["dni"])
        except ValueError as e:
            errores["dni"] = str(e)
        else:
            ya = pdb.members_col.find_one({"dni": v["dni"]}, {"member_id": 1})
            if ya:
                errores["dni"] = f"Ese documento ya es del socio {ya['member_id']}"
            elif re.fullmatch(r"\d{8}", v["dni"]):
                of = consulta_documento.persona_de_dni(v["dni"])
                if not of.get("error"):
                    if consulta_documento.comparar(f"{v['nombre']} {v['apellido']}", of) == "otro":
                        errores["dni"] = f"Ese DNI es de {of['nombre'].title()}. Revisa el número o corrige el nombre"
                    else:
                        v["nombre"], v["apellido"] = of["nombres"].title(), of["apellidos"].title()
    if errores:
        return JSONResponse({"errores": errores}, status_code=422)
    cambios = [k for k, x in v.items() if x != str(d["persona"].get(k) or "")]
    if cambios:
        pdb.update_prospecto(d["prospecto_id"], v)
        pdb.postulantes_col.update_one({"_id": ObjectId(postulante_id)}, {"$push": {"historial": pdb._hist(
            "datos actualizados", _usuario(request), ", ".join({"dni": "DNI", "titulo": "profesión"}.get(k, k) for k in cambios))}})
    return {"ok": True}


@app.post("/postulantes/{postulante_id}/requisito")
async def postulante_requisito(request: Request, postulante_id: str):
    data = await request.json()
    try:
        nota = data.get("nota")
        pdb.marcar_requisito_postulante(postulante_id, str(data.get("id") or ""), bool(data.get("hecho")),
                                        _usuario(request), nota=str(nota) if nota is not None else None)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"ok": True}


@app.post("/postulantes/{postulante_id}/nota")
async def postulante_nota(request: Request, postulante_id: str, texto: str = Form("")):
    try:
        pdb.agregar_nota_postulante(postulante_id, texto, _usuario(request))
    except ValueError as e:
        return RedirectResponse(f"/postulantes/{postulante_id}?error=" + _quote(str(e)), status_code=303)
    return RedirectResponse(f"/postulantes/{postulante_id}?ok=" + _quote("Nota agregada"), status_code=303)


def _nombre_oficial_de_postulante(postulante_id: str, dni: str = "") -> None:
    """Antes del alta: sus nombres y apellidos quedan como en su DNI (lo que llega por correo suele venir incompleto o
    cruzado) y así pasan al padrón. Un DNI de otra persona detiene el alta; sin DNI o sin servicio, sigue como está."""
    d = pdb.postulantes_col.find_one({"_id": ObjectId(postulante_id)}) if ObjectId.is_valid(postulante_id) else None
    if not d or d.get("etapa") != "aprobado":
        return
    pub = pdb.publico_col.find_one({"_id": ObjectId(d["prospecto_id"])}, {"nombre": 1, "apellido": 1, "dni": 1}) or {}
    if dni:                              # escrito en el botón de alta porque su ficha no lo tenía
        dni = pdb.documento_de_socio(dni)
    _prospecto_con_su_dni(pub, dni or pdb._dni_de_postulante(d, pub), guardar_dni=bool(dni))


def _prospecto_con_su_dni(pub: dict, dni: str, guardar_dni: bool = False) -> None:
    if not dni:
        return
    nombre, apellido = _nombre_segun_dni(dni, pub.get("nombre") or "", pub.get("apellido") or "")
    pdb.publico_col.update_one({"_id": pub["_id"]}, {"$set": {"nombre": nombre, "apellido": apellido,
                                                             **({"dni": dni} if guardar_dni else {})}})


@app.post("/postulantes/{postulante_id}/alta")
async def postulante_alta(request: Request, postulante_id: str, periodo_actual: str = Form(""), sin_pago: str = Form(""),
                          volver: str = Form(""), dni: str = Form(""), fecha_ingreso: str = Form("")):
    try:
        await _en_hilo(_nombre_oficial_de_postulante, postulante_id, dni.strip())
        mid = pdb.alta_postulante_como_socio(postulante_id, periodo_actual or None, _usuario(request), sin_pago=sin_pago == "1",
                                             fecha_ingreso=fecha_ingreso)
    except ValueError as e:
        return RedirectResponse(f"/postulantes/{postulante_id}?error=" + _quote(str(e)), status_code=303)
    if volver == "lista":
        return RedirectResponse("/postulantes?etapa=aprobado&ok=" + _quote(f"Ya es socio: {mid}"), status_code=303)
    return RedirectResponse(f"/members/{mid}?ok=" + _quote("Postulante dado de alta como socio"), status_code=303)


@app.post("/api/publico/preview")
async def api_publico_preview(request: Request):
    data           = await request.json()
    search         = data.get("search", "")
    estado         = data.get("estado", "")
    ciudad         = data.get("ciudad", "")
    titulo         = data.get("titulo", "")
    empresa        = data.get("empresa", "")
    fuente         = data.get("fuente", "")
    # La pantalla de Comunicaciones manda «tag» (uno); Público manda «tags» (lista). Antes «tag» se ignoraba.
    _raw_tags       = data.get("tags") or data.get("tag") or []
    tags            = [t.strip() for t in _raw_tags.split(",") if t.strip()] if isinstance(_raw_tags, str) else (_raw_tags if isinstance(_raw_tags, list) else [])
    es_socio        = data.get("es_socio", "")
    _raw_zoom       = data.get("zoom_evento_id", [])
    zoom_evento_ids = [_raw_zoom] if isinstance(_raw_zoom, str) and _raw_zoom else (_raw_zoom if isinstance(_raw_zoom, list) else [])
    zoom_asistio    = data.get("zoom_asistio", "")
    docs = pdb.get_prospectos_all(search=search, estado=estado, ciudad=ciudad,
                                  titulo=titulo, empresa=empresa, fuente=fuente,
                                  tags=tags, es_socio=es_socio,
                                  zoom_evento_ids=zoom_evento_ids,
                                  zoom_asistio=zoom_asistio,
                                  asistencias_min=_safe_int(data.get("asistencias_min"), 0),
                                  actividad=data.get("actividad", ""), interes=data.get("interes", ""),
                                  nuevos_evento=data.get("nuevos_evento", "") if _oid_valido(data.get("nuevos_evento")) else "")
    result = [{"_id": str(d.get("_id", "")),
               "nombre": d.get("nombre", ""),
               "apellido": d.get("apellido", ""),
               "email": d.get("email", "")} for d in docs
              if d.get("email") and d.get("email_estado") != "rebotado" and not d.get("sin_avisos")]
    return {"total": len(result), "destinatarios": result,
            "sin_avisos": sum(1 for d in docs if d.get("sin_avisos")),
            "rebotados": sum(1 for d in docs if d.get("email_estado") == "rebotado")}


@app.post("/api/publico/enviar-comunicacion")
async def api_publico_enviar(request: Request):
    if not auth.puede_req(request, "comunicaciones.enviar"):
        return _sin_accion("comunicaciones.enviar")
    data          = await request.json()
    asunto        = (data.get("asunto") or "").strip()
    cuerpo        = (data.get("cuerpo") or "").strip()
    plantilla     = data.get("plantilla", "libre")
    destinatarios = data.get("destinatarios", [])
    filtros       = data.get("filtros", {})
    disclaimer    = data.get("disclaimer", True)
    attachments_raw  = data.get("attachments", [])
    imagenesInline   = data.get("imagenesInline", [])

    if not asunto or not cuerpo:
        return JSONResponse({"error": "Asunto y mensaje son obligatorios."}, status_code=422)
    if not destinatarios:
        return JSONResponse({"error": "No hay destinatarios seleccionados."}, status_code=422)
    if len(destinatarios) > MAX_BULK_RECIPIENTS:
        return JSONResponse(
            {"error": f"Máximo {MAX_BULK_RECIPIENTS} destinatarios por envío."},
            status_code=400,
        )
    # Los emails que rebotaron no se vuelven a usar (aunque vengan en la lista del navegador).
    rebotados = pdb.emails_publico_rebotados([d.get("email", "") for d in destinatarios])
    destinatarios = [d for d in destinatarios if (d.get("email") or "").lower() not in rebotados]
    sin_permiso = pdb.emails_publico_sin_avisos([d.get("email", "") for d in destinatarios])
    destinatarios = [d for d in destinatarios if (d.get("email") or "").lower() not in sin_permiso]
    if not destinatarios:
        return JSONResponse({"error": "Todos los destinatarios tienen el email rebotado o no autorizaron avisos."}, status_code=422)

    mensajes = []
    inline_atts: list = []
    for d in destinatarios:
        if not d.get("email"):
            continue
        nombre   = d.get("nombre", "")
        asunto_p = asunto.replace("{{nombre}}", nombre)
        cuerpo_p = cuerpo.replace("{{nombre}}", _html_escape(nombre))  # lo escribe un tercero
        cuerpo_html = mailer._render_body(cuerpo_p)
        full_html   = f'<div style="color:#475569;line-height:1.7">{cuerpo_html}</div>'
        if imagenesInline:
            full_html, inline_atts = _process_inline_images(full_html, imagenesInline)
        else:
            inline_atts = []
        html_body = mailer._base_html(full_html, disclaimer=disclaimer)
        mensajes.append({"to": d["email"], "nombre": nombre, "subject": asunto_p, "html_body": html_body})

    all_attachments = list(attachments_raw) + inline_atts if imagenesInline else list(attachments_raw)
    enviados, fallidos, errores, fallidos_detalle = await mailer.send_bulk(
        mensajes, attachments=all_attachments or None
    )

    if enviados == 0 and fallidos > 0:
        return JSONResponse(
            {"error": f"No se pudo enviar ningún correo. Error: {errores[0] if errores else 'desconocido'}"},
            status_code=500,
        )

    usuario = request.session.get("user_email", "")
    # Log to each prospecto
    for d in destinatarios:
        if d.get("_id"):
            try:
                pdb.log_comunicacion_prospecto(d["_id"], asunto, plantilla_nombre=plantilla)
            except Exception:
                pass
    pdb.save_comunicacion_log(asunto, plantilla, filtros, destinatarios, usuario, fallidos_detalle, cuerpo=cuerpo)

    return {"ok": True, "enviados": enviados, "fallidos": fallidos,
            "errores": errores if errores else [],
            "fallidos_detalle": fallidos_detalle}


# ── Redes Sociales ────────────────────────────────────────────────────────────

@app.get("/redes", response_class=HTMLResponse)
def redes_dashboard(request: Request):
    cuentas       = pdb.get_redes_metricas_latest()
    historico     = pdb.get_redes_metricas_historico()
    posts, _      = pdb.get_redes_posts(per_page=10)
    cronograma    = pdb.get_cronograma(estado="programado")
    todas_cuentas = pdb.get_redes_cuentas()
    return templates.TemplateResponse(request, "redes_dashboard.html", _ctx(request,
        cuentas=cuentas,
        historico=historico,
        posts_recientes=posts,
        cronograma_prox=cronograma[:6],
        todas_cuentas=todas_cuentas,
        plataformas_config=pdb.PLATAFORMAS_CONFIG,
    ))


@app.post("/redes/cuentas/add")
async def redes_cuentas_add(
    plataforma: str = Form(...),
    nombre:     str = Form(...),
    url:        str = Form(...),
    handle:     str = Form(""),
):
    pdb.create_red_cuenta(plataforma, nombre, url, handle)
    return RedirectResponse("/redes?tab=cuentas", status_code=303)


@app.post("/redes/cuentas/{cuenta_id}/update")
async def redes_cuentas_update(
    cuenta_id: str,
    nombre: str = Form(...),
    url:    str = Form(...),
    handle: str = Form(""),
    activo: str = Form(""),
):
    pdb.update_red_cuenta(cuenta_id, {
        "nombre": nombre,
        "url":    url,
        "handle": handle,
        "activo": activo == "on",
    })
    return RedirectResponse("/redes?tab=cuentas", status_code=303)


@app.post("/redes/cuentas/{cuenta_id}/delete")
async def redes_cuentas_delete(cuenta_id: str):
    pdb.delete_red_cuenta(cuenta_id)
    return RedirectResponse("/redes?tab=cuentas", status_code=303)


@app.get("/redes/posts", response_class=HTMLResponse)
def redes_posts_view(
    request:    Request,
    plataforma: str = "",
    tipo:       str = "",
    search:     str = "",
    page:       int = 1,
):
    posts, total = pdb.get_redes_posts(plataforma=plataforma, tipo=tipo,
                                        search=search, page=page)
    cuentas = pdb.get_redes_cuentas()
    return templates.TemplateResponse(request, "redes_posts.html", _ctx(request,
        posts=posts, total=total, page=page, per_page=50,
        plataforma=plataforma, tipo=tipo, search=search,
        cuentas=cuentas,
        tipos_contenido=pdb.TIPOS_CONTENIDO_REDES,
        plataformas_config=pdb.PLATAFORMAS_CONFIG,
    ))


@app.post("/redes/posts/add")
async def redes_posts_add(
    cuenta_id:        str = Form(...),
    plataforma:       str = Form(...),
    url:              str = Form(""),
    tipo:             str = Form(""),
    titulo:           str = Form(...),
    descripcion:      str = Form(""),
    fecha_publicacion:str = Form(""),
    views:      str = Form(""), likes:      str = Form(""),
    comentarios:str = Form(""), compartidos:str = Form(""),
    guardados:  str = Form(""), alcance:    str = Form(""),
    impresiones:str = Form(""),
):
    pdb.create_red_post(cuenta_id, plataforma, url, tipo, titulo,
                         fecha_publicacion, descripcion, {
        "views": _safe_int(views), "likes": _safe_int(likes),
        "comentarios": _safe_int(comentarios), "compartidos": _safe_int(compartidos),
        "guardados": _safe_int(guardados), "alcance": _safe_int(alcance),
        "impresiones": _safe_int(impresiones),
    })
    return RedirectResponse("/redes/posts", status_code=303)


@app.post("/redes/posts/{post_id}/update")
async def redes_posts_update(
    post_id:          str,
    url:              str = Form(""),
    tipo:             str = Form(""),
    titulo:           str = Form(""),
    descripcion:      str = Form(""),
    fecha_publicacion:str = Form(""),
    views:      str = Form(""), likes:      str = Form(""),
    comentarios:str = Form(""), compartidos:str = Form(""),
    guardados:  str = Form(""), alcance:    str = Form(""),
    impresiones:str = Form(""),
):
    pdb.update_red_post(post_id, {
        "url": url, "tipo": tipo, "titulo": titulo,
        "descripcion": descripcion, "fecha_publicacion": fecha_publicacion,
        "views": _safe_int(views), "likes": _safe_int(likes),
        "comentarios": _safe_int(comentarios), "compartidos": _safe_int(compartidos),
        "guardados": _safe_int(guardados), "alcance": _safe_int(alcance),
        "impresiones": _safe_int(impresiones),
    })
    return RedirectResponse("/redes/posts", status_code=303)


@app.post("/redes/posts/{post_id}/delete")
async def redes_posts_delete(post_id: str):
    pdb.delete_red_post(post_id)
    return RedirectResponse("/redes/posts", status_code=303)


@app.get("/redes/cronograma", response_class=HTMLResponse)
def redes_cronograma_view(
    request:     Request,
    plataforma:  str = "",
    estado:      str = "",
    search:      str = "",
    fecha_desde: str = "",
    fecha_hasta: str = "",
):
    items   = pdb.get_cronograma(plataforma=plataforma, estado=estado,
                                  search=search, fecha_desde=fecha_desde,
                                  fecha_hasta=fecha_hasta)
    cuentas = pdb.get_redes_cuentas()
    return templates.TemplateResponse(request, "redes_cronograma.html", _ctx(request,
        items=items, cuentas=cuentas,
        plataforma=plataforma, estado=estado,
        search=search, fecha_desde=fecha_desde, fecha_hasta=fecha_hasta,
        tipos_contenido=pdb.TIPOS_CONTENIDO_REDES,
        estados_cronograma=pdb.ESTADOS_CRONOGRAMA,
        plataformas_config=pdb.PLATAFORMAS_CONFIG,
    ))


@app.post("/redes/cronograma/add")
async def redes_cronograma_add(
    plataforma:       str = Form(...),
    cuenta_id:        str = Form(""),
    titulo:           str = Form(...),
    descripcion:      str = Form(""),
    tipo_contenido:   str = Form(""),
    fecha_planificada:str = Form(...),
    hora_planificada: str = Form(""),
    responsable:      str = Form(""),
    notas:            str = Form(""),
    estado:           str = Form("borrador"),
):
    pdb.create_cronograma_item(plataforma, titulo, descripcion, tipo_contenido,
                                fecha_planificada, hora_planificada, estado,
                                responsable, notas, cuenta_id)
    return RedirectResponse("/redes/cronograma", status_code=303)


@app.post("/redes/cronograma/{item_id}/update")
async def redes_cronograma_update(
    item_id:          str,
    plataforma:       str = Form(""),
    titulo:           str = Form(""),
    descripcion:      str = Form(""),
    tipo_contenido:   str = Form(""),
    fecha_planificada:str = Form(""),
    hora_planificada: str = Form(""),
    responsable:      str = Form(""),
    notas:            str = Form(""),
    estado:           str = Form(""),
):
    pdb.update_cronograma_item(item_id, {
        "plataforma": plataforma, "titulo": titulo,
        "descripcion": descripcion, "tipo_contenido": tipo_contenido,
        "fecha_planificada": fecha_planificada,
        "hora_planificada": hora_planificada or None,
        "responsable": responsable, "notas": notas, "estado": estado,
    })
    return RedirectResponse("/redes/cronograma", status_code=303)


@app.post("/redes/cronograma/{item_id}/delete")
async def redes_cronograma_delete(item_id: str):
    pdb.delete_cronograma_item(item_id)
    return RedirectResponse("/redes/cronograma", status_code=303)


# ── Alianzas ──────────────────────────────────────────────────────────────────
# La búsqueda se hace desde Claude Code (/buscar-alianzas); aquí solo se consulta y se da seguimiento.

@app.get("/alianzas", response_class=HTMLResponse)
def alianzas_lista(request: Request, search: str = "", tipo: str = "", ambito: str = "",
                         estado: str = "", orden: str = "puntaje"):
    tipos = catalogos.get_catalogo("tipos_institucion")
    return templates.TemplateResponse(request, "alianzas.html", _ctx(
        request,
        alianzas=pdb.get_alianzas(search, tipo, ambito, estado, orden),
        conteos=pdb.contar_alianzas_por_estado(),
        corridas=pdb.get_corridas_alianzas(),
        cfg=catalogos.get_alianzas_config(),
        estados=catalogos.ESTADOS_ALIANZA, ambitos=catalogos.AMBITOS_ALIANZA,
        tipos_institucion=tipos, etiquetas_tipo={t["valor"]: t["label"] for t in tipos},
        search=search, tipo=tipo, ambito=ambito, estado=estado, orden=orden,
    ))


@app.post("/alianzas/nueva")
async def alianzas_nueva(nombre: str = Form(...), tipo: str = Form("otra"), ambito: str = Form("nacional"),
                         pais: str = Form(""), web: str = Form(""), por_que_importante: str = Form(""),
                         por_que_estrategica: str = Form("")):
    error = pdb.crear_alianza_manual(nombre, tipo, ambito, pais, web, por_que_importante, por_que_estrategica)
    if error:
        return RedirectResponse(f"/alianzas?error={_quote(error)}", status_code=303)
    return RedirectResponse("/alianzas?estado=en_evaluacion", status_code=303)


@app.post("/alianzas/configuracion")
async def alianzas_configuracion(perfil: str = Form(""), criterios: str = Form(""),
                                 propuestas_por_corrida: int = Form(5)):
    catalogos.set_alianzas_config({
        "perfil": perfil.strip(), "criterios": criterios.strip(),
        "propuestas_por_corrida": min(max(1, propuestas_por_corrida), 15),
    })
    return RedirectResponse("/alianzas", status_code=303)


@app.post("/alianzas/{alianza_id}/seguimiento")
async def alianzas_seguimiento(alianza_id: str, estado: str = Form(...), responsable: str = Form(""),
                               fecha_seguimiento: str = Form(""), notas: str = Form("")):
    try:
        pdb.actualizar_seguimiento_alianza(alianza_id, estado, responsable, fecha_seguimiento, notas)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return RedirectResponse("/alianzas", status_code=303)


# ── Ponentes ──────────────────────────────────────────────────────────────────
# La búsqueda se hace desde Claude Code (/buscar-ponentes); aquí solo se consulta y se da seguimiento.

@app.get("/ponentes", response_class=HTMLResponse)
def ponentes_lista(request: Request, search: str = "", estado: str = "", ambito: str = "", evento: str = "",
                         origen: str = "", orden: str = "puntaje"):
    return templates.TemplateResponse(request, "ponentes.html", _ctx(
        request,
        ponentes=pdb.get_ponentes(search, estado, ambito, evento, origen, orden),
        conteos=pdb.contar_ponentes_por_estado(),
        corridas=pdb.get_corridas_ponentes(),
        cfg=catalogos.get_ponentes_config(),
        estados=catalogos.ESTADOS_PONENTE, ambitos=catalogos.AMBITOS_ALIANZA, origenes=catalogos.ORIGENES_PONENTE,
        eventos_proximos=pdb.get_eventos_proximos_lista(), evento_filtro=pdb.get_evento(evento) if evento else None,
        search=search, estado=estado, ambito=ambito, evento=evento, origen=origen, orden=orden,
    ))


@app.post("/ponentes/nuevo")
async def ponentes_nuevo(nombre: str = Form(...), cargo: str = Form(""), institucion: str = Form(""),
                         pais: str = Form(""), ambito: str = Form("nacional"), linkedin: str = Form(""),
                         temas: str = Form(""), por_que_relevante: str = Form("")):
    error = pdb.crear_ponente_manual(nombre, cargo, institucion, pais, ambito, linkedin, temas, por_que_relevante)
    if error:
        return RedirectResponse(f"/ponentes?error={_quote(error)}", status_code=303)
    return RedirectResponse(f"/ponentes?search={_quote(nombre.strip())}", status_code=303)


@app.post("/ponentes/configuracion")
async def ponentes_configuracion(publico: str = Form(""), temas: str = Form(""), politica: str = Form(""),
                                 propuestas_por_corrida: int = Form(6), minimo_nacionales: int = Form(2),
                                 minimo_internacionales: int = Form(2), paises_prioritarios: str = Form(""),
                                 instituciones_referencia: str = Form("")):
    maximo = min(max(1, propuestas_por_corrida), 15)
    nac = min(max(0, minimo_nacionales), maximo)
    catalogos.set_ponentes_config({
        "publico": publico.strip(), "temas": temas.strip(), "politica": politica.strip(),
        "propuestas_por_corrida": maximo, "minimo_nacionales": nac,
        "minimo_internacionales": min(max(0, minimo_internacionales), maximo - nac),
        "paises_prioritarios": paises_prioritarios.strip()[:500],
        "instituciones_referencia": instituciones_referencia.strip()[:2000],
    })
    return RedirectResponse("/ponentes", status_code=303)


@app.post("/ponentes/{ponente_id}/seguimiento")
async def ponentes_seguimiento(ponente_id: str, estado: str = Form(...), responsable: str = Form(""),
                               fecha_seguimiento: str = Form(""), notas: str = Form(""), volver: str = Form("")):
    try:
        pdb.actualizar_seguimiento_ponente(ponente_id, estado, responsable, fecha_seguimiento, notas)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return RedirectResponse(volver if volver.startswith("/ponentes") else "/ponentes", status_code=303)


@app.post("/ponentes/{ponente_id}/agregar-evento")
async def ponentes_agregar_evento(ponente_id: str, evento_id: str = Form(...)):
    error = pdb.agregar_ponente_a_evento(ponente_id, evento_id)
    if error:
        return RedirectResponse(f"/ponentes?error={_quote(error)}", status_code=303)
    return RedirectResponse(f"/eventos/{evento_id}#expositores", status_code=303)
