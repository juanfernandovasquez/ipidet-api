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
):
    """Envía vía Brevo API (si BREVO_API_KEY configurada) o SMTP como fallback."""
    loop = asyncio.get_running_loop()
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
                msg.attach(MIMEText(m["html_body"], "html", "utf-8"))
                for att in att_bytes:
                    mime_type, mime_subtype = att["mime"].split("/", 1)
                    part = MIMEBase(mime_type, mime_subtype)
                    part.set_payload(att["data"])
                    encoders.encode_base64(part)
                    part.add_header("Content-Disposition", "attachment", filename=att["filename"])
                    msg.attach(part)
                server.sendmail(BREVO_FROM_EMAIL, [m["to"]], msg.as_bytes())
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


def tpl_bienvenida(nombre: str) -> str:
    return _base_html(f"""
      <h2 style="margin:0 0 16px;color:#1e3a5f;font-size:20px">Bienvenido/a a IPIDET</h2>
      <p style="color:#475569;line-height:1.6">Estimado/a <strong>{nombre}</strong>,</p>
      <p style="color:#475569;line-height:1.6">
        Nos complace confirmar su membresía en IPIDET. A partir de ahora tiene acceso
        a todos los beneficios de nuestra comunidad profesional.
      </p>
      <p style="color:#475569;line-height:1.6">Ante cualquier consulta, comuníquese con nosotros respondiendo a este correo.</p>
      <p style="color:#475569;line-height:1.6;margin-top:24px">Cordialmente,<br><strong>Equipo IPIDET</strong></p>
    """)


def tpl_recordatorio_cuota(nombre: str, periodo: str, monto: str = "") -> str:
    monto_line = f"<p style='color:#475569;line-height:1.6'>Monto: <strong>S/ {monto}</strong></p>" if monto else ""
    return _base_html(f"""
      <h2 style="margin:0 0 16px;color:#1e3a5f;font-size:20px">Recordatorio de cuota {periodo}</h2>
      <p style="color:#475569;line-height:1.6">Estimado/a <strong>{nombre}</strong>,</p>
      <p style="color:#475569;line-height:1.6">
        Le recordamos que tiene pendiente el pago de su cuota anual de membresía correspondiente al período <strong>{periodo}</strong>.
      </p>
      {monto_line}
      <p style="color:#475569;line-height:1.6">
        Para realizar su pago o consultar las opciones de fraccionamiento, comuníquese con nosotros.
      </p>
      <p style="color:#475569;line-height:1.6;margin-top:24px">Cordialmente,<br><strong>Equipo IPIDET</strong></p>
    """)


