"""API pública para la web ipidet.org (/api/web/...).

Solo responde cuando la web está publicada en /sitio (o a una sesión del panel: vista previa).
Solo expone lo que ya es público y lo que el equipo carga en la plataforma:
- GET  /api/web/sitio      contacto y redes, consejo directivo vigente (nombre, cargo, foto), eventos
                           publicables, cuotas vigentes, aliadas y eventos realizados.
- POST /api/web/contacto   formulario de contacto → ficha en Público + Pendiente + aviso por Telegram.
- POST /api/web/suscribir  boletín → ficha en Público con la etiqueta «boletin».

Nunca devuelve correos, teléfonos ni datos de socios o de pagos. Los formularios tienen campo trampa
(honeypot), límites de tamaño y de envíos por IP. La web los llama desde ipidet.org (CORS en app.py).
"""
import re
import time
from collections import defaultdict, deque
from datetime import date, datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from config import catalogos
from webapp import seguridad

router = APIRouter()

_EMAIL = re.compile(r"[a-z0-9_][a-z0-9._%+-]{0,63}@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,24}", re.I | re.A)
_TEMAS_CONTACTO = {
    "admision": "Información sobre afiliación",
    "pago": "Consulta sobre pago de cuota",
    "evento": "Inscripción a un evento",
    "comprobante": "Facturación y comprobantes",
    "institucional": "Convenios institucionales",
    "otro": "Otro",
}

# ── Límite de envíos por IP (en memoria: suficiente para una sola instancia) ──
_envios: dict[str, deque] = defaultdict(deque)
_MAX_POR_HORA = 5
_MAX_POR_DIA = 150   # entre todas las IP: un ataque distribuido no llena Público, Pendientes ni Telegram
_dia: deque = deque()


def _ip(request: Request) -> str:
    return seguridad.ip_cliente(request)


def _permitido(ip: str) -> bool:
    ahora = time.monotonic()
    while _dia and ahora - _dia[0] > 86400:
        _dia.popleft()
    if len(_dia) >= _MAX_POR_DIA:
        return False
    if len(_envios) > 5000:
        _envios.clear()
    cola = _envios[ip]
    while cola and ahora - cola[0] > 3600:
        cola.popleft()
    if len(cola) >= _MAX_POR_HORA:
        return False
    cola.append(ahora)
    _dia.append(ahora)
    return True


def _texto(v, n: int) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def email_valido(v: str) -> bool:
    return bool(_EMAIL.fullmatch(v or ""))


def dato_persona(v, n: int) -> str:
    """Nombre, celular, empresa… escrito por un visitante. Luego se muestra en el panel, va en correos
    HTML y sale a Excel: sin etiquetas, comillas de código, enlaces ni inicio de fórmula."""
    limpio = re.sub(r'[<>"`{}\[\]\\]', "", str(v or "")).replace("'", "’")
    limpio = re.sub(r"(?i)\w*:/+\S*|www\.\S*", "", limpio)
    return re.sub(r"^[=@\-\s]+", "", _texto(limpio, n))


# ── Datos del sitio ────────────────────────────────────────────────────────────
_cache: dict = {}
_TTL = 300  # 5 minutos: la web no consulta la base en cada visita


def _flyer(url: str) -> str:
    m = re.search(r"drive\.google\.com/(?:file/d/|uc\?.*?[?&]id=)([a-zA-Z0-9_-]+)", url or "")
    return f"https://drive.google.com/thumbnail?id={m.group(1)}&sz=w1200" if m else (url or "")


