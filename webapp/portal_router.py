import base64
import hashlib
import hmac
import json
import re
from datetime import datetime, timedelta
from fastapi import Request
from fastapi.responses import JSONResponse
from config import catalogos
from config.settings import WC_WEBHOOK_SECRET, WC_STORE_URL
import webapp.portal_db as pdb
from webapp import db as _wdb   # regla única Lima/provincia: la misma de Cobranzas

# ── Caché en memoria para respuestas del portal (2 min TTL) ──────────────────
_cache: dict[str, tuple] = {}  # email → (data, expires_at)
_CACHE_TTL = timedelta(minutes=2)

def _cache_get(email: str) -> dict | None:
    entry = _cache.get(email)
    if entry and datetime.now() < entry[1]:
        return entry[0]
    return None

def _cache_set(email: str, data: dict):
    _cache[email] = (data, datetime.now() + _CACHE_TTL)

def _cache_del(email: str):
    _cache.pop(email, None)

STATUS_ES = {k: v[0] for k, v in catalogos.ESTADOS_PAGO.items()}


def _url_pago(wc_id: int) -> str:
    return f"{WC_STORE_URL.rstrip('/')}/carrito/?add-to-cart={wc_id}"


def _find_member(email: str, wp_user_id: int = None) -> dict | None:
    if wp_user_id:
        m = pdb.members_col.find_one({"wp_user_id": wp_user_id})
        if m:
            # Cargar pagos igual que get_member_by_email
            return pdb.get_member_by_email(
                next((e["email"] for e in m.get("emails", []) if e.get("principal")),
                     next((e["email"] for e in m.get("emails", []) if e.get("estado") == "habilitado"),
                          email))
            ) or pdb.get_member_by_email(email)
    return pdb.get_member_by_email(email)


def build_member_status(email: str, wp_user_id: int = None) -> dict:
    email = email.strip().lower()
    cache_key = f"wpid_{wp_user_id}" if wp_user_id else email
    cached = _cache_get(cache_key)
    if cached:
        return cached

    member = _find_member(email, wp_user_id)
    if not member or member.get("estado") != "activo":     # retirado del padrón = ya no es socio
        return {"found": False, "email": email}

    # Botón de pago: el producto del propio pago (FK producto_id), el mismo con que Cobranzas calcula
    # la deuda. Para un año sin pago registrado, la regla de Cobranzas (ubicación Lima o provincia).
    # Antes se decidía por tipo_socio == "filial" y a los socios de provincia se les ofrecía la cuota de Lima.
    ubicacion = member.get("ubicacion", "")
    ubicacion_key = pdb._UBICACION_POR_TIPO[_wdb._tipo_cuota(ubicacion)]
    wc_products = pdb.get_portal_products()
    wc_por_producto = pdb.get_wc_ids_por_producto()
    periodos_activos = catalogos.get_periodos_cobro()

    payments_out = []
    periodos_con_registro = set()

    for p in member.get("payments", []):
        cuotas = p.get("cuotas", [])
        estado = p.get("estado", "")
        periodo = p.get("periodo", "")
        periodos_con_registro.add(periodo)

        payment_entry = {
            "periodo":        periodo,
            "estado":         estado,
            "estado_label":   STATUS_ES.get(estado, estado),
            "empresa_pagadora": p.get("empresa_pagadora") or "",
            "fecha_pago":     p.get("fecha_pago") or "",
            "cuotas_total":   p.get("cuotas_total", 0),
            "cuotas_pagadas": p.get("cuotas_pagadas", 0),
            "cuotas": [
                {
                    "numero":     c.get("numero"),
                    "monto":      c.get("monto"),
                    "fecha_venc": c.get("fecha_venc") or "",
                    "fecha_pago": c.get("fecha_pago") or "",
                    "estado":     c.get("estado", "pendiente"),
                }
                for c in cuotas
            ],
        }

        # Agregar botón de pago si el período está pendiente y hay producto WC configurado.
        # Si su empresa tiene la factura al crédito por cobrar, la deuda es de la empresa: sin botón.
        empresa_credito = _wdb.a_cargo_de_empresa(p)
        if empresa_credito:
            payment_entry["a_cargo_de_empresa"] = empresa_credito.get("empresa") or ""
        if estado in pdb.ESTADOS_PENDIENTES and periodo in periodos_activos and not empresa_credito:
            wc_id = (wc_por_producto.get(p.get("producto_id") or "")
                     or wc_products.get(ubicacion_key, {}).get(periodo))
            if wc_id:
                payment_entry["wc_product_id"] = wc_id
                payment_entry["wc_pay_url"] = _url_pago(wc_id)

        payments_out.append(payment_entry)

    # Agregar períodos activos sin registro (nunca pagaron ese año)
    for periodo in periodos_activos:
        if periodo not in periodos_con_registro:
            wc_id = wc_products.get(ubicacion_key, {}).get(periodo)
            entry = {
                "periodo":          periodo,
                "estado":           "sin_registro",
                "estado_label":     "Sin pago registrado",
                "empresa_pagadora": "",
                "fecha_pago":       "",
                "cuotas_total":     0,
                "cuotas_pagadas":   0,
                "cuotas":           [],
            }
            if wc_id:
                entry["wc_product_id"] = wc_id
                entry["wc_pay_url"] = _url_pago(wc_id)
            payments_out.append(entry)

    # Ordenar por período descendente
    payments_out.sort(key=lambda p: p["periodo"], reverse=True)

    result = {
        "found":        True,
        "member_id":    member.get("member_id", ""),
        "nombre":       f"{member.get('nombres', '')} {member.get('apellidos', '')}".strip(),
        "titulo":       member.get("titulo", ""),
        "ubicacion":    ubicacion,
        "dni":          member.get("dni", "") or "",
        "estado":       member.get("estado", ""),
        "estado_label": "Activo" if member.get("estado") == "activo" else member.get("estado", "").capitalize(),
        "payments":     payments_out,
    }
    _cache_set(cache_key, result)
    return result