def tpl_comprobante_pago(comp: dict, socios_info: list) -> str:
    """Plantilla de email de confirmación de pago con datos del comprobante."""
    numero     = comp.get("numero", "")
    tipo       = comp.get("tipo", "boleta")
    tipo_label = {"boleta": "Boleta de Venta", "factura": "Factura",
                  "recibo": "Recibo por Honorarios"}.get(tipo, tipo.capitalize())
    fecha      = comp.get("fecha_emision", "")
    if len(fecha) >= 10:
        fecha = f"{fecha[8:10]}/{fecha[5:7]}/{fecha[:4]}"
    monto      = float(comp.get("monto_total") or 0)
    from html import escape as _e   # el comprador puede venir de un formulario público
    empresa    = _e(comp.get("empresa") or "")
    has_xml    = bool(comp.get("xml_raw"))

    if empresa:
        saludo_nombre = empresa
    elif socios_info:
        saludo_nombre = _e(socios_info[0].get("nombre", ""))
    else:
        saludo_nombre = _e(comp.get("destinatario_nombre") or "") or "socio/a"

    items = comp.get("items") or []
    if not items:
        items = [{"producto_nombre": comp.get("producto_nombre") or comp.get("concepto") or "Cuota",
                  "monto": monto}]
    items_rows = "".join(
        f'<tr style="background:{"#f8fafc" if i % 2 else "#ffffff"}">'
        f'<td style="padding:8px 12px;font-size:13px;color:#1e293b">'
        f'{_e(str(it.get("producto_nombre") or it.get("codigo_sunat") or "—"))}'
        f'{(" · <span style=\'color:#94a3b8;font-size:11px\'>" + it["member_id"] + "</span>") if it.get("member_id") else ""}'
        f'</td>'
        f'<td style="padding:8px 12px;font-size:13px;color:#1e293b;text-align:right">'
        f'S/ {float(it.get("monto") or 0):.2f}'
        f'</td></tr>'
        for i, it in enumerate(items)
    )
    from webapp import tributos as _trib
    impuestos = _trib.resumen(comp)
    if impuestos["igv"]:
        for rotulo, valor in (("Valor de venta", impuestos["valor_venta"]), ("IGV", impuestos["igv"])):
            items_rows += (f'<tr><td style="padding:6px 12px;font-size:12px;color:#64748b;text-align:right">{rotulo}</td>'
                           f'<td style="padding:6px 12px;font-size:12px;color:#64748b;text-align:right">S/ {valor:.2f}</td></tr>')

    from webapp import forma_pago as _fp
    _cuotas = _fp.cuotas_de(comp) if comp.get("tipo") in ("factura", "boleta") else []
    try:
        _fecha_pago, _medio = _fp.fecha_y_medio(comp)
    except Exception:   # noqa: BLE001 — un dato que falta no impide enviar el comprobante
        _fecha_pago, _medio = comp.get("fecha_pago") or "", comp.get("medio_pago") or ""
    medio_pago = _e(str(_medio or "").strip())
    _f = str(_fecha_pago or "")[:10]
    fecha_pago_txt = f"{_f[8:10]}/{_f[5:7]}/{_f[:4]}" if len(_f) == 10 else ""
    _pendientes = [c for c in _cuotas if c.get("estado") != "pagado"]
    if _cuotas:
        items_rows += ('<tr><td colspan="2" style="padding:10px 12px 4px;font-size:12px;color:#1e293b;font-weight:600">'
                       f'Pago al crédito · pendiente S/ {_fp.pendiente(comp):.2f}</td></tr>')
        for _c in _cuotas:
            items_rows += (f'<tr><td style="padding:4px 12px;font-size:12px;color:#64748b">Cuota {_c["numero"]} · vence {_e(_c["fecha_venc"])}</td>'
                           f'<td style="padding:4px 12px;font-size:12px;color:#64748b;text-align:right">S/ {_c["monto"]:.2f}</td></tr>')

    receptor_rows = ""
    if empresa:
        if comp.get("ruc_empresa"):
            receptor_rows += (
                f'<tr><td style="padding:6px 12px;font-size:13px;color:#64748b;font-weight:600">RUC</td>'
                f'<td style="padding:6px 12px;font-size:13px;color:#1e293b">{_e(str(comp["ruc_empresa"]))}</td></tr>'
            )
    else:
        for s in socios_info:
            if s.get("celular"):
                receptor_rows += (
                    f'<tr><td style="padding:6px 12px;font-size:13px;color:#64748b;font-weight:600">Celular</td>'
                    f'<td style="padding:6px 12px;font-size:13px;color:#1e293b">{s["celular"]}</td></tr>'
                )
            if s.get("dni"):
                receptor_rows += (
                    f'<tr style="background:#f8fafc"><td style="padding:6px 12px;font-size:13px;color:#64748b;font-weight:600">DNI</td>'
                    f'<td style="padding:6px 12px;font-size:13px;color:#1e293b">{s["dni"]}</td></tr>'
                )
    # Pago: forma (contado o crédito), fecha y método. Al crédito sin cobrar no hay fecha de pago: se dice que está pendiente.
    _fila = '<tr style="background:#f8fafc"><td style="padding:6px 12px;font-size:13px;color:#64748b;font-weight:600">{}</td><td style="padding:6px 12px;font-size:13px;color:#1e293b">{}</td></tr>'
    if comp.get("tipo") in ("factura", "boleta"):
        receptor_rows += _fila.format("Forma de pago", "Crédito" if _cuotas else "Contado")
    if _cuotas and _pendientes and not fecha_pago_txt:
        receptor_rows += _fila.format("Fecha de pago", "Pendiente (ver cuotas)")
    elif fecha_pago_txt:
        receptor_rows += _fila.format("Fecha de pago", fecha_pago_txt)
    if medio_pago:
        receptor_rows += _fila.format("Método de pago", medio_pago)

    adjuntos_note = (
        '<p style="color:#64748b;font-size:12px;margin:8px 0 0">Adjunto encontrará el comprobante en formato PDF y el archivo XML para sistemas contables (SUNAT).</p>'
        if has_xml else
        '<p style="color:#64748b;font-size:12px;margin:8px 0 0">Adjunto encontrará el comprobante en formato PDF.</p>'
    )

    # Al crédito y sin cobrar todavía no hubo pago: el correo no lo «confirma».
    if _cuotas and _pendientes:
        titulo_correo, intro_correo = "Comprobante emitido", "Le enviamos el comprobante correspondiente. El detalle de las cuotas por pagar está más abajo."
    else:
        titulo_correo, intro_correo = "Confirmación de pago", "Nos complace confirmar que hemos recibido su pago y hemos emitido el comprobante correspondiente."
    contenido = f"""
      <h2 style="margin:0 0 8px;color:#1e3a5f;font-size:20px">{titulo_correo}</h2>
      <p style="color:#475569;line-height:1.6;margin:0 0 20px">Estimado/a <strong>{saludo_nombre}</strong>,<br>
      {intro_correo}</p>

      <table style="border-collapse:collapse;width:100%;margin:0 0 20px">
        <tr style="background:#f1f5f9">
          <td style="padding:8px 12px;font-size:13px;color:#64748b;font-weight:600;width:40%">Tipo</td>
          <td style="padding:8px 12px;font-size:13px;color:#1e293b">{tipo_label}</td>
        </tr>
        <tr>
          <td style="padding:8px 12px;font-size:13px;color:#64748b;font-weight:600">N&ordm; comprobante</td>
          <td style="padding:8px 12px;font-size:13px;color:#1e293b;font-weight:700;font-family:monospace">{numero}</td>
        </tr>
        <tr style="background:#f1f5f9">
          <td style="padding:8px 12px;font-size:13px;color:#64748b;font-weight:600">Fecha de emisión</td>
          <td style="padding:8px 12px;font-size:13px;color:#1e293b">{fecha}</td>
        </tr>
        {receptor_rows}
      </table>

      <p style="margin:0 0 8px;font-size:13px;font-weight:600;color:#1e3a5f">CONCEPTOS</p>
      <table style="border-collapse:collapse;width:100%;margin:0 0 4px">
        <tr style="background:#1e3a5f">
          <th style="padding:7px 12px;font-size:12px;color:#ffffff;text-align:left">Descripcion</th>
          <th style="padding:7px 12px;font-size:12px;color:#ffffff;text-align:right">Monto</th>
        </tr>
        {items_rows}
        <tr style="border-top:2px solid #e2e8f0">
          <td style="padding:8px 12px;font-size:14px;font-weight:700;color:#1e3a5f">TOTAL</td>
          <td style="padding:8px 12px;font-size:14px;font-weight:700;color:#1e3a5f;text-align:right">S/ {monto:.2f}</td>
        </tr>
      </table>

      {adjuntos_note}

      <p style="color:#475569;line-height:1.6;margin-top:24px">
        Ante cualquier consulta sobre este comprobante, comuniquese con nosotros respondiendo este correo.<br>
        <strong>Equipo IPIDET</strong>
      </p>
    """
    return _base_html(contenido)


def tpl_comprobante(nombre: str, num_comprobante: str, tipo: str,
                    periodo: str, fecha_emision: str, fecha_pago: str = "", medio_pago: str = "") -> str:
    from html import escape as _e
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
      <h2 style="margin:0 0 16px;color:#1e3a5f;font-size:20px">Comprobante de pago — {periodo}</h2>
      <p style="color:#475569;line-height:1.6">Estimado/a <strong>{nombre}</strong>,</p>
      <p style="color:#475569;line-height:1.6">
        Adjunto encontrará el comprobante correspondiente a su cuota de membresía {periodo}.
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
        {filas_pago}
      </table>
      <p style="color:#475569;line-height:1.6;margin-top:8px">
        Si tiene alguna consulta sobre este comprobante, comuníquese con nosotros.
      </p>
      <p style="color:#475569;line-height:1.6;margin-top:24px">Cordialmente,<br><strong>Equipo IPIDET</strong></p>
    """)
