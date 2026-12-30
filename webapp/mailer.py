"""
Envío de correos transaccionales vía Brevo.
- Si BREVO_API_KEY está configurada: usa HTTP API v3 (funciona en cualquier servidor)
- Si no: fallback a SMTP (requiere puerto 587 abierto y IP autorizada)
"""
import base64 as _b64
import re as _re
import smtplib
import asyncio
import json as _json
import urllib.request
import urllib.error
import os as _os
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from functools import partial
from config import catalogos
from config.settings import (
    BREVO_SMTP_HOST, BREVO_SMTP_PORT,
    BREVO_SMTP_USER, BREVO_SMTP_PASSWORD,
    BREVO_FROM_EMAIL, BREVO_FROM_NAME,
    BREVO_API_KEY,
    GMAIL_ADDRESS, GMAIL_APP_PASSWORD,
    PORTAL_API_BASE,
)

# Logo de los correos (2026-12-20): Brevo NO admite imágenes incrustadas (CID): el «cid:» llegaba como imagen
# rota. Ahora el <img> apunta a la dirección pública de la plataforma (/org/logo, sin sesión). El CID queda solo
# como respaldo si no hay una dirección https (pruebas locales).
def _load_logo() -> tuple[str, str]:
    """Returns (data_b64, path_found). Empty strings if file not found."""
    candidates = [
        _os.path.join(_os.path.dirname(__file__), "static", "logo.png"),
        _os.path.join(_os.path.dirname(__file__), "..", "webapp", "static", "logo.png"),
    ]
    for path in candidates:
        if _os.path.isfile(path):
            with open(path, "rb") as f:
                return _b64.b64encode(f.read()).decode(), path
    return "", ""

_LOGO_B64, _ = _load_logo()

# Ready-made attachment dict — include in every send that uses _base_html
LOGO_INLINE_ATT: dict = {
    "filename":   "logo_ipidet.png",
    "data_b64":   _LOGO_B64,
    "mime":       "image/png",
    "content_id": "ipidet-logo",
} if _LOGO_B64 else {}


def _url_publica() -> str:
    base = (_os.getenv("RENDER_EXTERNAL_URL") or PORTAL_API_BASE or "").rstrip("/")
    return base if base.startswith("https://") else ""


def logo_src() -> str:
    """Dirección del logo para el <img> de los correos: la pública de la plataforma (sale el logo cargado en la
    sección IPIDET o, si no hay, static/logo.png). Sin dirección https, el adjunto incrustado de respaldo."""
    base = _url_publica()
    return f"{base}/org/logo" if base else "cid:ipidet-logo"


_FIRMAS_IMAGEN = ((b"\x89PNG\r\n\x1a\n", "image/png", "png"), (b"\xff\xd8\xff", "image/jpeg", "jpg"),
                  (b"GIF87a", "image/gif", "gif"), (b"GIF89a", "image/gif", "gif"))
_URLS_IMAGEN: dict[str, str] = {}   # huella → dirección pública (no consultar la base por cada destinatario)


def url_imagen(datos: bytes) -> str:
    """Dirección pública de una imagen pegada en el texto de un correo (Brevo no admite CID). Se guarda una vez por
    contenido en `correos_archivos` (correo_id «comunicaciones») y se sirve en /correo-img/<token>. Solo PNG, JPG,
    GIF o WEBP verificados por sus bytes (R13). "" si no se puede (sin dirección https o no es imagen)."""
    base = _url_publica()
    if not base or not datos:
        return ""
    tipo = next(((m, e) for firma, m, e in _FIRMAS_IMAGEN if datos.startswith(firma)), None)
    if not tipo and datos[:4] == b"RIFF" and datos[8:12] == b"WEBP":
        tipo = ("image/webp", "webp")
    if not tipo:
        return ""
    import hashlib
    import secrets
    from datetime import datetime, timezone
    huella = hashlib.sha256(datos).hexdigest()
    if huella in _URLS_IMAGEN:
        return _URLS_IMAGEN[huella]
    from webapp import agente_db
    doc = agente_db.archivos_col.find_one({"huella": huella, "tipo": "imagen", "correo_id": "comunicaciones"},
                                          {"token": 1})
    token = doc["token"] if doc else secrets.token_urlsafe(24)
    url = f"{base}/correo-img/{token}.{tipo[1]}"
    if not doc:
        agente_db.archivos_col.insert_one({
            "correo_id": "comunicaciones", "tipo": "imagen", "nombre": f"imagen.{tipo[1]}", "mime": tipo[0],
            "tamano": len(datos), "datos": datos, "token": token, "huella": huella, "url": url,
            "created_at": datetime.now(timezone.utc)})
    _URLS_IMAGEN[huella] = url
    return url


