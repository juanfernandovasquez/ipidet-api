"""Páginas de registro sencillo (pedido del usuario, 2026-12-26: «un registro súper sencillo: correo, nombre, apellido y
celular… poca fricción, pero que estén en nuestra base de datos», «landing pages»).

- `/web/registro` es la general (siempre existe) y `/web/registro/<slug>` una por campaña o evento. Se arman en
  Sitio web → Páginas de registro (colección `web_registro_paginas`), sin tocar código.
- Quien se registra entra a Público con la etiqueta de la página y su autorización (Ley 29733). NO es una cuenta: no
  verifica el correo, no abre sesión ni pide DNI. La cuenta (Mi cuenta) se ofrece después, como siguiente paso.
- `web_registros`: un documento por persona y página, con la fecha y por dónde llegó (`?de=whatsapp`).
- La respuesta es la misma si el correo ya estaba: la página no dice quién está en la base."""
import io
import re
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pymongo.errors import DuplicateKeyError
from urllib.parse import quote, urlencode

from config.mongo_client import db
from webapp import seguridad, web_publica
from webapp.sitio import config, cuentas, eventos

paginas_col = db.web_registro_paginas
registros_col = db.web_registros
router = APIRouter()   # panel; las rutas públicas están en rutas.py

GENERAL = "general"
# Contenido de la página general mientras el equipo no la guarde (como los «inicial» de los catálogos).
_INICIAL = {
    "slug": GENERAL, "titulo": "Entérate primero de lo que pasa en tributación",
    "texto": "Déjanos tus datos y te avisamos de nuestros eventos, publicaciones y convocatorias.",
    "beneficios": ["Invitaciones a conversatorios y foros antes que nadie", "Nuevas revistas y artículos de la Biblioteca",
                   "Aviso cuando abra la convocatoria para asociarte"],
    "boton": "Registrarme", "gracias": "Te escribiremos cuando tengamos novedades.", "regalo_texto": "", "regalo_url": "",
    "evento_id": "", "etiqueta": "Registro web", "activa": True, "visitas": 0,
}
CANALES = [("whatsapp", "WhatsApp"), ("linkedin", "LinkedIn"), ("correo", "Correo"), ("qr", "Código QR")]
CONSENTIMIENTO = ("Autorizo a IPIDET a usar mi correo y mi celular para enviarme invitaciones a eventos y comunicados, "
                  "según la Política de privacidad. Puedo retirar esta autorización cuando quiera.")
# Por conexión: alto, porque en un evento presencial muchas personas se registran con la misma red (código QR).
_MAX_HORA_CONEXION, _MAX_DIA = 60, 1000
_ROBOT = re.compile(r"bot|crawl|spider|preview|whatsapp|facebookexternalhit|curl|python|monitor|uptime", re.I)


def asegurar_indices() -> None:
    for col, claves, unico in ((paginas_col, [("slug", 1)], True), (registros_col, [("slug", 1), ("email", 1)], True),
                               (registros_col, [("publico_id", 1)], False)):
        try:
            col.create_index(claves, unique=unico)
        except Exception as e:  # noqa: BLE001
            print(f"[registro] Aviso: índice {col.name}.{claves}: {e}")


def pagina(slug: str) -> dict | None:
    """La página activa con ese slug («» = la general)."""
    slug = slug or GENERAL
    doc = paginas_col.find_one({"slug": slug}) or (dict(_INICIAL) if slug == GENERAL else None)
    return doc if doc and (doc.get("activa") or slug == GENERAL) else None


def ruta(doc: dict) -> str:
    return "/registro" + ("" if doc["slug"] == GENERAL else f"/{doc['slug']}")


def evento_de(doc: dict) -> dict | None:
    ev = eventos.por_id(doc["evento_id"]) if doc.get("evento_id") else None
    return ev if ev and eventos.publicable(ev) else None


def contar_visita(doc: dict, request: Request) -> None:
    """Visitas de personas: sin robots, sin vistas previas de WhatsApp y sin el equipo."""
    if request.session.get("user_email") or _ROBOT.search(request.headers.get("user-agent", "bot")):
        return
    paginas_col.update_one({"slug": doc["slug"]}, {"$inc": {"visitas": 1},
                                                   "$setOnInsert": {k: v for k, v in _INICIAL.items() if k != "visitas"}},
                           upsert=doc["slug"] == GENERAL)


def origen_valido(valor) -> str:
    v = str(valor or "").strip().lower()
    return v if re.fullmatch(r"[a-z0-9_-]{1,30}", v) else ""


