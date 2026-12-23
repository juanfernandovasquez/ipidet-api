"""Cobro con tarjeta por Niubiz (formulario de pago web), el mismo comercio que usa hoy WordPress.

Configuración SOLO en Render (nunca en el código ni en la base): NIUBIZ_MERCHANT_ID, NIUBIZ_USUARIO, NIUBIZ_CLAVE y
NIUBIZ_AMBIENTE (sandbox | desarrollo | produccion). Sin las tres primeras, la opción no aparece.
Direcciones y flujo tomados del complemento oficial de Niubiz instalado en WordPress (leído el 2026-11-28).

1. `iniciar`: con los datos del comprobante, pide a Niubiz un token de seguridad (usuario y clave) y una sesión por el
   monto de la orden (que pone el servidor). Devuelve lo que necesita el formulario de Niubiz en el navegador.
2. La persona escribe su tarjeta en la ventana de Niubiz (nunca en la nuestra) y Niubiz entrega un transactionToken.
3. `autorizar`: con ese token, nuestro servidor pide la autorización por el monto y el número de compra de la orden.
   Solo si Niubiz responde STATUS «Authorized» se confirma la orden con `ordenes.confirmar` (único camino a Cobranzas).
   El token solo sirve para nuestro comercio y monto: un token falso o de otra compra no confirma nada.
Se guarda en la orden `pasarela` {proveedor, compra, estado, codigo_accion, descripcion, autorizacion, tarjeta (enmascarada),
marca, transaccion, fecha}. Nunca el número completo de la tarjeta.
"""
import logging
import os
from datetime import datetime, timezone

import httpx
from bson import ObjectId

from config.mongo_client import db
from webapp.sitio import config, pagos

logger = logging.getLogger(__name__)

AMBIENTES = {
    "sandbox":    ("https://apisandbox.vnforappstest.com", "https://static-content-qas.vnforapps.com/v2/js/checkout.js?qa=true"),
    "desarrollo": ("https://apitestenv.vnforapps.com", "https://static-content-qas.vnforapps.com/v2/js/checkout.js?qa=true"),
    "produccion": ("https://apiprod.vnforapps.com", "https://static-content.vnforapps.com/v2/js/checkout.js"),
}
_SEGURIDAD = "/api.security/v1/security"
_SESION = "/api.ecommerce/v2/ecommerce/token/session/"
_AUTORIZACION = "/api.authorization/v3/authorization/ecommerce/"
INICIO_COMPRAS = 9_000_000      # números de compra propios, lejos de los pedidos de WooCommerce
def medio_de_pago() -> str:
    """Medio de pago de un pago con tarjeta: el del catálogo (pagos.medio_de_catalogo)."""
    return pagos.medio_de_catalogo("tarjeta")


class ErrorNiubiz(Exception):
    """Mensaje que se le puede mostrar a la persona."""


def _ajustes() -> dict:
    amb = (os.getenv("NIUBIZ_AMBIENTE") or "sandbox").strip().lower()
    return {"comercio": (os.getenv("NIUBIZ_MERCHANT_ID") or "").strip(), "usuario": (os.getenv("NIUBIZ_USUARIO") or "").strip(),
            "clave": os.getenv("NIUBIZ_CLAVE") or "", "ambiente": amb if amb in AMBIENTES else "sandbox"}


def configurado() -> bool:
    a = _ajustes()
    return bool(a["comercio"] and a["usuario"] and a["clave"])


def ambiente() -> str:
    return _ajustes()["ambiente"]


def _cliente() -> httpx.Client:
    return httpx.Client(timeout=30)


def _token(c: httpx.Client, a: dict) -> str:
    base = AMBIENTES[a["ambiente"]][0]
    r = c.post(base + _SEGURIDAD, auth=(a["usuario"], a["clave"]))
    if r.status_code != 201 and r.status_code != 200 or not r.text.strip():
        logger.warning("Niubiz: token de seguridad HTTP %s", r.status_code)
        raise ErrorNiubiz("No pudimos conectar con Niubiz. Inténtalo en unos minutos o paga por transferencia.")
    return r.text.strip()


def _numero_compra() -> int:
    doc = db.config.find_one_and_update({"_id": "niubiz_compras"}, {"$inc": {"n": 1}}, upsert=True, return_document=True)
    return INICIO_COMPRAS + int(doc["n"])