def imagenes_en_texto(html: str, imagenes: list) -> tuple[str, list]:
    """Cambia las imágenes pegadas en el texto (src="data:…" data-inline-id="ID") por su dirección pública.
    Devuelve (html, adjuntos incrustados de respaldo): vacío salvo sin dirección https (pruebas locales)."""
    respaldo = []
    for img in imagenes or []:
        cid = img.get("id", "")
        if not cid:
            continue
        patron = r'src="(?:data:[^"]*|cid:' + _re.escape(cid) + r')"(\s+data-inline-id="' + _re.escape(cid) + r'")'
        try:
            datos = _b64.b64decode(img.get("data_b64") or "")
        except Exception:
            datos = b""
        url = url_imagen(datos)
        if url:
            html = _re.sub(patron, lambda m: f'src="{url}"{m.group(1)}', html)
            continue
        html = _re.sub(patron, lambda m: f'src="cid:{cid}"{m.group(1)}', html)
        respaldo.append({"filename": img.get("filename", f"{cid}.png"), "data_b64": img.get("data_b64", ""),
                         "mime": img.get("mime", "image/png"), "content_id": cid})
    return html, respaldo


def logo_inline_att() -> dict:
    """Adjunto incrustado del logo: solo hace falta si no hay dirección pública (ver logo_src). Con ella, vacío:
    así no llega un «logo_ipidet.png» suelto como adjunto."""
    if _url_publica():
        return {}
    try:
        from config import catalogos
        cargado = catalogos.get_imagen_org("logo")
    except Exception:
        cargado = None
    if cargado:
        ext = "jpg" if "jpeg" in cargado[1] else "png"
        return {"filename": f"logo_ipidet.{ext}", "data_b64": _b64.b64encode(cargado[0]).decode(),
                "mime": cargado[1], "content_id": "ipidet-logo"}
    return LOGO_INLINE_ATT


def _send_sync(
    to: str | list[str],
    subject: str,
    html_body: str,
    attachments: list[dict] | None = None,
    reply_to: str | None = None,
    cc: list[str] | None = None,
):
    """
    Envía un email via Brevo SMTP (blocking).
    attachments: [{"filename": "...", "data": bytes, "mime": "application/pdf"}]
    """
    recipients = [to] if isinstance(to, str) else to
    cc_list = list(cc) if cc else []

    msg = MIMEMultipart("mixed")
    msg["From"]    = f"{BREVO_FROM_NAME} <{BREVO_FROM_EMAIL}>"
    msg["To"]      = ", ".join(recipients)
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)

    msg.attach(MIMEText(html_body, "html", "utf-8"))

    for att in (attachments or []):
        part = MIMEBase(*att.get("mime", "application/octet-stream").split("/", 1))
        part.set_payload(att["data"])
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment",
                        filename=att["filename"])
        msg.attach(part)

    # Preferir Brevo; caer en Gmail si Brevo no está configurado
    if BREVO_SMTP_USER and BREVO_SMTP_PASSWORD:
        _host, _port = BREVO_SMTP_HOST, BREVO_SMTP_PORT
        _user, _pass = BREVO_SMTP_USER, BREVO_SMTP_PASSWORD
        envelope_from = BREVO_FROM_EMAIL
        _via = "brevo"
    elif GMAIL_ADDRESS and GMAIL_APP_PASSWORD:
        _host, _port = "smtp.gmail.com", 587
        _user, _pass = GMAIL_ADDRESS, GMAIL_APP_PASSWORD
        envelope_from = GMAIL_ADDRESS
        _via = "gmail"
    else:
        raise RuntimeError("No hay credenciales SMTP configuradas (BREVO_SMTP_USER/PASSWORD o GMAIL)")

    with smtplib.SMTP(_host, _port, timeout=20) as server:
        server.ehlo()
        server.starttls()
        server.login(_user, _pass)
        server.sendmail(envelope_from, recipients + cc_list, msg.as_bytes())