def registrar(doc: dict, datos: dict, request: Request) -> dict:
    """Valida y guarda. Devuelve {errores: {campo: texto}} o {}."""
    if str(datos.get("web") or "").strip():     # campo trampa: una persona no lo ve
        return {}
    email = str(datos.get("email") or "").strip().lower()[:120]
    nombre, apellido = web_publica.dato_persona(datos.get("nombre"), 80), web_publica.dato_persona(datos.get("apellido"), 80)
    celular = re.sub(r"[^0-9+ ]", "", str(datos.get("celular") or ""))[:20].strip()
    errores = {}
    if not re.search(r"[^\W\d_]{2}", nombre):
        errores["nombre"] = "Escribe tu nombre."
    if not re.search(r"[^\W\d_]{2}", apellido):
        errores["apellido"] = "Escribe tu apellido."
    if not web_publica.email_valido(email):
        errores["email"] = "Revisa tu correo: parece incompleto."
    if not 9 <= len(re.sub(r"\D", "", celular)) <= 15:
        errores["celular"] = "Escribe tu celular completo (9 dígitos)."
    if datos.get("acepta") is not True:
        errores["acepta"] = "Marca la casilla para autorizarnos a escribirte."
    if errores:
        return {"errores": errores}
    if not (cuentas.permitido(f"registro:{seguridad.ip_cliente(request)}", _MAX_HORA_CONEXION, 3600)
            and cuentas.permitido("registro:dia", _MAX_DIA, 86400)):
        raise HTTPException(429, "Recibimos muchos registros seguidos. Inténtalo de nuevo en un rato.")
    etiqueta = doc.get("etiqueta") or _INICIAL["etiqueta"]
    pid = web_publica._ficha_publico(email, {"nombre": nombre, "apellido": apellido, "celular": celular}, etiqueta,
                                     f"Página de registro: {doc['titulo']}"[:200])
    ahora = datetime.now(timezone.utc)
    db.publico.update_one({"_id": ObjectId(pid)}, {"$set": {"sin_avisos": False, "consentimiento_boletin": {
        "fecha": ahora, "texto": CONSENTIMIENTO, "origen": f"registro:{doc['slug']}"}}})
    try:
        registros_col.update_one({"slug": doc["slug"], "email": email}, {
            "$setOnInsert": {"fecha": ahora, "origen": origen_valido(datos.get("de"))},
            "$set": {"publico_id": pid, "ultima_vez": ahora}}, upsert=True)
    except DuplicateKeyError:
        pass   # doble clic: ya quedó registrado
    return {}


# ── Panel: Sitio web → Páginas de registro ────────────────────────────────────

def _volver(**q) -> RedirectResponse:
    return RedirectResponse("/sitio/registro" + ("?" + urlencode(q) if q else ""), status_code=303)


def _enlace(doc: dict, canal: str = "") -> str:
    base = (config.cargar().get("url_base") or "").rstrip("/")
    return base + ruta(doc) + (f"?de={canal}" if canal else "")


def _limpio(form, slug_actual: str) -> dict:
    t = lambda k, n: re.sub(r"\s+", " ", str(form.get(k) or "")).strip()[:n]  # noqa: E731
    titulo = t("titulo", 140)
    if not titulo:
        raise ValueError("Falta el título de la página.")
    slug = slug_actual or eventos.slug(t("slug", 60) or titulo)[:60].strip("-")
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", slug) or slug == "listo" or (slug == GENERAL and slug_actual != GENERAL):
        raise ValueError("La dirección solo lleva letras, números y guiones, y no puede ser «general» ni «listo».")
    regalo = t("regalo_url", 1000)
    if regalo and not re.fullmatch(r"/web(/[A-Za-z0-9_-]+)*", regalo) and not config.url_segura(regalo).startswith("http"):
        raise ValueError("El enlace que se entrega debe empezar con https:// (o con /web).")
    if regalo and not t("regalo_texto", 80):
        raise ValueError("Escribe el texto del botón que se entrega al registrarse.")
    evento = t("evento_id", 24)
    if evento and not (config.id_valido(evento) and eventos.por_id(evento)):
        raise ValueError("Elige el evento de la lista.")
    return {"slug": slug, "titulo": titulo, "texto": t("texto", 400),
            "beneficios": [b for b in (re.sub(r"\s+", " ", str(x)).strip()[:160] for x in form.getlist("beneficio")) if b][:8],
            "boton": t("boton", 40) or _INICIAL["boton"], "gracias": t("gracias", 300) or _INICIAL["gracias"],
            "regalo_texto": t("regalo_texto", 80), "regalo_url": regalo, "evento_id": evento,
            "etiqueta": t("etiqueta", 60) or f"Registro: {titulo}"[:60], "activa": slug == GENERAL or form.get("activa") == "1"}


