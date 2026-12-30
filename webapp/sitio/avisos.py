"""Correos del sitio a la persona (Brevo, por mailer.send_email: R9) y avisos al equipo por Telegram.

Todo valor que escribió una persona va escapado: estos correos salen con la marca de IPIDET.
Las funciones son síncronas: se llaman desde rutas `def` o BackgroundTasks (hilo aparte).
"""
import asyncio
import base64
import logging
from html import escape

from webapp import mailer
from webapp.sitio import config

logger = logging.getLogger(__name__)


def _logo() -> list[dict]:
    att = mailer.logo_inline_att()
    if not att:
        return []
    # send_email espera bytes en «data» (logo_inline_att los da en base64).
    return [{**att, "data": base64.b64decode(att["data_b64"])}]


def correo(para: str, asunto: str, parrafos: list[str], boton: tuple[str, str] | None = None,
           destacado: str = "", copia: bool = False, copia_asistente: bool = True, cc: list[str] | None = None) -> bool:
    """`copia=True`: va con copia a la administración (Configuración → Facturación; vacío = email de la organización),
    para que el equipo se entere de cada pago aunque no esté en Telegram (pedido del usuario, 2026-12-23)."""
    cuerpo = "".join(f'<p style="color:#475569;line-height:1.7;margin:0 0 14px">{escape(p)}</p>' for p in parrafos)
    if destacado:
        cuerpo += ('<p style="font-size:30px;font-weight:700;letter-spacing:8px;color:#0f4a2c;margin:18px 0;'
                   f'font-family:monospace">{escape(destacado)}</p>')
    if boton:
        url = config.cargar()["url_base"].rstrip("/") + boton[1]
        cuerpo += (f'<p style="margin:22px 0 0"><a href="{escape(url)}" style="display:inline-block;background:#146c3b;'
                   f'color:#ffffff;text-decoration:none;font-weight:700;padding:11px 20px;border-radius:8px">'
                   f'{escape(boton[0])}</a></p>')
    asunto = " ".join(asunto.split())[:180]
    try:
        cc = list(cc or [])
        if copia:
            from config import catalogos
            c = (catalogos.copia_comprobantes() or "").strip().lower()
            cc += [c] if c and c != (para or "").strip().lower() and c not in cc else []
        asyncio.run(mailer.send_email(para, asunto, mailer._base_html(cuerpo), _logo(), cc=cc or None,
                                      copia_asistente=copia_asistente and not destacado))   # un código nunca va en copia
        return True
    except Exception as e:  # noqa: BLE001 — un correo caído no deshace una inscripción o un pago
        logger.error("sitio: no se pudo enviar «%s»: %s", asunto, e)
        return False


def equipo(texto: str) -> None:
    try:
        from webapp import agente_correo
        agente_correo._tg("sendMessage", chat_id=agente_correo.TELEGRAM_CHAT_ID, text=texto[:3500],
                          disable_web_page_preview="true")
    except Exception as e:  # noqa: BLE001
        logger.error("sitio: no se pudo avisar por Telegram: %s", e)


def codigo(para: str, numero: str, minutos: int) -> bool:
    return correo(para, f"{numero} es tu código de ingreso a IPIDET", [
        "Usa este código para entrar a la web de IPIDET.",
        f"Vence en {minutos} minutos y sirve una sola vez. Si no lo pediste, ignora este correo: "
        "nadie puede entrar sin el código. El equipo de IPIDET nunca te lo pedirá.",
    ], destacado=numero)


def _correo_de_socio(member_id: str) -> str:
    from config.mongo_client import db
    from webapp import db as pdb
    m = db.members.find_one({"member_id": member_id}, {"emails": 1}) or {}
    return pdb.correo_principal(m)


def bienvenida_asistente(member_id: str) -> bool:
    """A la persona que asiste a un socio: qué puede hacer y cómo entrar, con copia al socio."""
    from config.mongo_client import db
    m = db.members.find_one({"member_id": member_id, "estado": "activo"}, {"nombres": 1, "apellidos": 1, "asistente": 1, "emails": 1}) or {}
    a = m.get("asistente") or {}
    if not a.get("email"):
        return False
    socio = f"{m.get('nombres', '')} {m.get('apellidos', '')}".strip().title()
    partes = [f"Hola, {a['nombre'].split(' ')[0]}: {socio} te registró como su asistente en IPIDET."]
    if a.get("copia"):
        partes.append("Desde ahora irás en copia de los correos que IPIDET le envíe.")
    if a.get("acceso"):
        partes.append("En la página web puedes ver y pagar sus cuotas, descargar sus comprobantes y constancias, y hacer sus inscripciones a eventos. "
                      f"Entra con este correo ({a['email']}): te enviaremos un código de ingreso, no necesitas contraseña.")
    partes.append("Si no esperabas este correo, avísanos.")
    from webapp import db as pdb
    del_socio = pdb.correo_principal(m)
    return correo(a["email"], f"Eres asistente de {socio} en IPIDET", partes,
                  ("Ver sus temas", "/asistente") if a.get("acceso") else None, cc=[del_socio] if del_socio else None)