def _find_member_doc(primary_email: str, wp_user_id: int = None) -> dict | None:
    if wp_user_id:
        m = pdb.members_col.find_one({"wp_user_id": wp_user_id})
        if m:
            return m
    return pdb.members_col.find_one(
        {"emails.email": {"$regex": f"^{re.escape(primary_email)}$", "$options": "i"}}
    )


def update_member_dni_by_email(primary_email: str, dni: str, wp_user_id: int = None) -> dict:
    member = _find_member_doc(primary_email, wp_user_id)
    if not member:
        return {"ok": False, "error": f"Socio no encontrado"}
    if wp_user_id and not member.get("wp_user_id"):
        pdb.members_col.update_one({"member_id": member["member_id"]}, {"$set": {"wp_user_id": wp_user_id}})
    pdb.members_col.update_one(
        {"member_id": member["member_id"]},
        {"$set": {"dni": dni}},
    )
    _cache_del(primary_email)
    _cache_del(f"wpid_{wp_user_id}")
    return {"ok": True, "member_id": member["member_id"], "dni": dni}


def update_alternative_email(primary_email: str, alternative_email: str, wp_user_id: int = None) -> dict:
    member = _find_member_doc(primary_email, wp_user_id)
    if not member:
        return {"ok": False, "error": f"Socio no encontrado con email {primary_email}"}
    if wp_user_id and not member.get("wp_user_id"):
        pdb.members_col.update_one({"member_id": member["member_id"]}, {"$set": {"wp_user_id": wp_user_id}})

    ajeno = pdb.members_col.find_one(
        {"member_id": {"$ne": member["member_id"]},
         "emails.email": {"$regex": f"^{re.escape(alternative_email)}$", "$options": "i"}}, {"_id": 1})
    if ajeno:
        return {"ok": False, "error": "Ese correo no se puede registrar. Escribe a IPIDET."}
    emails = member.get("emails", [])
    if any((e.get("email") or "").strip().lower() == alternative_email for e in emails):
        return {"ok": True, "member_id": member["member_id"], "alternative_email": alternative_email}
    # Buscar si ya hay un email alternativo (no principal) habilitado
    alt_idx = next(
        (i for i, e in enumerate(emails) if not e.get("principal") and e.get("estado") == "habilitado"),
        None,
    )
    if alt_idx is not None:
        pdb.members_col.update_one(
            {"member_id": member["member_id"]},
            # origen «portal»: nadie verificó que el correo sea del socio, así que no sirve para entrar a la web.
            {"$set": {f"emails.{alt_idx}.email": alternative_email, f"emails.{alt_idx}.origen": "portal"}},
        )
    else:
        pdb.members_col.update_one(
            {"member_id": member["member_id"]},
            {"$push": {"emails": {"email": alternative_email, "estado": "habilitado", "principal": False,
                                  "origen": "portal"}}},
        )
    _cache_del(primary_email)
    _cache_del(f"wpid_{wp_user_id}")
    return {"ok": True, "member_id": member["member_id"], "alternative_email": alternative_email}


async def handle_wc_webhook(request: Request):
    body = await request.body()

    # Verificar firma HMAC-SHA256 de WooCommerce
    if not WC_WEBHOOK_SECRET:
        return JSONResponse({"error": "Webhook no configurado en servidor"}, status_code=503)
    sig_header = request.headers.get("x-wc-webhook-signature", "")
    expected_sig = hmac.new(
        WC_WEBHOOK_SECRET.encode("utf-8"),
        body,
        hashlib.sha256,
    ).digest()
    expected_b64 = base64.b64encode(expected_sig).decode()
    if not hmac.compare_digest(expected_b64, sig_header):
        return JSONResponse({"error": "Firma inválida"}, status_code=401)

    try:
        order = json.loads(body)
    except Exception:
        return JSONResponse({"error": "JSON inválido"}, status_code=400)

    status = order.get("status", "")
    if status not in ("completed", "processing"):
        return {"ok": True, "skipped": True, "reason": f"estado ignorado: {status}"}

    email = order.get("billing", {}).get("email", "")
    if not email:
        return JSONResponse({"error": "orden sin email de facturación"}, status_code=400)

    result = pdb.apply_woocommerce_order(email, order)
    if result.get("ok"):
        _cache_del(email.strip().lower())
    return result