@router.get("/sitio/registro")
def panel(request: Request):
    from webapp.sitio.panel import _pintar
    filas = list(paginas_col.find({}).sort("created_at", -1))
    general = next((f for f in filas if f["slug"] == GENERAL), dict(_INICIAL))
    filas = [general] + [f for f in filas if f["slug"] != GENERAL]
    cuentas_por: dict = {}
    for g in registros_col.aggregate([{"$group": {"_id": {"s": "$slug", "o": "$origen"}, "n": {"$sum": 1}, "u": {"$max": "$fecha"}}}]):
        c = cuentas_por.setdefault(g["_id"]["s"], {"n": 0, "ultimo": None, "canales": []})
        c["n"] += g["n"]
        c["ultimo"] = max(filter(None, (c["ultimo"], g["u"])), default=None)
        c["canales"].append((dict(CANALES).get(g["_id"].get("o"), g["_id"].get("o") or "Directo"), g["n"]))
    for f in filas:
        c = cuentas_por.get(f["slug"], {})
        n, visitas = c.get("n", 0), f.get("visitas") or 0
        f.update(_id=str(f.get("_id") or ""), registros=n, ultimo=c.get("ultimo"), canales=sorted(c.get("canales", []), key=lambda x: -x[1]),
                 conversion=min(100, round(n * 100 / visitas)) if visitas else None, enlace=_enlace(f),
                 enlaces=[{"canal": k, "nombre": nombre, "url": _enlace(f, k)} for k, nombre in CANALES if k != "qr"])
    eventos_ = [{"_id": str(e["_id"]), "titulo": e.get("titulo", ""), "fecha": e.get("fecha", "")} for e in db.eventos_ipidet.find(
        {"estado": {"$ne": "cancelado"}}, {"titulo": 1, "fecha": 1}).sort("fecha", -1).limit(40)]
    return _pintar(request, "sitio_registro.html", filas=filas, eventos=eventos_, nueva={**_INICIAL, **{
        k: "" for k in ("slug", "titulo", "texto", "etiqueta", "gracias")}, "beneficios": []}, publicada=config.publicada())


@router.post("/sitio/registro/guardar")
async def guardar(request: Request):
    from webapp.sitio.panel import _solo_admin
    _solo_admin(request)
    form = await request.form()
    actual = str(form.get("slug_actual") or "")
    try:
        datos = _limpio(form, actual)
    except ValueError as e:
        return _volver(error=str(e))
    ahora = datetime.now(timezone.utc)
    if actual:
        paginas_col.update_one({"slug": actual}, {"$set": {**datos, "updated_at": ahora}, "$setOnInsert": {"visitas": 0, "created_at": ahora}},
                               upsert=actual == GENERAL)
    else:
        try:
            paginas_col.insert_one({**datos, "visitas": 0, "created_at": ahora, "updated_at": ahora})
        except DuplicateKeyError:
            return _volver(error=f"Ya existe una página con la dirección «{datos['slug']}».")
    return _volver(ok="Página guardada.")


@router.get("/sitio/registro/{slug}/qr.png")
def qr(slug: str):
    doc = paginas_col.find_one({"slug": slug}) or (_INICIAL if slug == GENERAL else None)
    if not doc:
        raise HTTPException(404)
    import qrcode
    salida = io.BytesIO()
    qrcode.make(_enlace(doc, "qr"), box_size=12, border=3).save(salida, format="PNG")
    return Response(salida.getvalue(), media_type="image/png",
                    headers={"Content-Disposition": f'attachment; filename="qr-registro-{slug}.png"'})


@router.post("/sitio/registro/{slug}/invitar")
def invitar(request: Request, slug: str):
    """Abre Comunicaciones (Público) con una invitación ya redactada. No envía nada: el envío lo revisa y aprueba el equipo."""
    from webapp import auth, db as pdb
    if not auth.nivel(request.session.get("user_email", ""), "comunicaciones"):
        return _volver(error="Para invitar por correo necesitas acceso a Comunicaciones.")
    doc = paginas_col.find_one({"slug": slug}) or (dict(_INICIAL) if slug == GENERAL else None)
    if not doc:
        raise HTTPException(404)
    from html import escape as h
    url = h(_enlace(doc, "correo"), quote=True)
    beneficios = "".join(f"<li>{h(b)}</li>" for b in doc.get("beneficios") or [])
    cuerpo = (f"<p>Hola:</p><p>{h(doc.get('texto') or doc['titulo'])}</p>" + (f"<ul>{beneficios}</ul>" if beneficios else "")
              + f'<p>Toma menos de un minuto: <a href="{url}"><strong>{h(doc["boton"])}</strong></a></p><p>Saludos,<br>IPIDET</p>')
    nombre = f"Invitación a registrarse: {doc['titulo']}"[:120]
    previa = pdb.plantillas_col.find_one({"origen": f"registro:{slug}"}, {"key": 1})
    if previa:   # la que el equipo ya editó se respeta
        key = previa["key"]
        pdb.plantillas_col.update_one({"_id": previa["_id"]}, {"$set": {"activa": True}})
    else:
        pdb.create_plantilla(nombre, doc["titulo"], cuerpo, "publico")
        nueva = pdb.plantillas_col.find_one_and_update({"nombre": nombre, "origen": {"$exists": False}}, {"$set": {"origen": f"registro:{slug}"}},
                                                       sort=[("created_at", -1)])
        key = nueva["key"]
    return RedirectResponse(f"/comunicaciones?modo=publico&plantilla={quote(key)}", status_code=303)