def iniciar(orden: dict, email: str, ip: str) -> dict:
    """Sesión de pago para esta orden. Devuelve lo que necesita VisanetCheckout.configure en el navegador."""
    if not configurado():
        raise ErrorNiubiz("El pago con tarjeta no está disponible.")
    if not orden.get("monto") or orden["monto"] <= 0:
        raise ErrorNiubiz("Esta solicitud no tiene monto por pagar.")
    a = _ajustes()
    base, script = AMBIENTES[a["ambiente"]]
    monto = round(float(orden["monto"]), 2)
    compra = _numero_compra()
    with _cliente() as c:
        token = _token(c, a)
        r = c.post(base + _SESION + a["comercio"], headers={"Authorization": token, "Content-Type": "application/json"},
                   json={"channel": "web", "amount": monto,
                         "antifraud": {"clientIp": ip or "0.0.0.0",
                                       "merchantDefineData": {"MDD4": email, "MDD21": "0", "MDD32": email}}})
    sesion = (r.json() if r.headers.get("content-type", "").startswith("application/json") else {}).get("sessionKey")
    if r.status_code >= 300 or not sesion:
        logger.warning("Niubiz: sesión HTTP %s", r.status_code)
        raise ErrorNiubiz("Niubiz no pudo iniciar el pago. Inténtalo de nuevo en unos minutos.")
    db.web_ordenes.update_one({"_id": ObjectId(orden["_id"])}, {"$set": {"pasarela": {
        "proveedor": "niubiz", "compra": compra, "monto": monto, "estado": "iniciada", "ambiente": a["ambiente"],
        "iniciada_at": datetime.now(timezone.utc)}}})
    return {"sessiontoken": sesion, "merchantid": a["comercio"], "purchasenumber": str(compra),
            "amount": f"{monto:.2f}", "script": script}


def autorizar(orden_id: str, compra: str, transaction_token: str) -> tuple[bool, str]:
    """(aprobado, mensaje). Confirma la orden solo si Niubiz autorizó el cobro."""
    from webapp.sitio import ordenes
    o = ordenes.por_id(orden_id)
    if not o:
        return False, "No encontramos esa solicitud."
    pas = o.get("pasarela") or {}
    if pas.get("proveedor") != "niubiz" or str(pas.get("compra")) != str(compra or "") or not transaction_token:
        return False, "Ese pago no corresponde a esta solicitud. Vuelve a intentarlo."
    if o.get("estado") == "confirmada":
        return True, "Tu pago ya está confirmado."
    if o.get("estado") not in ordenes.SIN_COBRAR:
        return False, "Esta solicitud ya no admite pagos."
    # Una sola autorización por compra, aunque Niubiz avise por dos caminos (ventana y formulario).
    tomada = db.web_ordenes.find_one_and_update(
        {"_id": ObjectId(orden_id), "pasarela.compra": pas["compra"], "pasarela.estado": "iniciada"},
        {"$set": {"pasarela.estado": "autorizando"}})
    if not tomada:
        return False, "Estamos confirmando tu pago; en un momento lo verás en Mi cuenta."
    a = _ajustes()
    base = AMBIENTES[pas.get("ambiente") or a["ambiente"]][0]
    monto = round(float(o["monto"]), 2)
    try:
        with _cliente() as c:
            token = _token(c, a)
            r = c.post(base + _AUTORIZACION + a["comercio"], headers={"Authorization": token, "Content-Type": "application/json"},
                       json={"channel": "web", "captureType": "manual", "countable": True,
                             "order": {"tokenId": str(transaction_token)[:200], "purchaseNumber": int(pas["compra"]),
                                       "amount": monto, "currency": "PEN"}})
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except (httpx.HTTPError, ValueError, ErrorNiubiz) as e:
        logger.warning("Niubiz: autorización sin respuesta: %s", e)
        return False, "No pudimos confirmar el pago con Niubiz. No intentes pagar otra vez: escríbenos y lo revisamos."
    datos = j.get("dataMap") or j.get("data") or {}
    aprobado = r.status_code < 300 and datos.get("STATUS") == "Authorized"
    registro = {**pas, "estado": "autorizada" if aprobado else "denegada",
                "codigo_accion": str(datos.get("ACTION_CODE") or ""), "descripcion": str(datos.get("ACTION_DESCRIPTION") or "")[:200],
                "autorizacion": str(datos.get("AUTHORIZATION_CODE") or ""), "transaccion": str(datos.get("TRANSACTION_ID") or datos.get("TRACE_NUMBER") or ""),
                "tarjeta": str(datos.get("CARD") or "")[:25], "marca": str(datos.get("BRAND") or "")[:20],
                "fecha": str(datos.get("TRANSACTION_DATE") or ""), "respondida_at": datetime.now(timezone.utc)}
    db.web_ordenes.update_one({"_id": ObjectId(orden_id)}, {"$set": {"pasarela": registro},
                                                            "$push": {"historial": {"fecha": config.ahora(), "accion": f"Niubiz: {registro['estado']}",
                                                                                    "usuario": "niubiz", "detalle": registro["descripcion"]}}})
    if not aprobado:
        return False, f"Niubiz no aprobó el pago: {registro['descripcion'] or 'operación denegada'}. Puedes intentar con otra tarjeta o pagar por transferencia."
    try:
        ordenes.confirmar(orden_id, "niubiz", monto=monto, fecha_pago=config.hoy(), medio=medio_de_pago())
    except ordenes.Invalido as e:
        # Cobrado pero no aplicado (por ejemplo, la cuota cambió en Cobranzas): lo resuelve el equipo.
        logger.error("Niubiz cobró la orden %s pero no se pudo confirmar: %s", orden_id, e)
        db.web_ordenes.update_one({"_id": ObjectId(orden_id)}, {"$set": {"estado": "en_revision", "observacion": f"Cobrado por Niubiz; revisar: {e}"}})
        return True, "Recibimos tu pago. Lo estamos registrando y te avisaremos por correo."
    return True, "¡Listo! Tu pago con tarjeta quedó confirmado."