def invitacion_firma(member_id: str, postulante: str, inv_id: str) -> None:
    """Al asociado que invitan a firmar como proponente. La firma se hace en Mi cuenta (con su propio ingreso)."""
    para = _correo_de_socio(member_id)
    if para:
        correo(para, f"{postulante} te pide que firmes su solicitud de admisión a IPIDET", [
            f"{postulante} está postulando a IPIDET y te eligió como uno de sus asociados proponentes.",
            "Revisa su solicitud y su CV en la web y, si lo conoces y respaldas su postulación, firma con un clic. "
            "Si no puedes, también puedes indicarlo.",
            "Entra con tu correo de asociado: te enviaremos un código de ingreso. No necesitas contraseña.",
        ], ("Revisar y firmar", f"/firmas/{inv_id}"))


def firma_respondida(pos: dict, inv: dict, postulante: str) -> None:
    """Al postulante: un proponente firmó o no puede firmar."""
    from config.mongo_client import db
    from bson import ObjectId
    ficha = db.publico.find_one({"_id": ObjectId(pos["prospecto_id"])}, {"email": 1}) if ObjectId.is_valid(pos.get("prospecto_id", "")) else None
    if not ficha:
        return
    if inv["estado"] == "firmado":
        correo(ficha["email"], f"{inv['nombre']} firmó tu solicitud de admisión", [
            f"Hola, {postulante.split(' ')[0]}: {inv['nombre']} firmó tu solicitud como proponente.",
            "Puedes ver en qué va tu postulación en la web.",
        ], ("Ver mi postulación", "/postulacion"))
    else:
        correo(ficha["email"], f"{inv['nombre']} no podrá firmar tu solicitud", [
            f"Hola, {postulante.split(' ')[0]}: {inv['nombre']} indicó que no puede firmar tu solicitud como proponente.",
            *([f"Comentario: {inv['motivo']}"] if inv.get("motivo") else []),
            "Puedes invitar a otro asociado o pedirle ayuda al equipo de IPIDET desde tu postulación.",
        ], ("Ver mi postulación", "/postulacion"))


def solicitud_enviada(para: str, postulante: str) -> None:
    correo(para, "Recibimos tu solicitud de admisión a IPIDET", [
        f"Hola, {postulante.split(' ')[0]}: recibimos tu solicitud de admisión con tu CV y tus documentos.",
        "Ahora invita a tus asociados proponentes desde tu postulación: ellos firman en línea. "
        "Si no conoces asociados, pídenos ayuda ahí mismo.",
    ], ("Ir a mi postulación", "/postulacion"))


def de_orden(orden: dict) -> None:
    """Le cuenta a la persona en qué quedó su inscripción o su pago."""
    que = orden.get("descripcion", "")
    estado = orden.get("estado")
    ruta = ("Ver en Mi cuenta", f"/pagar/{orden['_id']}")
    if estado == "confirmada" and orden.get("tipo") == "evento":
        partes = [f"Tu inscripción quedó confirmada: {que}."]
        if orden.get("monto"):
            partes.append(f"Recibimos tu pago de {config.soles(orden.get('monto_pagado') or orden['monto'])}.")
        partes.append("En Mi cuenta encontrarás los datos para participar.")
        correo(orden["email"], f"Inscripción confirmada: {que}", partes, ("Ver el evento", f"/eventos/{orden['evento_id']}"),
               copia=bool(orden.get("monto")))
    elif estado == "confirmada":
        correo(orden["email"], f"Pago confirmado: {que}", [
            f"Confirmamos tu pago de {config.soles(orden.get('monto_pagado') or orden['monto'])} por {que}. Gracias.",
            "Verás tu comprobante en Mi cuenta cuando sea emitido.",
        ], ("Ver Mi cuenta", "/cuenta"), copia=True)
    elif estado == "por_pagar":
        correo(orden["email"], f"Completa tu pago: {que}", [
            f"Separamos tu solicitud: {que}, por {config.soles(orden['monto'])}.",
            "Entra a Mi cuenta para ver los medios de pago e informar tu operación. "
            "Se confirma cuando verifiquemos el abono.",
        ], ruta)
    elif estado == "en_revision":
        correo(orden["email"], f"Recibimos los datos de tu pago: {que}", [
            f"Vamos a verificar tu pago de {config.soles(orden['monto'])} por {que}. Te avisaremos al confirmarlo.",
        ], ruta, copia=True)
    elif estado == "observada":
        correo(orden["email"], f"Revisa tu pago: {que}", [
            f"Todavía no pudimos confirmar tu pago por {que}.",
            f"Motivo: {orden.get('observacion', '')}",
            "Puedes corregir los datos o adjuntar otra constancia desde Mi cuenta.",
        ], ruta)
    elif estado == "anulada":
        correo(orden["email"], f"Solicitud anulada: {que}", [
            f"Se anuló tu solicitud: {que}.", *([f"Motivo: {orden['observacion']}"] if orden.get("observacion") else []),
        ], ("Ver Mi cuenta", "/cuenta"))