def _eventos(pdb) -> list[dict]:
    """Eventos que se muestran en la web: no cancelados, de los últimos 18 meses o próximos, y que el
    equipo marcó para publicar (publicar_web) o que tienen flyer (lo que se promociona). Con
    publicar_web = false nunca salen."""
    desde = date.today().replace(year=date.today().year - 1, month=1, day=1).isoformat()
    filas = []
    for e in pdb.eventos_col.find(
        {"estado": {"$ne": "cancelado"}, "fecha": {"$gte": desde}, "publicar_web": {"$ne": False},
         "$or": [{"publicar_web": True}, {"flyer_url": {"$nin": [None, ""]}}]},
        {"titulo": 1, "fecha": 1, "hora": 1, "modalidad": 1, "lugar": 1, "flyer_url": 1, "link_registro": 1,
         "descripcion": 1, "precio": 1, "inscripcion_web": 1, "cobro": 1},
    ).sort("fecha", -1).limit(40):
        filas.append({
            "id": str(e["_id"]), "titulo": e.get("titulo", ""), "fecha": e.get("fecha", ""), "hora": e.get("hora", ""),
            "modalidad": e.get("modalidad", ""), "lugar": e.get("lugar", ""), "flyer": _flyer(e.get("flyer_url", "")),
            "registro": e.get("link_registro", "") if (e.get("fecha") or "") >= date.today().isoformat()
            and not e.get("inscripcion_web") and e.get("cobro") != "pago" else "",
            "descripcion": _texto(e.get("descripcion"), 600), "precio": e.get("precio", ""),
        })
    return filas


def _sitio() -> dict:
    from webapp import db as pdb, organizacion as org
    o = catalogos.get_organizacion()
    con = org.consejo(incluir_anteriores=False)
    hoy = date.today().isoformat()
    cuotas = [{"nombre": p.get("nombre", ""), "tipo": p.get("tipo", ""), "precio": p.get("precio"), "periodo": p.get("periodo", "")}
              for p in pdb.productos_col.find({"activo": True, "tipo": {"$in": list(catalogos.TIPOS_CUOTA)},
                                               "periodo": catalogos.get_periodo_actual()},
                                              {"nombre": 1, "tipo": 1, "precio": 1, "periodo": 1})]
    return {
        "actualizado": datetime.now(timezone.utc).isoformat(),
        "contacto": {k: o.get(k, "") for k in ("email", "web", "telefono", "ciudad", "linkedin", "instagram",
                                                "facebook", "youtube")},
        "consejo": [{"nombre": d["nombre"], "cargo": d.get("cargo", ""), "foto": d.get("foto_url", ""),
                     "desde": d.get("desde", ""), "hasta": d.get("hasta", "")} for d in con["vigente"]],
        "eventos": _eventos(pdb),
        "cuotas": cuotas,
        "aliadas": [{"nombre": a.get("nombre", ""), "siglas": a.get("siglas", ""), "web": a.get("web", "")}
                    for a in pdb.alianzas_col.find({"estado": "aliada"}, {"nombre": 1, "siglas": 1, "web": 1}).limit(20)],
        "cifras": {
            "eventos_realizados": pdb.eventos_col.count_documents({"estado": {"$ne": "cancelado"}, "fecha": {"$lt": hoy}}),
        },
    }


def _cerrada(request: Request) -> bool:
    from webapp.sitio import config as sitio_cfg
    return not request.session.get("user_email") and not sitio_cfg.publicada()


@router.get("/api/web/sitio")
async def sitio(request: Request):
    if _cerrada(request):
        return _rechazo("La web todavía no está publicada.", 404)
    hit = _cache.get("sitio")
    if not hit or time.monotonic() - hit[0] > _TTL:
        from fastapi.concurrency import run_in_threadpool
        hit = (time.monotonic(), await run_in_threadpool(_sitio))
        _cache["sitio"] = hit
    return JSONResponse(hit[1], headers={"Cache-Control": "private, max-age=300"})


# ── Formularios ────────────────────────────────────────────────────────────────

def _ficha_publico(email: str, datos: dict, etiqueta: str, fuente_detalle: str) -> str:
    """Crea o completa la ficha en Público (sin pisar lo que ya tiene) y devuelve su id."""
    from webapp import db as pdb
    ahora = datetime.now(timezone.utc)
    socio = pdb.socios_por_email([email]).get(email)
    existente = pdb.publico_col.find_one({"email": email})
    if existente:
        cambios = {k: v for k, v in datos.items() if v and not existente.get(k)}
        if socio and not existente.get("es_socio"):
            cambios.update(es_socio=True, member_id=socio)
        pdb.publico_col.update_one({"_id": existente["_id"]},
                                   {"$set": {**cambios, "updated_at": ahora}, "$addToSet": {"tags": etiqueta}})
        return str(existente["_id"])
    return str(pdb.publico_col.insert_one({
        "nombre": "", "apellido": "", "celular": "", "titulo": "", "empresa": "", "ciudad": "", "notas": "",
        **datos, "email": email, "fuente": "portal", "fuente_detalle": fuente_detalle, "estado": "nuevo",
        "tags": [etiqueta], "es_socio": bool(socio), "sin_avisos": etiqueta != "boletin", "member_id": socio, "comunicaciones": [],
        "created_at": ahora, "updated_at": ahora,
    }).inserted_id)