def _send_api(to: str | list[str], subject: str, html_body: str,
              attachments: list[dict] | None = None, reply_to: str | None = None,
              cc: list[str] | None = None):
    """Envía un email via Brevo HTTP API v3."""
    payload: dict = {
        "sender":      {"name": BREVO_FROM_NAME, "email": BREVO_FROM_EMAIL},
        "to":          [{"email": to}] if isinstance(to, str) else [{"email": e} for e in to],
        "subject":     subject,
        "htmlContent": html_body,
    }
    if reply_to:
        payload["replyTo"] = {"email": reply_to}
    if cc:
        payload["cc"] = [{"email": e} for e in cc]
    att_brevo = []
    for a in (attachments or []):
        raw = a.get("data") or b""
        item = {
            "name":    a["filename"],
            "content": _b64.b64encode(raw).decode() if isinstance(raw, (bytes, bytearray)) else a.get("data_b64", ""),
        }
        if a.get("content_id"):
            item["contentId"] = a["content_id"]
        att_brevo.append(item)
    if att_brevo:
        payload["attachment"] = att_brevo
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=_json.dumps(payload).encode("utf-8"),
        headers={"api-key": BREVO_API_KEY, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Brevo {exc.code}: {body}") from exc


async def send_email(
    to: str | list[str],
    subject: str,
    html_body: str,
    attachments: list[dict] | None = None,
    reply_to: str | None = None,
    cc: list[str] | None = None,
    copia_asistente: bool = True,
):
    """Envía vía Brevo API (si BREVO_API_KEY configurada) o SMTP como fallback.
    Si el destinatario es un socio que pidió copia a su asistente, va en CC (webapp/asistentes.py). `copia_asistente=False`:
    un código de ingreso, una prueba o un envío cuyas copias ya eligió el equipo en pantalla."""
    loop = asyncio.get_running_loop()
    if copia_asistente:
        from webapp import asistentes
        cc = await loop.run_in_executor(None, asistentes.sumar_copias, to, cc)
    if BREVO_API_KEY:
            await loop.run_in_executor(
            None, partial(_send_api, to, subject, html_body, attachments, reply_to, cc)
        )
    else:
        await loop.run_in_executor(
            None, partial(_send_sync, to, subject, html_body, attachments, reply_to, cc)
        )


_HAS_HTML = _re.compile(r'<[a-zA-Z/!]')


def _render_body(cuerpo: str) -> str:
    """Plain text → \n a <br>. Si hay etiquetas HTML, pasa el cuerpo directo."""
    if _HAS_HTML.search(cuerpo):
        return cuerpo
    return cuerpo.replace("\n", "<br>")


def _send_bulk_sync(mensajes: list[dict], attachments: list[dict] | None = None) -> tuple[int, int, list[str], list[dict]]:
    """
    Envía múltiples emails en una sola sesión SMTP.
    mensajes: [{"to": str, "nombre": str, "subject": str, "html_body": str}]
    Devuelve (enviados, fallidos, errores[], fallidos_detalle[]).
    """
    enviados, fallidos, errores, fallidos_detalle = 0, 0, [], []
    try:
        server = smtplib.SMTP(BREVO_SMTP_HOST, BREVO_SMTP_PORT, timeout=30)
        server.ehlo()
        server.starttls()
        server.login(BREVO_SMTP_USER, BREVO_SMTP_PASSWORD)
    except Exception as exc:
        err = str(exc)
        return 0, len(mensajes), [err], [
            {"email": m["to"], "nombre": m.get("nombre", ""), "error": err}
            for m in mensajes
        ]

    # Decodificar adjuntos una sola vez para toda la sesión SMTP
    att_bytes = []
    for a in (attachments or []):
        try:
            data = _b64.b64decode(a["data_b64"]) if "data_b64" in a else a.get("data", b"")
            att_bytes.append({"filename": a["filename"], "data": data,
                               "mime": a.get("mime", "application/octet-stream")})
        except Exception:
            pass

    try:
        for m in mensajes:
            try:
                msg = MIMEMultipart("mixed")
                msg["From"]    = f"{BREVO_FROM_NAME} <{BREVO_FROM_EMAIL}>"
                msg["To"]      = m["to"]
                msg["Subject"] = m["subject"]
                if m.get("cc"):
                    msg["Cc"] = ", ".join(m["cc"])
                msg.attach(MIMEText(m["html_body"], "html", "utf-8"))
                for att in att_bytes:
                    mime_type, mime_subtype = att["mime"].split("/", 1)
                    part = MIMEBase(mime_type, mime_subtype)
                    part.set_payload(att["data"])
                    encoders.encode_base64(part)
                    part.add_header("Content-Disposition", "attachment", filename=att["filename"])
                    msg.attach(part)
                server.sendmail(BREVO_FROM_EMAIL, [m["to"], *(m.get("cc") or [])], msg.as_bytes())
                enviados += 1
            except Exception as exc:
                fallidos += 1
                err = str(exc)
                if err not in errores:
                    errores.append(err)
                fallidos_detalle.append({"email": m["to"], "nombre": m.get("nombre", ""), "error": err})
    finally:
        try:
            server.quit()
        except Exception:
            pass

    return enviados, fallidos, errores, fallidos_detalle


def _send_bulk_api(mensajes: list[dict], attachments: list[dict] | None = None) -> tuple[int, int, list[str], list[dict]]:
    """Usa Brevo HTTP API v3 — funciona en Render y cualquier servidor (puerto 443)."""
    enviados, fallidos, errores, fallidos_detalle = 0, 0, [], []

    # Preparar adjuntos en formato Brevo (base64 ya listo)
    att_brevo = []
    for a in (attachments or []):
        item = {"name": a["filename"], "content": a.get("data_b64", "")}
        if a.get("content_id"):
            item["contentId"] = a["content_id"]
        att_brevo.append(item)

    for m in mensajes:
        body: dict = {
            "sender":      {"name": BREVO_FROM_NAME, "email": BREVO_FROM_EMAIL},
            "to":          [{"email": m["to"]}],
            "subject":     m["subject"],
            "htmlContent": m["html_body"],
        }
        if m.get("cc"):
            body["cc"] = [{"email": e} for e in m["cc"]]
        if att_brevo:
            body["attachment"] = att_brevo
        payload = _json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={
                "api-key":      BREVO_API_KEY,
                "Content-Type": "application/json",
                "Accept":       "application/json",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=30)
            enviados += 1
        except urllib.error.HTTPError as exc:
            fallidos += 1
            body = exc.read().decode("utf-8", errors="replace")
            err = f"HTTP {exc.code}: {body[:200]}"
            if err not in errores:
                errores.append(err)
            fallidos_detalle.append({"email": m["to"], "nombre": m.get("nombre", ""), "error": err})
        except Exception as exc:
            fallidos += 1
            err = str(exc)
            if err not in errores:
                errores.append(err)
            fallidos_detalle.append({"email": m["to"], "nombre": m.get("nombre", ""), "error": err})
    return enviados, fallidos, errores, fallidos_detalle


async def send_bulk(mensajes: list[dict],
                    attachments: list[dict] | None = None) -> tuple[int, int, list[str], list[dict]]:
    """
    Usa HTTP API si BREVO_API_KEY está configurada; si no, SMTP.
    attachments: [{"filename": str, "data_b64": str, "mime": str}]  — mismo adjunto para todos.
    """
    loop = asyncio.get_running_loop()
    from webapp import asistentes
    copias = await loop.run_in_executor(None, asistentes.copias_de, [m["to"] for m in mensajes])
    if copias:
        mensajes = [{**m, "cc": asistentes.sumar_copias(m["to"], m.get("cc"), copias)} for m in mensajes]
    if BREVO_API_KEY:
        return await loop.run_in_executor(None, partial(_send_bulk_api, mensajes, attachments))
    return await loop.run_in_executor(None, partial(_send_bulk_sync, mensajes, attachments))


# ── Plantillas ────────────────────────────────────────────────────────────────

def _base_html(contenido: str, disclaimer: bool = True) -> str:
    return f"""
<!DOCTYPE html>
<html lang="es">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f8fafc;font-family:Arial,sans-serif">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#f8fafc;padding:32px 16px">
    <tr><td align="center">
      <table width="600" cellpadding="0" cellspacing="0" style="background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0">
        <!-- Barra de color superior -->
        <tr><td style="background:#1e3a5f;height:6px;font-size:0;line-height:0">&nbsp;</td></tr>
        <!-- Header con logo -->
        <tr><td style="background:#ffffff;padding:20px 32px;border-bottom:1px solid #e2e8f0">
          <img src="{logo_src()}" alt="IPIDET" height="38"
               style="display:block;border:0;outline:none;max-width:200px">
        </td></tr>
        <!-- Body -->
        <tr><td style="padding:32px">
          {contenido}
        </td></tr>
        <!-- Footer -->
        <tr><td style="background:#f1f5f9;padding:16px 32px;border-top:1px solid #e2e8f0">
          <p style="margin:0;font-size:11px;color:#94a3b8;text-align:center">
            IPIDET · {catalogos.get_organizacion()["email"]}
          </p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


def _lista_y(items: list[str]) -> str:
    items = [i for i in items if i]
    if not items:      # comprobante sin ningún asociado (pago de ingreso, entrada a un evento…)
        return ""
    return items[0] if len(items) <= 1 else ", ".join(items[:-1]) + " y " + items[-1]


def _cuotas_pagadas(socios_info: list) -> str:
    """«la cuota de ingreso y la cuota de asociado 2027», según lo que cobra el comprobante."""
    periodos = sorted({p for s in socios_info for p in s.get("periodos") or []})
    if len({bool(s.get("paga_ingreso")) for s in socios_info}) > 1:   # unos pagan ingreso y otros no: lo dice el detalle
        return "las cuotas detalladas abajo"
    partes = ["la cuota de ingreso"] if any(s.get("paga_ingreso") for s in socios_info) else []
    if periodos:
        partes.append(("las cuotas" if len(periodos) > 1 else "la cuota") + " de asociado " + _lista_y(periodos))
    return " y ".join(partes) or "la cuota de asociado"


def asunto_comprobante(comp: dict, socios_info: list) -> str:
    """«Factura N° F001-00012 — Cuota 2026 de Juan Pérez — IPIDET»: el asunto dice a quién corresponde."""
    tipo_label = {"boleta": "Boleta de Venta", "factura": "Factura", "recibo": "Recibo"}.get(
        comp.get("tipo", ""), (comp.get("tipo") or "Comprobante").capitalize())
    base = f"{tipo_label} N° {comp.get('numero', '')}"
    periodos = sorted({p for s in socios_info for p in s.get("periodos") or []})
    cuota = (("Cuotas " if len(periodos) > 1 else "Cuota ") + _lista_y(periodos)) if periodos else "Cuota"
    if socios_info and all(s.get("paga_ingreso") for s in socios_info):
        cuota = "Ingreso" + (f" y {cuota[0].lower()}{cuota[1:]}" if periodos else "")
    if len(socios_info) == 1:
        return f"{base} — {cuota} de {socios_info[0].get('nombre_corto') or socios_info[0].get('nombre', '')} — IPIDET"
    if len(socios_info) > 1:
        return f"{base} — {cuota} de {len(socios_info)} asociados — IPIDET"
    return f"{base} — IPIDET"


def tpl_comprobante_pago(comp: dict, socios_info: list) -> str:
    """Correo de un comprobante (al emitirlo o al reenviarlo). Siempre dice a qué asociado corresponde: si paga
    una empresa, saluda al asociado, dice que su empresa pagó su cuota y lista a cada asociado con su concepto
    (pedido del usuario, 2026-12-23). `socios_info` = `db.get_comprobante_email_info(...)["socios_info"]`."""
    from html import escape as _e   # el comprador puede venir de un formulario público
    numero     = _e(str(comp.get("numero", "")))
    tipo       = comp.get("tipo", "boleta")
    tipo_label = {"boleta": "Boleta de Venta", "factura": "Factura",
                  "recibo": "Recibo por Honorarios"}.get(tipo, tipo.capitalize())
    art = "la" if tipo in ("boleta", "factura") else "el"
    fecha      = comp.get("fecha_emision", "")
    if len(fecha) >= 10:
        fecha = f"{fecha[8:10]}/{fecha[5:7]}/{fecha[:4]}"
    monto      = float(comp.get("monto_total") or 0)
    empresa    = _e(comp.get("empresa") or "")
    has_xml    = bool(comp.get("xml_raw"))
    socios     = list(socios_info or [])
    por_mid    = {s.get("member_id") or s.get("postulante_id"): s for s in socios}
    cuota_txt  = _cuotas_pagadas(socios)

    def _con_numero(s: dict) -> str:   # quien aún no es socio no tiene N.º
        return _e(s.get("nombre_completo") or s.get("nombre", "")) + (f' · {_e(s["member_id"])}' if s.get("member_id") else "")
    le = "Les" if len(socios) > 1 else "Le"
    nombres    = _lista_y([f"<strong>{_e(s.get('nombre_completo') or s.get('nombre', ''))}</strong>" for s in socios])

    from webapp import forma_pago as _fp
    _cuotas = _fp.cuotas_de(comp) if comp.get("tipo") in ("factura", "boleta") else []
    _pendientes = [c for c in _cuotas if c.get("estado") != "pagado"]
    al_credito_pendiente = bool(_cuotas and _pendientes)

    # Saludo: siempre a la persona; si no hay asociado, a la empresa o al comprador
    if len(socios) == 1:
        saludo = _e(socios[0].get("saludo") or f"Estimado(a) {socios[0].get('nombre', '')}")
    elif len(socios) > 1:
        saludo = "Estimados asociados"
    elif empresa:
        saludo = f"Estimados señores de {empresa}"
    else:
        saludo = "Estimado(a) " + (_e(comp.get("destinatario_nombre") or "") or "cliente")

    # Qué pasó, en una frase que nombra al asociado y a quien paga
    if empresa and socios:
        if al_credito_pendiente:
            intro = (f"{le} informamos que se emitió {art} {tipo_label.lower()} N° {numero} a nombre de <strong>{empresa}</strong> "
                     f"por {cuota_txt} de {nombres}. La empresa la pagará al crédito, según las cuotas indicadas abajo.")
        else:
            intro = (f"{le} confirmamos que <strong>{empresa}</strong> pagó {cuota_txt} de {nombres}. "
                     f"Adjuntamos {art} {tipo_label.lower()} N° {numero}, emitida a nombre de la empresa.")
    elif socios:
        cuota_socio = cuota_txt.replace("las cuotas", "sus cuotas").replace("la cuota", "su cuota")
        if al_credito_pendiente:
            intro = f"Le enviamos {art} {tipo_label.lower()} N° {numero} por {cuota_socio}. El detalle de las cuotas por pagar está más abajo."
        elif len(socios) == 1:
            intro = f"Confirmamos que recibimos el pago de {cuota_socio} y le enviamos {art} {tipo_label.lower()} correspondiente."
        else:
            intro = f"Confirmamos que recibimos el pago de {cuota_txt} de {nombres} y emitimos {art} {tipo_label.lower()} correspondiente."
    else:
        intro = ("Le enviamos el comprobante correspondiente. El detalle de las cuotas por pagar está más abajo."
                 if al_credito_pendiente else
                 "Nos complace confirmar que hemos recibido su pago y hemos emitido el comprobante correspondiente.")

    # Detalle: cada línea con el asociado al que corresponde
    items = comp.get("items") or []
    if not items:
        items = [{"producto_nombre": comp.get("producto_nombre") or comp.get("concepto") or "Cuota", "monto": monto}]
    filas = []
    for i, it in enumerate(items):
        s = por_mid.get(it.get("member_id") or it.get("postulante_id") or "-")
        quien = ""
        if s:
            quien = (f'<br><span style="color:#475569;font-size:12px">Asociado: {_con_numero(s)}</span>')
        elif it.get("member_id"):
            quien = f'<br><span style="color:#94a3b8;font-size:11px">{_e(str(it["member_id"]))}</span>'
        filas.append(
            f'<tr style="background:{"#f8fafc" if i % 2 else "#ffffff"}">'
            f'<td style="padding:8px 12px;font-size:13px;color:#1e293b">'
            f'{_e(str(it.get("producto_nombre") or it.get("codigo_sunat") or "—"))}{quien}</td>'
            f'<td style="padding:8px 12px;font-size:13px;color:#1e293b;text-align:right;vertical-align:top">'
            f'S/ {float(it.get("monto") or 0):,.2f}</td></tr>')
    items_rows = "".join(filas)
    from webapp import tributos as _trib
    impuestos = _trib.resumen(comp)
    if impuestos["igv"]:
        for rotulo, valor in (("Valor de venta", impuestos["valor_venta"]), ("IGV", impuestos["igv"])):
            items_rows += (f'<tr><td style="padding:6px 12px;font-size:12px;color:#64748b;text-align:right">{rotulo}</td>'
                           f'<td style="padding:6px 12px;font-size:12px;color:#64748b;text-align:right">S/ {valor:,.2f}</td></tr>')
    if _cuotas:
        items_rows += ('<tr><td colspan="2" style="padding:10px 12px 4px;font-size:12px;color:#1e293b;font-weight:600">'
                       f'Pago al crédito · pendiente S/ {_fp.pendiente(comp):,.2f}</td></tr>')
        for _c in _cuotas:
            _v = str(_c.get("fecha_venc") or "")
            _v = f"{_v[8:10]}/{_v[5:7]}/{_v[:4]}" if len(_v) == 10 else _e(_v)
            estado_c = "pagada" if _c.get("estado") == "pagado" else f"vence {_v}"
            items_rows += (f'<tr><td style="padding:4px 12px;font-size:12px;color:#64748b">Cuota {_c["numero"]} · {estado_c}</td>'
                           f'<td style="padding:4px 12px;font-size:12px;color:#64748b;text-align:right">S/ {float(_c["monto"]):,.2f}</td></tr>')

    # Datos del comprobante: a nombre de quién, forma, fecha y método de pago
    try:
        _fecha_pago, _medio = _fp.fecha_y_medio(comp)
    except Exception:   # noqa: BLE001 — un dato que falta no impide enviar el comprobante
        _fecha_pago, _medio = comp.get("fecha_pago") or "", comp.get("medio_pago") or ""
    medio_pago = _e(str(_medio or "").strip())
    _f = str(_fecha_pago or "")[:10]
    fecha_pago_txt = f"{_f[8:10]}/{_f[5:7]}/{_f[:4]}" if len(_f) == 10 else ""
    _fila = ('<tr style="background:{bg}"><td style="padding:7px 12px;font-size:13px;color:#64748b;font-weight:600;width:40%">{}</td>'
             '<td style="padding:7px 12px;font-size:13px;color:#1e293b">{}</td></tr>')
    datos = [("Comprobante", f"{tipo_label} · <span style=\"font-family:monospace;font-weight:700\">{numero}</span>"),
             ("Fecha de emisión", fecha)]
    if empresa:
        ruc = _e(str(comp.get("ruc_empresa") or ""))
        datos.append(("Emitido a", empresa + (f" · RUC {ruc}" if ruc else "")))
    elif comp.get("destinatario_nombre"):     # el nombre con que salió en SUNAT
        datos.append(("Emitido a", _e(comp["destinatario_nombre"])))
    elif socios:
        datos.append(("Emitido a", _e(socios[0].get("nombre_completo") or socios[0].get("nombre", ""))))
    if socios:
        datos.append(("Asociado" if len(socios) == 1 else "Asociados",
                      "<br>".join(_con_numero(s) for s in socios)))
    if comp.get("tipo") in ("factura", "boleta"):
        datos.append(("Forma de pago", "Crédito" if _cuotas else "Contado"))
    if al_credito_pendiente and not fecha_pago_txt:
        datos.append(("Fecha de pago", "Pendiente (ver cuotas)"))
    elif fecha_pago_txt:
        datos.append(("Fecha de pago", fecha_pago_txt))
    if medio_pago:
        datos.append(("Método de pago", medio_pago))
    datos_rows = "".join(_fila.format(a, b, bg="#f1f5f9" if k % 2 == 0 else "#ffffff") for k, (a, b) in enumerate(datos))

    adjuntos_note = (
        "Adjuntamos el comprobante en PDF y el archivo XML para sistemas contables (SUNAT)."
        if has_xml else "Adjuntamos el comprobante en PDF.")
    titulo_correo = "Comprobante emitido" if al_credito_pendiente else "Confirmación de pago"
    contenido = f"""
      <h2 style="margin:0 0 8px;color:#1e3a5f;font-size:20px">{titulo_correo}</h2>
      <p style="color:#475569;line-height:1.6;margin:0 0 6px">{saludo}:</p>
      <p style="color:#475569;line-height:1.6;margin:0 0 20px">{intro}</p>

      <table style="border-collapse:collapse;width:100%;margin:0 0 20px">{datos_rows}</table>

      <p style="margin:0 0 8px;font-size:13px;font-weight:600;color:#1e3a5f">DETALLE</p>
      <table style="border-collapse:collapse;width:100%;margin:0 0 4px">
        <tr style="background:#1e3a5f">
          <th style="padding:7px 12px;font-size:12px;color:#ffffff;text-align:left">Descripción</th>
          <th style="padding:7px 12px;font-size:12px;color:#ffffff;text-align:right">Monto</th>
        </tr>
        {items_rows}
        <tr style="border-top:2px solid #e2e8f0">
          <td style="padding:8px 12px;font-size:14px;font-weight:700;color:#1e3a5f">TOTAL</td>
          <td style="padding:8px 12px;font-size:14px;font-weight:700;color:#1e3a5f;text-align:right">S/ {monto:,.2f}</td>
        </tr>
      </table>

      <p style="color:#64748b;font-size:12px;margin:8px 0 0">{adjuntos_note}</p>

      <p style="color:#475569;line-height:1.6;margin-top:24px">
        Ante cualquier consulta sobre este comprobante, comuníquese con nosotros respondiendo este correo.<br>
        Atentamente,<br><strong>Administración — IPIDET</strong>
      </p>
    """
    return _base_html(contenido)


def tpl_comprobante(nombre: str, num_comprobante: str, tipo: str,
                    periodo: str, fecha_emision: str, fecha_pago: str = "", medio_pago: str = "",
                    empresa: str = "") -> str:
    """Correo al socio con el comprobante de su cuota (Cobranzas y Facturación por empresa). `nombre` es el saludo
    completo («Estimado(a) C.P.C. Juan Pérez») o solo el nombre. Si pagó su empresa, lo dice."""
    from html import escape as _e
    saludo = nombre if (nombre or "").startswith("Estimado") else f"Estimado(a) {nombre}"
    _fe = str(fecha_emision or "")[:10]
    if len(_fe) == 10 and _fe[4] == "-":
        fecha_emision = f"{_fe[8:10]}/{_fe[5:7]}/{_fe[:4]}"
    _fp = str(fecha_pago or "")[:10]
    filas_pago = ""
    if len(_fp) == 10:
        filas_pago += ('<tr style="background:#f1f5f9"><td style="padding:10px 16px;font-size:13px;color:#64748b;font-weight:600">Fecha de pago</td>'
                       f'<td style="padding:10px 16px;font-size:13px;color:#1e293b">{_fp[8:10]}/{_fp[5:7]}/{_fp[:4]}</td></tr>')
    if medio_pago:
        filas_pago += ('<tr><td style="padding:10px 16px;font-size:13px;color:#64748b;font-weight:600">Método de pago</td>'
                       f'<td style="padding:10px 16px;font-size:13px;color:#1e293b">{_e(str(medio_pago))}</td></tr>')
    tipo_label = {"boleta": "Boleta de Venta", "factura": "Factura",
                  "recibo": "Recibo por Honorarios"}.get(tipo, tipo.capitalize())
    return _base_html(f"""
      <h2 style="margin:0 0 16px;color:#1e3a5f;font-size:20px">Comprobante de pago — cuota {periodo}</h2>
      <p style="color:#475569;line-height:1.6">{_e(saludo)}:</p>
      <p style="color:#475569;line-height:1.6">
        {(f"Le confirmamos que <strong>{_e(empresa)}</strong> pagó su cuota de asociado {periodo}. El comprobante se emitió a nombre de la empresa."
          if empresa else f"Le enviamos el comprobante correspondiente a su cuota de asociado {periodo}.")}
      </p>
      <table style="border-collapse:collapse;width:100%;margin:20px 0">
        <tr style="background:#f1f5f9">
          <td style="padding:10px 16px;font-size:13px;color:#64748b;font-weight:600">Tipo</td>
          <td style="padding:10px 16px;font-size:13px;color:#1e293b">{tipo_label}</td>
        </tr>
        <tr>
          <td style="padding:10px 16px;font-size:13px;color:#64748b;font-weight:600">N° comprobante</td>
          <td style="padding:10px 16px;font-size:13px;color:#1e293b">{num_comprobante}</td>
        </tr>
        <tr style="background:#f1f5f9">
          <td style="padding:10px 16px;font-size:13px;color:#64748b;font-weight:600">Fecha de emisión</td>
          <td style="padding:10px 16px;font-size:13px;color:#1e293b">{fecha_emision}</td>
        </tr>
        <tr>
          <td style="padding:10px 16px;font-size:13px;color:#64748b;font-weight:600">Período</td>
          <td style="padding:10px 16px;font-size:13px;color:#1e293b">{periodo}</td>
        </tr>
        {(f'<tr style="background:#f1f5f9"><td style="padding:10px 16px;font-size:13px;color:#64748b;font-weight:600">Pagado por</td>'
          f'<td style="padding:10px 16px;font-size:13px;color:#1e293b">{_e(empresa)}</td></tr>') if empresa else ""}
        {filas_pago}
      </table>
      <p style="color:#475569;line-height:1.6;margin-top:8px">
        Si tiene alguna consulta sobre este comprobante, comuníquese con nosotros.
      </p>
      <p style="color:#475569;line-height:1.6;margin-top:24px">Cordialmente,<br><strong>Equipo IPIDET</strong></p>
    """)