def _rechazo(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


@router.post("/api/web/contacto")
async def contacto(request: Request):
    if _cerrada(request):
        return _rechazo("La web todavía no está publicada.", 404)
    try:
        data = await request.json()
    except Exception:
        return _rechazo("Datos inválidos.")
    if _texto(data.get("web"), 10):          # campo trampa: una persona no lo ve ni lo llena
        return {"ok": True}
    email = _texto(data.get("email"), 120).lower()
    mensaje = str(data.get("mensaje") or "").strip()[:3000]
    if not email_valido(email):
        return _rechazo("Revisa tu correo electrónico.")
    if len(mensaje) < 5:
        return _rechazo("Cuéntanos en qué podemos ayudarte.")
    if not data.get("acepta"):
        return _rechazo("Necesitamos tu autorización para responderte.")
    if not _permitido(_ip(request)):
        return _rechazo("Recibimos varios mensajes seguidos. Inténtalo más tarde o escríbenos por WhatsApp.", 429)
    from webapp import db as pdb
    tema = data.get("tema") if data.get("tema") in _TEMAS_CONTACTO else "otro"
    nombre, apellido = dato_persona(data.get("nombre"), 80), dato_persona(data.get("apellido"), 80)
    celular = re.sub(r"[^0-9+() -]", "", _texto(data.get("celular"), 30))
    pid = _ficha_publico(email, {"nombre": nombre, "apellido": apellido, "celular": celular}, "web-contacto",
                         "Formulario de contacto de la web")
    pdb.create_pendiente(
        titulo=f"Web · {_TEMAS_CONTACTO[tema]}: {nombre} {apellido}".strip()[:140],
        descripcion=f"De: {nombre} {apellido} <{email}> {celular}\nFicha: /publico/{pid}\n\n{mensaje}",
        prioridad="media",
    )
    try:
        from webapp import agente_correo
        agente_correo._tg("sendMessage", chat_id=agente_correo.TELEGRAM_CHAT_ID,
                          text=f"🌐 Mensaje desde la web · {_TEMAS_CONTACTO[tema]}\nDe: {nombre} {apellido} <{email}>\n\n{mensaje[:1500]}",
                          disable_web_page_preview="true")
    except Exception:
        pass
    return {"ok": True}


# El mismo texto de la casilla del boletín (_macros.html). Si cambia allá, cambia aquí: es la constancia de lo autorizado.
TEXTO_CONSENTIMIENTO = ("Autorizo a IPIDET a usar mi correo para enviarme invitaciones a eventos y comunicados, "
                        "según la Política de privacidad. Puedo retirar esta autorización cuando quiera.")


@router.post("/api/web/suscribir")
async def suscribir(request: Request):
    if _cerrada(request):
        return _rechazo("La web todavía no está publicada.", 404)
    try:
        data = await request.json()
    except Exception:
        return _rechazo("Datos inválidos.")
    if _texto(data.get("web"), 10):
        return {"ok": True}
    email = _texto(data.get("email"), 120).lower()
    if not email_valido(email):
        return _rechazo("Revisa tu correo electrónico.")
    if data.get("acepta") is not True:   # consentimiento expreso (Ley N.º 29733): sin marcar la casilla no se guarda nada
        return _rechazo("Marca la casilla para autorizarnos a enviarte avisos.")
    if not _permitido(_ip(request)):
        return _rechazo("Inténtalo de nuevo más tarde.", 429)
    pid = _ficha_publico(email, {}, "boletin", "Suscripción al boletín desde la web")
    # Queda constancia de qué autorizó y cuándo; quien antes no quería avisos y ahora se suscribe, vuelve a recibirlos.
    from bson import ObjectId
    from webapp import db as pdb
    pdb.publico_col.update_one({"_id": ObjectId(pid)}, {"$set": {"sin_avisos": False, "consentimiento_boletin": {
        "fecha": datetime.now(timezone.utc), "texto": TEXTO_CONSENTIMIENTO, "origen": "web"}}})
    return {"ok": True}
