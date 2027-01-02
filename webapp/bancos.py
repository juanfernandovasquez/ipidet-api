"""Bancos: estados de cuenta mes a mes y conciliación con los módulos (Finanzas → Bancos).

Decisión del usuario (2026-12-07): se sube cada mes el estado de cuenta del banco (PDF del BCP) y cada movimiento se
liga a lo que ya está en la plataforma, para cuadrar la caja. Reglas:

- **Un estado de cuenta solo entra si cuadra** (bancos_bcp.leer: resumen, suma de movimientos y saldo corrido). El mismo
  archivo dos veces se rechaza (`huella`); un movimiento repetido entre dos archivos no se duplica (`clave`).
- **Conciliar = ligar.** Un movimiento se liga a uno o varios registros por FK (R8): pago de un socio (`pago`, `cuota`,
  `parcial`), `comprobante`, pedido de la página web (`orden`) o `egreso`; o se clasifica con una categoría (comisiones,
  ITF, transferencias entre cuentas…, catálogo `categorias_movimiento_banco`). Si lo ligado no suma lo del banco, la
  diferencia lleva categoría (p. ej. la comisión de Niubiz).
- **Nunca cambia otros módulos**: ligar no marca pagos ni egresos (R3); eso se hace en Cobranzas o Egresos.
- **Un registro se concilia una sola vez** (`claves`, índice único). Un comprobante reserva también los pagos que salda,
  y un pedido web los suyos, para no contar dos veces el mismo dinero.
- **Siempre sincronizado**: si después se anula lo ligado (comprobante, egreso, pedido) o el pago deja de estar pagado,
  la conciliación lo muestra como «por revisar»; no se corrige sola.
- **Solo por llaves exactas, nunca adivinando** (decisión del usuario, 2026-12-13). Se liga solo (origen «llave»):
  el N.º de operación del banco guardado en el pago, la cuota, el pago parcial, el pedido web o el pago de egresos,
  con el monto al céntimo; y el depósito de Niubiz cuyas ventas tienen todas su llave (ID Operación → pedido de la
  página web o de WordPress → pago → comprobante). Lo demás lo liga una persona; las sugerencias (`cruce`: DNI, RUC, nombre,
  N.º de factura; cuenta destino en los cargos) solo ordenan la lista. Al ligar a mano, la plataforma copia del banco la operación y la fecha que falten
  (`_completar_desde_banco`): así la próxima vez hay llave. Las reglas de descripción clasifican comisiones solas.

Colecciones: `bancos_estados` (un documento por estado de cuenta) y `bancos_movimientos` (uno por movimiento).
"""
import hashlib
import io
import itertools
import re
import threading
from urllib.parse import quote
from datetime import date, datetime, timedelta, timezone

from bson import ObjectId
from fastapi import APIRouter, Request, UploadFile, File, Form
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from config import catalogos
from config.mongo_client import db
from webapp import bancos_bcp, bancos_lote, bancos_niubiz, bancos_ordenantes, cruce, forma_pago, tarjetas, trabajos
from webapp.paralelo import a_la_vez

router = APIRouter()
# Cargar un archivo revisa todo el mes: corre en un hilo aparte (los demás siguen siendo atendidos) y de a una, para
# que un doble clic no cargue dos veces el mismo archivo.
_CANDADO_CARGA = threading.Lock()
estados_col = db.bancos_estados
movimientos_col = db.bancos_movimientos

TIPOS_VINCULO = {
    "pago": "Pago de socio", "cuota": "Cuota de fraccionamiento", "parcial": "Pago parcial",
    "comprobante": "Comprobante", "orden": "Pedido de la página web", "egreso": "Egreso",
    "pago_egreso": "Pago de egresos", "deposito": "Depósito de ingresos",
}
_INGRESO = ("pago", "cuota", "parcial", "comprobante", "orden", "deposito")
TOLERANCIA = 0.005
VENTANA_DIAS = 10
DIAS_DOCUMENTO = 75   # un egreso sin fecha de pago se busca por su documento hasta 75 días antes del cargo

_CONFIG = "bancos_config"
REGLAS_INICIALES = [
    {"contiene": "COMIS.", "categoria": "Comisiones e impuestos bancarios", "accion": "categorizar"},
    {"contiene": "COM.MANTENIM", "categoria": "Comisiones e impuestos bancarios", "accion": "categorizar"},
    {"contiene": "ENVIO.EST.CTA", "categoria": "Comisiones e impuestos bancarios", "accion": "categorizar"},
    {"contiene": "IMPUESTO ITF", "categoria": "Comisiones e impuestos bancarios", "accion": "categorizar"},
    {"contiene": " MANT ", "categoria": "Comisiones e impuestos bancarios", "accion": "categorizar"},
    {"contiene": "DE COMPANIA PERUANA DE", "categoria": "Comisión de tarjetas (Niubiz)", "accion": "neto",
     "medio": "Niubiz, PAGO WEB, WooCommerce", "comision_max": 6},
    # Las ventas con American Express no las deposita Niubiz; el nombre llega con «Pagos recibidos» de Telecrédito
    {"contiene": "EXPRESSNET", "categoria": "Comisión de tarjetas (Niubiz)", "accion": "neto", "medio": "American Express", "comision_max": 7},
]
ACCIONES_REGLA = {"categorizar": "Clasificar solo (no hay registro en la plataforma)",
                  "neto": "Abono neto de comisión: junta una o varias compras con este medio y deja la diferencia "
                          "(comisión variable, hasta el % indicado) en la categoría"}


def asegurar_indices() -> None:
    for col, campos, opciones in (
        (estados_col, [("huella", 1)], {"unique": True}),
        (estados_col, [("cuenta", 1), ("desde", -1)], {}),
        (movimientos_col, [("cuenta", 1), ("clave", 1)], {"unique": True}),
        (movimientos_col, [("estado_id", 1), ("orden", 1)], {}),
        (movimientos_col, [("claves", 1)], {"unique": True, "sparse": True}),
        (movimientos_col, [("fecha", 1)], {}),
    ):
        try:
            col.create_index(campos, **opciones)
        except Exception as e:  # un índice que falla no debe impedir el resto
            print(f"[bancos] índice {campos}: {e}")
    bancos_niubiz.asegurar_indices()
    bancos_ordenantes.asegurar_indices()


# ── Configuración (reglas de descripción) ────────────────────────────────────

def get_reglas() -> list[dict]:
    def _leer():
        doc = db.config.find_one({"_id": _CONFIG})
        return (doc or {}).get("reglas") if doc and "reglas" in doc else [dict(r) for r in REGLAS_INICIALES]
    return catalogos._cached(_CONFIG, _leer)


def set_reglas(reglas: list) -> list[dict]:
    limpio = []
    for r in reglas or []:
        if not isinstance(r, dict):
            continue
        contiene = str(r.get("contiene") or "").upper()[:60]
        categoria = str(r.get("categoria") or "").strip()[:80]
        if not contiene.strip() or not categoria:
            continue
        accion = r.get("accion") if r.get("accion") in ACCIONES_REGLA else "categorizar"
        try:
            comision = min(max(float(r.get("comision_max") or 6), 0.1), 30.0)
        except (TypeError, ValueError):
            comision = 6.0
        limpio.append({"contiene": contiene, "categoria": categoria, "accion": accion,
                       "medio": str(r.get("medio") or "").strip()[:120] if accion == "neto" else "",
                       "comision_max": comision if accion == "neto" else None})
    db.config.update_one({"_id": _CONFIG}, {"$set": {"reglas": limpio}}, upsert=True)
    catalogos.invalidar()
    return limpio


def _regla_de(mov: dict) -> dict | None:
    texto = " " + (mov.get("descripcion") or "").upper() + " "
    # Una pasarela de tarjetas también se reconoce por quién depositó («EXPRESSNET»), si se cargó Pagos recibidos
    quien = " " + ((mov.get("ordenante") or {}).get("nombre") or "").upper() + " "
    return next((r for r in get_reglas() if r["contiene"] in texto or (r.get("accion") == "neto" and r["contiene"] in quien)), None)


def _aviso_de(mov: dict, regla: dict | None, cache: dict | None = None) -> dict | None:
    """El aviso o reporte de Niubiz de este abono; ninguno si lo deposita otra entidad (American Express, Diners)."""
    return None if tarjetas.redes_de(regla) else bancos_niubiz.aviso_de(mov, cache)


# ── Utilidades ───────────────────────────────────────────────────────────────

def _oid(x) -> ObjectId | None:
    x = str(x or "")
    return ObjectId(x) if ObjectId.is_valid(x) and x == x.lower() else None


def _ahora():
    return datetime.now(timezone.utc)


def _dias(a: str, b: str) -> int:
    try:
        return abs((date.fromisoformat(a[:10]) - date.fromisoformat(b[:10])).days)
    except (ValueError, TypeError):
        return 999


def _rango(fecha: str, antes: int, despues: int) -> tuple[str, str]:
    d = date.fromisoformat(fecha)
    return (d - timedelta(days=antes)).isoformat(), (d + timedelta(days=despues)).isoformat()


def clave_vinculo(tipo: str, rid: str, numero=None) -> str:
    return f"{tipo}:{rid}" + (f":{int(numero)}" if numero not in (None, "") else "")


def _nombre_producto(pago: dict, cache: dict | None = None) -> str:
    """Nombre del producto del pago (FK producto_id), del lote si la pantalla lo tiene."""
    from webapp import db as pdb
    lote = bancos_lote.de(cache)
    if not lote:
        return pdb.get_nombre_producto_de_pago(pago)
    prod = lote.por_id("productos", ObjectId(str(pago["producto_id"]))) if ObjectId.is_valid(str(pago.get("producto_id"))) else None
    return (prod or {}).get("nombre") or f"Cuota {pago.get('periodo', '')}".strip()


def _socio(member_id: str, cache: dict | None = None) -> dict:
    k = ("socio", member_id)
    if cache is not None and k in cache:
        return cache[k]
    lote = bancos_lote.de(cache)
    m = (lote.socio(member_id) if lote else
         db.members.find_one({"member_id": member_id}, {"apellidos": 1, "nombres": 1, "dni": 1}) or {})
    if cache is not None:
        cache[k] = m
    return m


def _nombre_socio(m: dict) -> str:
    return f"{(m.get('apellidos') or '').strip()} {(m.get('nombres') or '').strip()}".strip()


# ── Registros ligables: qué son, cuánto valen, si siguen vigentes ────────────

def registro(tipo: str, rid: str, numero=None, cache: dict | None = None) -> dict | None:
    """{tipo, id, numero, clave, claves, monto (+ingreso / −egreso), fecha, etiqueta, detalle, url, valido, motivo,
    member_id, dni} o None si no existe. `claves` = esta más las de los pagos que salda (comprobante, pedido).
    Con `cache` (un dict por pantalla) cada registro se lee una sola vez de la base."""
    if cache is None:
        return _registro_bd(tipo, rid, numero, None)
    k = ("registro", tipo, str(rid), None if numero in (None, "") else int(numero))
    if k not in cache:
        cache[k] = _registro_bd(tipo, rid, numero, cache)
    return dict(cache[k]) if cache[k] else None


def _registro_bd(tipo: str, rid: str, numero=None, cache: dict | None = None) -> dict | None:
    from webapp import db as pdb
    oid = _oid(rid)
    if not oid or tipo not in TIPOS_VINCULO:
        return None
    base = {"tipo": tipo, "id": rid, "numero": numero, "clave": clave_vinculo(tipo, rid, numero), "valido": True,
            "motivo": "", "member_id": "", "dni": ""}
    if tipo in ("pago", "cuota", "parcial"):
        p = bancos_lote.leer(cache, pdb.payments_col, oid)
        if not p:
            return None
        m = _socio(p.get("member_id"), cache)
        base.update(member_id=p.get("member_id") or "", dni=(m.get("dni") or "").strip(),
                    url=f"/members/{p.get('member_id')}", detalle=f"{p.get('member_id')} · período {p.get('periodo')}",
                    grupos=[f"socio:{p.get('member_id')}"] + ([f"empresa:{p['empresa_pagadora'].strip().lower()}"]
                                                            if p.get("empresa_pagadora") else []),
                    dueno=_nombre_socio(m) or p.get("member_id"))
        nombre = _nombre_socio(m) or p.get("member_id")
        if tipo == "pago":
            producto = _nombre_producto(p, cache) or "Cuota"
            if str(p.get("periodo") or "") not in producto:
                producto += f" {p.get('periodo')}"
            base.update(monto=pdb.monto_a_cobrar(p, cache), fecha=p.get("fecha_pago") or "",
                        etiqueta=f"{nombre} — {producto}", medio=p.get("medio_pago") or "", operacion=p.get("operacion") or "")
            if p.get("estado") != "pagado":
                base.update(valido=False, motivo="El pago ya no figura como pagado en Cobranzas.")
            _en_deposito(base, p.get("comprobante_id"), cache)
        else:
            lista = p.get("cuotas" if tipo == "cuota" else "pagos_parciales") or []
            fila = next((c for c in lista if str(c.get("numero")) == str(numero)), None)
            if not fila:
                return {**base, "monto": 0.0, "fecha": "", "etiqueta": f"{nombre} — {TIPOS_VINCULO[tipo]} {numero}",
                        "valido": False, "motivo": "Esa cuota o pago parcial ya no existe.", "claves": [base["clave"]]}
            base.update(monto=round(float(fila.get("monto") or 0), 2), fecha=fila.get("fecha_pago") or "",
                        etiqueta=f"{nombre} — {TIPOS_VINCULO[tipo].lower()} {numero} ({p.get('periodo')})",
                        medio=fila.get("medio_pago") or "", operacion=fila.get("operacion") or "")
            if tipo == "cuota" and fila.get("estado") != "pagado":
                base.update(valido=False, motivo="La cuota ya no figura como pagada.")
            _en_deposito(base, fila.get("comprobante_id"), cache)
        base["claves"] = [base["clave"]]
        return base
    if tipo == "comprobante":
        c = bancos_lote.leer(cache, pdb.comprobantes_col, oid)
        if not c:
            return None
        claves = [base["clave"]]
        for it in c.get("items") or []:
            pid, tp = it.get("payment_id"), it.get("tipo_pago")
            if pid and tp == "principal":
                claves.append(clave_vinculo("pago", pid))
            elif pid and tp in ("cuota", "parcial") and it.get("cuota_numero") is not None:
                claves.append(clave_vinculo(tp, pid, it.get("cuota_numero")))
            if it.get("orden_id"):      # el pedido web que cobró esta línea (p. ej. una entrada a un evento)
                claves.append(clave_vinculo("orden", str(it["orden_id"])))
        claves = sorted(set(claves))
        quien = c.get("empresa") or c.get("destinatario_nombre") or ""
        base.update(monto=round(float(c.get("monto_total") or 0) - float(c.get("monto_acreditado") or 0), 2),
                    fecha=c.get("fecha_pago") or c.get("fecha_emision") or "",
                    etiqueta=f"{c.get('numero') or 'Borrador'} — {quien}".strip(" —"), dni=c.get("destinatario_dni") or "",
                    detalle=f"{(c.get('tipo') or '').capitalize()} del {c.get('fecha_emision') or ''}",
                    url=f"/comprobantes?search={c.get('numero') or ''}", claves=sorted(set(claves)),
                    member_id=c.get("destinatario_id") or "", dueno=quien,
                    grupos=([f"empresa:{c['empresa'].strip().lower()}"] if c.get("empresa") else [])
                           + ([f"socio:{c['destinatario_id']}"] if c.get("destinatario_id") else []))
        if c.get("estado") == "anulado" or c.get("anulado_por_nc"):
            base.update(valido=False, motivo="El comprobante está anulado.")
        _en_deposito(base, rid, cache)
        base["cuotas_credito"] = len(forma_pago.cuotas_de(c)) if c.get("tipo") == "factura" else 0
        return base
    if tipo == "deposito":
        from webapp import ingresos
        lote = bancos_lote.de(cache)
        dep = bancos_lote.leer(cache, ingresos.depositos_col, oid)
        if not dep:
            return None
        partes = dep.get("partes") or []
        ids = sorted({p["comprobante_id"] for p in partes})
        comps = {str(c["_id"]): c for c in (
            [c for c in (lote.por_id("comprobantes", _oid(i)) for i in ids if _oid(i)) if c] if lote else
            pdb.comprobantes_col.find({"_id": {"$in": [_oid(i) for i in ids if _oid(i)]}},
                                      {"numero": 1, "items": 1, "empresa": 1, "destinatario_nombre": 1}))}
        claves = [base["clave"]]
        for cid in ids:   # solo reserva el comprobante (y sus pagos) si va entero en este depósito
            if (any(d["_id"] != oid for d in lote.depositos_vigentes_de(cid)) if lote else
                    ingresos.depositos_col.count_documents({"estado": "vigente", "partes.comprobante_id": cid,
                                                            "_id": {"$ne": oid}}, limit=1)):
                continue
            claves.append(clave_vinculo("comprobante", cid))
            for it in (comps.get(cid) or {}).get("items") or []:
                pid, tp = it.get("payment_id"), it.get("tipo_pago")
                if it.get("orden_id"):   # el pedido web que se cobró con ese comprobante
                    claves.append(clave_vinculo("orden", str(it["orden_id"])))
                if pid and tp == "principal":
                    claves.append(clave_vinculo("pago", pid))
                elif pid and tp in ("cuota", "parcial") and it.get("cuota_numero") is not None:
                    claves.append(clave_vinculo(tp, pid, it.get("cuota_numero")))
        numeros = [(comps.get(p["comprobante_id"]) or {}).get("numero") or "?" for p in partes]
        base.update(monto=round(float(dep.get("total") or 0), 2), comision=round(float(dep.get("comision") or 0), 2),
                    fecha=dep.get("fecha") or "", operacion=dep.get("operacion") or "",
                    etiqueta=f"Depósito N.º {dep.get('numero')} — " + (", ".join(numeros[:3]) + ("…" if len(numeros) > 3 else "")),
                    detalle=f"Operación {dep.get('operacion')} · " + ", ".join(numeros[:6]) + ("…" if len(numeros) > 6 else "")
                            + (f" · comisión {float(dep['comision']):,.2f}" if dep.get("comision") else ""),
                    # Un solo comprobante: directo a él; varios: Comprobantes busca por el N.º de operación del depósito
                    url=f"/comprobantes?search={quote(numeros[0] if len(set(numeros)) == 1 else str(dep.get('operacion') or ''))}",
                    claves=sorted(set(claves)),
                    medio=dep.get("medio") or "", dueno="")
        if dep.get("estado") != "vigente":
            base.update(valido=False, motivo="El depósito está anulado.")
        return base
    if tipo == "orden":
        o = bancos_lote.leer(cache, db.web_ordenes, oid)
        if not o:
            return None
        # Lo que el pedido salda en Cobranzas queda reservado con él: un pedido de empresa lo trae en `items`, uno de
        # una cuota en `payment_id` + `pago_aplicado` (así el mismo dinero no se concilia dos veces)
        claves = [base["clave"]] + [clave_vinculo("cuota" if i.get("cuota_numero") else "pago", i["payment_id"],
                                                  i.get("cuota_numero")) for i in o.get("items") or [] if i.get("payment_id")]
        ap = o.get("pago_aplicado") if isinstance(o.get("pago_aplicado"), dict) else {}
        if o.get("payment_id") and o.get("tipo") == "cuota":
            tp = ap.get("tipo_pago") or ("cuota" if o.get("cuota_numero") else "principal")
            claves.append(clave_vinculo({"principal": "pago"}.get(tp, tp), o["payment_id"],
                                        ap.get("numero") if tp in ("cuota", "parcial") else None))
        base.update(monto=round(float(o.get("monto") or 0), 2), fecha=o.get("fecha_pago") or "",
                    etiqueta=f"Pedido web {o.get('codigo') or rid[-6:]} — {o.get('nombre') or o.get('email') or ''}".strip(" —"),
                    detalle=f"Operación {o.get('operacion')}" if o.get("operacion") else "", operacion=o.get("operacion") or "",
                    url="/sitio/pagos", claves=sorted(set(claves)), member_id=o.get("member_id") or "",
                    medio=o.get("medio_pago") or (o.get("metodo") or {}).get("nombre") or "",
                    grupos=[f"socio:{o['member_id']}"] if o.get("member_id") else [], dueno=o.get("nombre") or "")
        if o.get("estado") != "confirmada":
            base.update(valido=False, motivo="El pedido web no está confirmado.")
        return base
    if tipo == "egreso":
        from webapp import egresos
        e = bancos_lote.leer(cache, egresos.egresos_col, oid)
        if not e:
            return None
        prov = bancos_lote.leer(cache, egresos.proveedores_col, _oid(e.get("proveedor_id"))) if e.get("proveedor_id") else None
        reemb = bancos_lote.leer(cache, egresos.proveedores_col, _oid(e.get("reembolsar_a_id"))) if e.get("reembolsar_a_id") else None
        base.update(monto=-egresos.a_pagar(e), fecha=e.get("fecha_pago") or e.get("fecha_documento") or "",
                    fecha_es_pago=bool(e.get("fecha_pago")),
                    etiqueta=f"Egreso N.º {e.get('numero')} — {e.get('concepto') or ''}",
                    detalle=(reemb or prov or {}).get("nombre") or "", url=f"/egresos/{rid}",
                    operacion=e.get("operacion") or "", claves=[base["clave"]],
                    grupos=([f"proveedor:{e['proveedor_id']}"] if e.get("proveedor_id") else [])
                           + ([f"proveedor:{e['reembolsar_a_id']}"] if e.get("reembolsar_a_id") else []),
                    dueno=(reemb or prov or {}).get("nombre") or "",
                    cuentas_destino=[re.sub(r"\D", "", (prov or {}).get(k) or "") for k in ("cuenta", "cci")]
                                    + [re.sub(r"\D", "", (reemb or {}).get(k) or "") for k in ("cuenta", "cci")])
        if e.get("estado") == "anulado":
            base.update(valido=False, motivo="El egreso está anulado.")
        elif e.get("pago_id"):
            pg = bancos_lote.leer(cache, egresos.pagos_col, _oid(e["pago_id"]), {"numero": 1}) or {}
            base.update(valido=False, motivo=f"Está en el pago de egresos N.º {pg.get('numero', '?')}: liga ese pago.")
        elif e.get("estado") != "pagado":
            base["motivo"] = "En Egresos aún no está marcado como pagado."
        return base
    if tipo == "pago_egreso":
        from webapp import egresos
        pg = bancos_lote.leer(cache, egresos.pagos_col, oid)
        if not pg:
            return None
        ids = pg.get("egreso_ids") or []
        base.update(monto=-round(float(pg.get("total") or 0) + float(pg.get("comision") or 0), 2), fecha=pg.get("fecha") or "",
                    fecha_es_pago=True, operacion=pg.get("operacion") or "",
                    etiqueta=f"Pago de egresos N.º {pg.get('numero')} — {pg.get('beneficiario') or ''}".strip(" —"),
                    detalle=f"Operación {pg.get('operacion')} · {len(ids)} egreso(s)"
                            + (f" · comisión {float(pg['comision']):,.2f}" if pg.get("comision") else ""),
                    url=(f"/egresos/{ids[0]}" if len(ids) == 1 else f"/egresos?vista=todos&buscar={quote(str(pg.get('operacion') or ''))}"),
                    claves=[base["clave"]] + [clave_vinculo("egreso", i) for i in ids],
                    grupos=[pg["beneficiario_clave"]] if pg.get("beneficiario_clave") else [], dueno=pg.get("beneficiario") or "")
        if pg.get("estado") != "vigente":
            base.update(valido=False, motivo="El pago de egresos está anulado.")
        return base
    return None


def _en_deposito(base: dict, comprobante_id, cache) -> None:
    """Un comprobante (o el pago que salda) que ya está en un depósito de ingresos se liga por su depósito."""
    if not comprobante_id or not base.get("valido"):
        return
    from webapp import ingresos
    lote = bancos_lote.de(cache)
    dep = (next(iter(lote.depositos_vigentes_de(comprobante_id)), None) if lote
           else ingresos.deposito_de(str(comprobante_id), cache))
    if dep:
        base.update(valido=False, motivo=f"Está en el depósito N.º {dep['numero']} (operación {dep['operacion']}): liga ese depósito.")


def _ya_conciliadas(claves: list, excepto=None, cache: dict | None = None) -> set:
    lote = bancos_lote.de(cache)
    if lote:
        return {k for k in claves if lote.movimientos_de_clave(k) - {excepto}}
    q = {"claves": {"$in": list(claves)}}
    if excepto:
        q["_id"] = {"$ne": excepto}
    usadas = set()
    for m in movimientos_col.find(q, {"claves": 1}):
        usadas |= set(m.get("claves") or [])
    return usadas & set(claves)


# ── Candidatos y sugerencias ─────────────────────────────────────────────────

def _candidatos(mov: dict, regla: dict | None = None, cache: dict | None = None) -> list[dict]:
    """Registros que podrían ser este movimiento (sin los ya conciliados en otro movimiento)."""
    from webapp import db as pdb
    out: list[dict] = []
    neto = bool(regla and regla.get("accion") == "neto")
    desde, hasta = _rango(mov["fecha"], 20 if neto else VENTANA_DIAS, 2 if neto else VENTANA_DIAS)
    lote = bancos_lote.de(cache)
    if lote:
        out = _candidatos_del_lote(mov, neto, desde, hasta, lote, cache)
    elif mov["monto"] > 0:
        for p in pdb.payments_col.find({"$or": [{"fecha_pago": {"$gte": desde, "$lte": hasta}},
                                                {"cuotas.fecha_pago": {"$gte": desde, "$lte": hasta}},
                                                {"pagos_parciales.fecha_pago": {"$gte": desde, "$lte": hasta}}]},
                                       {"_id": 1, "fecha_pago": 1, "cuotas": 1, "pagos_parciales": 1, "estado": 1}):
            pid = str(p["_id"])
            if desde <= (p.get("fecha_pago") or "") <= hasta and not p.get("cuotas") and not p.get("pagos_parciales"):
                out.append(registro("pago", pid, cache=cache))
            for c in p.get("cuotas") or []:
                if desde <= (c.get("fecha_pago") or "") <= hasta:
                    out.append(registro("cuota", pid, c.get("numero"), cache))
            for c in p.get("pagos_parciales") or []:
                if desde <= (c.get("fecha_pago") or "") <= hasta:
                    out.append(registro("parcial", pid, c.get("numero"), cache))
        if not neto:
            for c in pdb.comprobantes_col.find(
                    {"tipo": {"$ne": "nota_credito"}, "estado": {"$nin": ["anulado", "pre_registrado"]},
                     "$or": [{"fecha_pago": {"$gte": desde, "$lte": hasta}},
                             {"fecha_pago": {"$in": ["", None]}, "fecha_emision": {"$gte": desde, "$lte": hasta}}]},
                    {"_id": 1}):
                out.append(registro("comprobante", str(c["_id"]), cache=cache))
            for o in db.web_ordenes.find({"estado": "confirmada", "fecha_pago": {"$gte": desde, "$lte": hasta}}, {"_id": 1}):
                out.append(registro("orden", str(o["_id"]), cache=cache))
        from webapp import ingresos
        for dep in ingresos.depositos_col.find({"estado": "vigente", "fecha": {"$gte": desde, "$lte": hasta}}, {"_id": 1}):
            out.append(registro("deposito", str(dep["_id"]), cache=cache))
        out += _por_operacion_ingresos(mov, cache)
    else:
        from webapp import egresos
        # Sin fecha de pago (importados de la hoja o por reembolsar): el documento es anterior a la transferencia,
        # a veces por semanas (se reembolsa en grupo a quien pagó por IPIDET)
        doc_desde, doc_hasta = _rango(mov["fecha"], DIAS_DOCUMENTO, 3)
        for e in egresos.egresos_col.find({"estado": {"$ne": "anulado"}, "pago_id": {"$exists": False},
                                           "$or": [{"fecha_pago": {"$gte": desde, "$lte": hasta}},
                                                   {"fecha_pago": {"$in": [None, ""]},
                                                    "fecha_documento": {"$gte": doc_desde, "$lte": doc_hasta}},
                                                   {"estado": "aprobado"}]}, {"_id": 1}):
            out.append(registro("egreso", str(e["_id"]), cache=cache))
        op = bancos_bcp.normal_operacion(mov.get("operacion"))
        for pg in egresos.pagos_col.find({"estado": "vigente", "$or": [{"fecha": {"$gte": desde, "$lte": hasta}}]
                                          + ([{"operacion_n": op}] if op else [])}, {"_id": 1}):
            out.append(registro("pago_egreso", str(pg["_id"]), cache=cache))
    out = [r for r in out if r and r["valido"] and r["monto"]]
    if neto and regla.get("medio"):   # uno o varios medios separados por comas (p. ej. «Niubiz, PAGO WEB»)
        medios = [x.strip().lower() for x in regla["medio"].split(",") if x.strip()]
        out = [r for r in out if r["tipo"] == "deposito" or any(x in (r.get("medio") or "").lower() for x in medios)]
    vistos, unicos = set(), []
    for r in out:   # un mismo registro puede llegar por la fecha y por la operación
        if r["clave"] not in vistos:
            vistos.add(r["clave"])
            unicos.append(r)
    usadas = _ya_conciliadas([k for r in unicos for k in r["claves"]], excepto=mov.get("_id"), cache=cache)
    return [r for r in unicos if not (set(r["claves"]) & usadas)]


def _candidatos_del_lote(mov: dict, neto: bool, desde: str, hasta: str, lote, cache: dict) -> list[dict]:
    """Los mismos candidatos que las consultas de `_candidatos`, filtrados en memoria. Si cambias un filtro allá,
    cámbialo aquí (tests/test_bancos_lote.py compara los dos caminos)."""
    en, out = bancos_lote.entre, []
    if mov["monto"] > 0:
        for p in lote.todos("payments"):
            pid = str(p["_id"])
            if en(p.get("fecha_pago"), desde, hasta) and not p.get("cuotas") and not p.get("pagos_parciales"):
                out.append(registro("pago", pid, cache=cache))
            for tipo, lista in (("cuota", p.get("cuotas") or []), ("parcial", p.get("pagos_parciales") or [])):
                out += [registro(tipo, pid, c.get("numero"), cache) for c in lista if en(c.get("fecha_pago"), desde, hasta)]
        if not neto:
            for c in lote.todos("comprobantes"):
                if (c.get("tipo") != "nota_credito" and c.get("estado") not in ("anulado", "pre_registrado")
                        and en(c.get("fecha_pago") or c.get("fecha_emision"), desde, hasta)):
                    out.append(registro("comprobante", str(c["_id"]), cache=cache))
            for o in lote.todos("web_ordenes"):
                if o.get("estado") == "confirmada" and en(o.get("fecha_pago"), desde, hasta):
                    out.append(registro("orden", str(o["_id"]), cache=cache))
        for dep in lote.todos("ingresos_depositos"):
            if dep.get("estado") == "vigente" and en(dep.get("fecha"), desde, hasta):
                out.append(registro("deposito", str(dep["_id"]), cache=cache))
        return out + _por_operacion_ingresos(mov, cache)
    doc_desde, doc_hasta = _rango(mov["fecha"], DIAS_DOCUMENTO, 3)
    # Empatados en puntaje, primero el documento más reciente
    for e in sorted(lote.todos("egresos"), key=lambda e: e.get("fecha_documento") or "", reverse=True):
        if e.get("estado") == "anulado" or "pago_id" in e:
            continue
        if (en(e.get("fecha_pago"), desde, hasta) or e.get("estado") == "aprobado"
                or (e.get("fecha_pago") in (None, "") and en(e.get("fecha_documento"), doc_desde, doc_hasta))):
            out.append(registro("egreso", str(e["_id"]), cache=cache))
    op = bancos_bcp.normal_operacion(mov.get("operacion"))
    for pg in lote.todos("egresos_pagos"):
        if pg.get("estado") == "vigente" and (en(pg.get("fecha"), desde, hasta) or (op and pg.get("operacion_n") == op)):
            out.append(registro("pago_egreso", str(pg["_id"]), cache=cache))
    return out


def _por_operacion_ingresos(mov: dict, cache: dict | None) -> list[dict]:
    """Pagos, cuotas, pagos parciales y pedidos web que guardan el N.º de operación de este abono (sin importar la
    fecha): la llave exacta con el estado de cuenta."""
    from webapp import db as pdb
    op = bancos_bcp.normal_operacion(mov.get("operacion"))
    if not op:
        return []
    # «[0-9]*»: el registro puede guardar los 7 dígitos de la descarga del BCP (normal_operacion compara los últimos 6)
    rx = {"$regex": f"^[^0-9A-Za-z]*[0-9]*{re.escape(op)}$", "$options": "i"}
    out = []
    lote = bancos_lote.de(cache)
    for p in lote.todos("payments") if lote else pdb.payments_col.find(
            {"$or": [{"operacion": rx}, {"cuotas.operacion": rx}, {"pagos_parciales.operacion": rx}]},
            {"operacion": 1, "cuotas": 1, "pagos_parciales": 1}):
        pid = str(p["_id"])
        if bancos_bcp.normal_operacion(p.get("operacion")) == op:
            out.append(registro("pago", pid, cache=cache))
        for tipo, lista in (("cuota", p.get("cuotas") or []), ("parcial", p.get("pagos_parciales") or [])):
            out += [registro(tipo, pid, c.get("numero"), cache) for c in lista if bancos_bcp.normal_operacion(c.get("operacion")) == op]
    for o in ([o for o in lote.todos("web_ordenes") if o.get("estado") == "confirmada" and isinstance(o.get("operacion"), str)
               and re.search(rx["$regex"], o["operacion"], re.I)] if lote else
              db.web_ordenes.find({"estado": "confirmada", "operacion": rx}, {"_id": 1})):
        out.append(registro("orden", str(o["_id"]), cache=cache))
    from webapp import ingresos
    for dep in ([d for d in lote.todos("ingresos_depositos") if d.get("estado") == "vigente" and d.get("operacion_n") == op]
                if lote else ingresos.depositos_col.find({"estado": "vigente", "operacion_n": op}, {"_id": 1})):
        out.append(registro("deposito", str(dep["_id"]), cache=cache))
    return [r for r in out if r]


def _por_llave(mov: dict, cands: list[dict]) -> dict | None:
    """La sugerencia que sale de una llave exacta: los registros con el N.º de operación del movimiento. Vale solo si
    suman el monto del banco al céntimo; si no, no hay llave (lo ve una persona)."""
    op = bancos_bcp.normal_operacion(mov.get("operacion"))
    if not op:
        return None
    regs = [r for r in cands if bancos_bcp.normal_operacion(r.get("operacion")) == op
            and bancos_bcp.fechas_cercanas(r.get("fecha"), mov["fecha"], bancos_bcp.DIAS_LLAVE)]   # los mismos 6 dígitos de otro año son otra operación
    contenidas = {k for r in regs for k in r["claves"] if k != r["clave"]}   # el pago de egresos o el depósito ya incluyen los suyos
    regs = [r for r in regs if r["clave"] not in contenidas]
    comision = round(sum(float(r.get("comision") or 0) for r in regs), 2)
    if not regs or abs(round(sum(abs(r["monto"]) for r in regs) - comision, 2) - abs(mov["monto"])) >= TOLERANCIA:
        return None
    categoria = ""
    if comision:   # la comisión del depósito necesita su categoría: la de la regla del abono (p. ej. Niubiz)
        regla = _regla_de(mov)
        categoria = (regla or {}).get("categoria") or ""
        if categoria not in catalogos.get_catalogo("categorias_movimiento_banco"):
            return None
    return {"vinculos": regs, "puntaje": 100, "por_llave": True, "diferencia": comision, "categoria": categoria,
            "razones": [f"N.º de operación {mov.get('operacion')} guardado en la plataforma, mismo monto"
                        + (f" (menos comisión {comision:,.2f})" if comision else "")]}


def _puntaje(mov: dict, r: dict, neto: bool) -> tuple[int, list[str]]:
    razones, pts = [], 0
    monto, valor = abs(mov["monto"]), abs(r["monto"])
    if abs(monto - valor) < TOLERANCIA:
        pts += 50
        razones.append("mismo monto")
    elif neto and valor > monto and (valor - monto) <= valor * 0.06:
        pts += 30
        razones.append(f"monto menos comisión de {valor - monto:,.2f}")
    else:
        return 0, []
    dni = bancos_bcp.dni_depositante(mov.get("descripcion"))
    if dni and r.get("dni") and dni.lstrip("0") == re.sub(r"\D", "", r["dni"]).lstrip("0"):
        pts += 45
        razones.append("DNI del depositante")
    cta = bancos_bcp.cuenta_destino(mov.get("descripcion"))
    if cta and any(c and cta[0] in c and cta[1].lstrip("0") in c for c in r.get("cuentas_destino") or []):
        pts += 45
        razones.append("cuenta destino del proveedor")
    if mov.get("operacion") and r.get("operacion") and mov["operacion"].lstrip("0") == str(r["operacion"]).lstrip("0") \
            and bancos_bcp.fechas_cercanas(r.get("fecha"), mov["fecha"], bancos_bcp.DIAS_LLAVE):
        pts += 45
        razones.append("número de operación")
    d = _dias(mov["fecha"], r.get("fecha") or "")
    pts -= _castigo_fecha(d, neto, r.get("fecha_es_pago", True))
    razones.append("mismo día" if d == 0 else (f"{d} día(s) de diferencia" if d < 999 else "sin fecha"))
    return pts, razones


def _castigo_fecha(d: int, neto: bool, fecha_es_pago: bool = True) -> int:
    """Puntos que se restan por la distancia en días. Una pasarela liquida días después; un egreso sin fecha de pago
    se compara con su documento, que suele ser semanas anterior a la transferencia."""
    if d >= 999:
        return 40
    if neto:
        return max(d - 3, 0)
    if not fecha_es_pago:
        return min(max(d - 15, 0), 20)
    return min(d, 30) * 2


def sugerencias(mov: dict, cache: dict | None = None, maximo: int = 4) -> list[dict]:
    """[{vinculos: [registro…], puntaje, razones, diferencia, categoria}] de mejor a peor."""
    if mov["monto"] == 0:
        return []
    regla = _regla_de(mov)
    if regla and regla["accion"] == "categorizar":
        return []
    neto = bool(regla and regla["accion"] == "neto")
    cands = _candidatos(mov, regla, cache)
    redes = tarjetas.redes_de(regla) if neto else ()
    aviso = _aviso_de(mov, regla, cache) if neto else None
    grupo = [] if aviso or not neto or redes else tarjetas.grupo_de(mov["fecha"], _con_lote(cache), abono=mov["monto"])
    if aviso:   # con el reporte o el correo de Niubiz se sabe la venta bruta: sin adivinar la comisión
        return _sugerencias_con_aviso(mov, cands, regla, aviso, cache)[:maximo]
    llave = _por_llave(mov, cands)
    if llave:
        return [llave]
    if redes:   # solo sus ventas; sin ellas, lo busca una persona («Ventas con tarjeta cerca de esta fecha»)
        grupo = tarjetas.grupo_de_otra_red(mov["fecha"], mov["monto"], regla, _con_lote(cache))
        return [_sugerencia_de_grupo(mov, grupo, regla, f"pagadas con {regla['medio']}; la comisión está dentro de lo habitual")
                ] if grupo and all(v["ligable"] for v in grupo) else []
    if mov["monto"] > 0 and not neto:
        llave = _por_constancia(mov, cache) or _por_documento(mov, cache)
        if llave:
            return [llave]
        return _sugerencias_de_abono(mov, cands, cache)[:maximo]
    res = []
    if grupo and all(v["ligable"] for v in grupo):
        res.append(_sugerencia_de_grupo(mov, grupo, regla, "Niubiz no envió aviso; la comisión está dentro de lo habitual"))
    for r in cands:
        pts, razones = _puntaje(mov, r, neto)
        if pts > 0:
            dif = round(abs(r["monto"]) - abs(mov["monto"]), 2)
            res.append({"vinculos": [r], "puntaje": pts, "razones": razones, "diferencia": dif,
                        "categoria": regla["categoria"] if neto and dif else ""})
    # El pago y el comprobante que lo salda son el mismo dinero: se propone solo el comprobante (que reserva el pago)
    contenidas = {k for s in res for k in s["vinculos"][0]["claves"][1:]}
    res = [s for s in res if s["vinculos"][0]["clave"] not in contenidas]
    if neto or not any(abs(s["diferencia"]) < TOLERANCIA for s in res):
        res += _combinaciones(mov, cands, regla)
    # Una misma combinación puede salir por dos caminos: se deja la de mejor puntaje
    vistas, unicas = set(), []
    for s in sorted(res, key=lambda s: -s["puntaje"]):
        firma = frozenset(v["clave"] for v in s["vinculos"])
        if firma not in vistas:
            vistas.add(firma)
            unicas.append(s)
    return unicas[:maximo]


def _por_constancia(mov: dict, cache: dict | None) -> dict | None:
    """Llave: los comprobantes por cruzar que tienen anotada, de la constancia de quien pagó, la operación de este abono.
    Vale solo si lo anotado suma el abono al céntimo y no hay otro abono pendiente con esa operación y ese monto."""
    cx = cruce.con_lote(cache)
    filas = []
    for f in cruce.fichas(cx):
        x = cruce.por_constancia(mov, f) if f["libre"] and f["constancias"] else None
        if x:
            filas.append({**cruce._fila(f, cruce.comparar(mov, f), mov), "monto": round(min(float(x["monto"]), f["falta"]), 2), "numero": None,
                          "etiqueta": f"{f['numero_doc']} — {f['cliente']}".strip(" —")})
    if not filas or abs(round(sum(f["monto"] for f in filas), 2) - mov["monto"]) >= TOLERANCIA:
        return None
    ops = cruce.operaciones_de(mov)
    iguales = [m for m in cx["lote"].todos("bancos_movimientos") if abs((m.get("monto") or 0) - mov["monto"]) < TOLERANCIA
               and cruce.operaciones_de(m) & ops and _dias(m["fecha"], mov["fecha"]) <= 45
               and (m.get("conciliacion") or {}).get("estado") != "conciliado" and str(m["_id"]) != str(mov.get("_id"))]
    if iguales:
        return None
    return {"vinculos": filas, "puntaje": 100, "por_llave": True, "fuerte": True, "diferencia": 0.0, "categoria": "",
            "razones": [f"operación {mov.get('operacion')} anotada de su constancia, mismo monto"]}


def _por_documento(mov: dict, cache: dict | None) -> dict | None:
    """Llave: quien pagó escribió en Telecrédito el N.º de la factura, su RUC es el de esa factura y el monto es justo lo
    que falta depositar. Las tres cosas a la vez; si falta una, lo decide una persona."""
    ruc = (mov.get("ordenante") or {}).get("ruc")
    if not ruc:
        return None
    filas = [f for f in cruce.fichas(cruce.con_lote(cache)) if f["libre"] and f["ruc"] == ruc and cruce.documento_es(mov, f["numero_doc"])
             and abs(f["falta"] - mov["monto"]) < TOLERANCIA]
    if len(filas) != 1:
        return None
    f = filas[0]
    return {"vinculos": [{**cruce._fila(f, cruce.comparar(mov, f), mov), "numero": None, "etiqueta": f"{f['numero_doc']} — {f['cliente']}"}],
            "puntaje": 100, "por_llave": True, "fuerte": True, "diferencia": 0.0, "categoria": "",
            "razones": [f"quien pagó puso el N.º {f['numero_doc']}, mismo RUC y mismo monto"]}


def _sugerencias_de_abono(mov: dict, cands: list, cache: dict | None) -> list[dict]:
    """Para un abono sin llave: los comprobantes que pueden ser (`cruce`: quién pagó, N.º de factura, monto, fecha) y lo
    que aún no tiene comprobante. `fuerte` = algo del banco dice quién pagó; sin eso solo coincide el monto, que se
    repite mucho, y la pantalla lo muestra como lista para elegir y no como «la» sugerencia."""
    cx = cruce.con_lote(cache)
    lote = cx["lote"]
    res = []
    def una(filas, puntaje, razones, fuerte):
        total = round(sum(f["monto"] for f in filas), 2)
        res.append({"vinculos": [{**f, "numero": None, "etiqueta": f"{f['numero_doc']} — {f['cliente']}".strip(" —")} for f in filas],
                    "puntaje": puntaje, "razones": razones, "fuerte": fuerte, "diferencia": round(total - mov["monto"], 2), "categoria": ""})
    filas = cruce.comprobantes_para(mov, cx)
    identificados = [f for f in filas if f["identidad"] >= cruce.IDENTIDAD]
    # Sin identificar a quien pagó, uno solo con ese monto y esa fecha de pago registrada también vale como sugerencia
    # (o el único de ese monto que dice venir del mismo banco, en fechas cercanas)
    posibles = [f for f in filas if f["exacto"] and not f["tarjeta"] and f["banco"] is not False]
    del_banco = [f for f in posibles if f["banco"] and f["puntos"] >= 60]
    al_dia = [f["clave"] for f in del_banco] if len(del_banco) == 1 else [f["clave"] for f in del_banco or posibles if f["al_dia"]]
    for f in filas:
        if f["exacto"] or f["falta"] > mov["monto"]:
            una([f], f["puntos"], f["razones"], f["identidad"] >= cruce.IDENTIDAD or (not identificados and al_dia == [f["clave"]]))
    # Quien pagó tiene varios comprobantes por cruzar que juntos suman el abono
    if len(identificados) > 1 and not any(f["exacto"] for f in identificados):
        for combo, _ in _subconjuntos([{**f, "monto": f["falta"], "claves": [f["clave"]]} for f in identificados[:12]],
                                      lambda t: abs(t - mov["monto"]) < TOLERANCIA, max_tam=6)[:2]:
            una(combo, max(f["puntos"] for f in combo) + 30,
                [f"{len(combo)} comprobantes de quien pagó suman el abono"] + combo[0]["razones"][:1], True)
    # Pagos, pedidos y depósitos sin un comprobante que los represente (lo cobrado con tarjeta llega en otro abono)
    medios = cruce._medios_tarjeta()
    con_comp, sueltos = {f["id"] for f in cruce.fichas(cx)}, []
    for r in cands:
        if r["tipo"] == "comprobante" or any((r.get("medio") or "").lower().find(m) >= 0 for m in medios):
            continue
        if r["tipo"] in ("pago", "cuota", "parcial"):
            p = lote.por_id("payments", _oid(r["id"])) or {}
            fila = p if r["tipo"] == "pago" else next((x for x in p.get("cuotas" if r["tipo"] == "cuota" else "pagos_parciales") or []
                                                       if str(x.get("numero")) == str(r.get("numero"))), {})
            if str(fila.get("comprobante_id") or "") in con_comp:
                continue
        sueltos.append(r)
        pts, razones = _puntaje(mov, r, False)
        if pts > 0:
            res.append({"vinculos": [r], "puntaje": pts, "razones": razones, "fuerte": "DNI del depositante" in razones,
                        "diferencia": 0.0, "categoria": ""})
    if not any(s["fuerte"] for s in res):   # p. ej. un socio que pagó dos años en una transferencia
        res += [{**s, "fuerte": "DNI del depositante" in s["razones"]} for s in _combinaciones(mov, sueltos, None, solo_dueno=True)]
    contenidas = {k for s in res for v in s["vinculos"] for k in (v.get("claves") or [])[1:]}
    res = [s for s in res if s["vinculos"][0]["clave"] not in contenidas]
    return sorted(res, key=lambda s: (not s["fuerte"], -s["puntaje"]))


def _con_lote(cache: dict | None) -> dict:
    cache = cache if cache is not None else {}
    cache.setdefault("lote", bancos_lote.Lote())
    return cache


def _sugerencia_de_grupo(mov: dict, grupo: list[dict], regla: dict, sustento: str, aviso_id: str = "") -> dict:
    """Todas las ventas con tarjeta que faltaba depositar de esos días (`tarjetas.grupo_de`): un clic, no se liga sola."""
    dias = sorted({v["fecha"] for v in grupo})
    rango = " al ".join(f"{d[8:]}/{d[5:7]}" for d in dict.fromkeys((dias[0], dias[-1])))
    sin_id = sum(1 for v in grupo if not v["id_niubiz"])
    return {"vinculos": [v["registro"] for v in grupo], "puntaje": 100, "categoria": regla["categoria"],
            "diferencia": round(sum(v["monto"] for v in grupo) - abs(mov["monto"]), 2),
            "razones": [f"son todas las ventas con tarjeta por depositar del {rango} ({len(grupo)})", sustento]
                       + ([f"{sin_id} sin ID de Niubiz anotado"] if sin_id else []),
            **({"aviso_id": aviso_id} if aviso_id else {})}


def _registros_de_venta(v: dict, cache: dict | None) -> list[dict]:
    """El registro de una venta de Niubiz, solo por llaves exactas (nunca por socio, fecha o monto parecido):
    1. Página web propia: el pedido cuya pasarela guarda ese ID Operación (`pasarela.transaccion`).
    2. WordPress (mientras exista): el pago marcado con su pedido (`pagado_por: WC#…`); el pedido se unió a la venta por
       su Transaction ID. Si ese pago tiene comprobante por el mismo monto, se liga el comprobante (lo que entró).
    3. El pago, cuota o parcial que tiene ese ID Operación completo escrito en su «N.º de operación»."""
    from webapp import db as pdb
    lote = bancos_lote.de(cache)
    if v.get("id_operacion"):
        o = (next((x for x in lote.todos("web_ordenes")
                   if (x.get("pasarela") or {}).get("transaccion") == v["id_operacion"]), None) if lote else
             db.web_ordenes.find_one({"pasarela.transaccion": v["id_operacion"]}, {"_id": 1}))
        if o:
            r = registro("orden", str(o["_id"]), cache=cache)
            return [r] if r and r["valido"] else []
    out = []
    proy = {"pagado_por": 1, "cuotas": 1, "pagos_parciales": 1, "estado": 1}
    def agregar(p, tag=None):
        if not p.get("cuotas") and not p.get("pagos_parciales") and (not tag or p.get("pagado_por") == tag):
            out.append(registro("pago", str(p["_id"]), cache=cache))
        for tipo, lista in (("cuota", p.get("cuotas") or []), ("parcial", p.get("pagos_parciales") or [])):
            for c in lista:
                if not tag or c.get("pagado_por") == tag:
                    out.append(registro(tipo, str(p["_id"]), c.get("numero"), cache))
    if v.get("wc_pedido"):
        tag = f"WC#{v['wc_pedido']}"
        proy["comprobante_id"] = 1
        for p in ([p for p in lote.todos("payments") if p.get("pagado_por") == tag
                   or any(c.get("pagado_por") == tag for c in (p.get("cuotas") or []) + (p.get("pagos_parciales") or []))]
                  if lote else pdb.payments_col.find({"$or": [{"pagado_por": tag}, {"cuotas.pagado_por": tag},
                                                              {"pagos_parciales.pagado_por": tag}]}, proy)):
            antes = len(out)
            agregar(p, tag)
            # El comprobante de ese pago dice lo que entró (p. ej. 780 aunque el producto del pago valga 350)
            if p.get("comprobante_id") and len(out) == antes + 1 and out[-1] and out[-1]["tipo"] == "pago":
                c = registro("comprobante", p["comprobante_id"], cache=cache)
                if c and c["valido"] and abs(abs(c["monto"]) - v["importe"]) < TOLERANCIA:
                    out[-1] = c
    if not out and v.get("id_operacion"):
        idop = v["id_operacion"]
        for p in ([p for p in lote.todos("payments") if any((x.get("operacion") or "") == idop for x in
                                                            [p] + (p.get("cuotas") or []) + (p.get("pagos_parciales") or []))]
                  if lote else pdb.payments_col.find({"$or": [{"operacion": idop}, {"cuotas.operacion": idop},
                                                              {"pagos_parciales.operacion": idop}]},
                                                     {"operacion": 1, "cuotas": 1, "pagos_parciales": 1})):
            if p.get("operacion") == idop:
                out.append(registro("pago", str(p["_id"]), cache=cache))
            for tipo, lista in (("cuota", p.get("cuotas") or []), ("parcial", p.get("pagos_parciales") or [])):
                out += [registro(tipo, str(p["_id"]), c.get("numero"), cache) for c in lista if c.get("operacion") == idop]
    return [r for r in out if r and r["valido"]]


def pista_venta(v: dict, cache: dict | None) -> dict:
    """Para una venta de Niubiz sin pago en la plataforma: qué hay que corregir y dónde ({texto, url})."""
    from webapp import db as pdb
    if not v.get("wc_pedido"):
        return {"texto": f"Ningún pedido (de la página web o de WordPress) guarda el ID de operación {v.get('id_operacion') or '—'}.",
                "url": "/sitio/pagos"}
    if not v.get("member_id"):
        quien = v.get("wc_nombre") or v.get("wc_email") or "quien pagó"
        return {"texto": f"Pedido #{v['wc_pedido']} de {quien} ({v.get('wc_email') or 'sin correo'}): ese correo no está en ninguna ficha de socio.",
                "url": "/wc-orders"}
    socio = _nombre_socio(_socio(v["member_id"], cache)) or v["member_id"]
    productos = " ".join(v.get("wc_productos") or [])
    anio = (re.search(r"20\d{2}", productos) or [None])[0]
    lote = bancos_lote.de(cache)
    pagos = ([p for p in lote.todos("payments") if p.get("member_id") == v["member_id"] and (not anio or p.get("periodo") == anio)]
             if lote else list(pdb.payments_col.find({"member_id": v["member_id"], **({"periodo": anio} if anio else {})}, {"periodo": 1})))
    url = f"/billing?search={v['member_id']}"
    if not pagos:
        return {"texto": f"Pedido #{v['wc_pedido']} de {socio}: no tiene el pago {anio or ''} en Cobranzas.".replace("  ", " "), "url": url}
    r = registro("pago", str(pagos[0]["_id"]), cache=cache)
    if r and abs(abs(r["monto"]) - v["importe"]) >= TOLERANCIA:
        if re.search(r"fraccion", productos, re.I):
            return {"texto": f"Pedido #{v['wc_pedido']} de {socio}: es una cuota de fraccionamiento ({productos}); "
                             f"registra la cuota en Cobranzas.", "url": url}
        return {"texto": f"Pedido #{v['wc_pedido']} de {socio} ({productos}): pagó {v['importe']:,.2f} y en Cobranzas el pago "
                         f"{r.get('detalle', '').split('período ')[-1]} figura por {abs(r['monto']):,.2f}. Si fue con descuento "
                         f"(p. ej. pronto pago), regístralo en el pago.", "url": url}
    return {"texto": f"Pedido #{v['wc_pedido']} de {socio}: ningún pago de Cobranzas está marcado con ese pedido (WC#{v['wc_pedido']}), "
                     f"ya está conciliado con otro movimiento o no figura como pagado. Vincula el pedido en Pedidos de WordPress.",
            "url": "/wc-orders"}


def pares_de_aviso(mov: dict, aviso: dict, cands: list, cache: dict | None) -> list[tuple[dict, dict | None]]:
    """Cada venta del reporte de Niubiz con su registro, solo por llaves (`_registros_de_venta`). La que no tiene llave
    queda sin registro: lo resuelve una persona (nada por fecha ni monto)."""
    conciliadas = _ya_conciliadas([k for v in aviso.get("detalle") or [] for r in _registros_de_venta(v, cache) for k in r["claves"]]
                                  + [k for r in cands for k in r["claves"]], excepto=mov.get("_id"), cache=cache)
    usados, pares = set(), []
    for v in aviso.get("detalle") or []:
        r = next((x for x in _registros_de_venta(v, cache)
                  if x["clave"] not in usados and not (set(x["claves"]) & conciliadas)), None)
        if r:
            usados.add(r["clave"])
        pares.append([v, r])
    return [tuple(p) for p in pares]


def _sugerencias_con_aviso(mov: dict, cands: list, regla: dict, aviso: dict, cache: dict | None = None) -> list[dict]:
    """Abono de Niubiz con su correo: las compras con tarjeta deben sumar exactamente las ventas del aviso, y la
    diferencia con el banco es exactamente comisión + IGV + cargo anterior."""
    objetivo = aviso["ventas"]
    def exacto(t):
        return abs(t - objetivo) < TOLERANCIA
    # Niubiz abona las ventas del día anterior (o del fin de semana): se mide la distancia a ese día
    ref = (date.fromisoformat(aviso["fecha"]) - timedelta(days=1)).isoformat()
    holgura = 3 if aviso.get("ventas_de") == "fin de semana" else 1
    def sugerencia(combo, base, razon):
        d = max(_dias(ref, r.get("fecha") or "") for r in combo)
        total = round(sum(abs(r["monto"]) for r in combo), 2)
        razones = [razon, f"aviso de Niubiz del {aviso['fecha'][8:]}/{aviso['fecha'][5:7]}: {aviso['texto']}",
                   "mismo día de la venta" if d == 0 else f"{d} día(s) de la venta"]
        # Una venta de otro día con el mismo monto es de otro abono: pesa la distancia
        return {"vinculos": combo, "puntaje": base - 4 * max(d - holgura, 0), "razones": razones,
                "diferencia": round(total - abs(mov["monto"]), 2), "categoria": regla["categoria"],
                "aviso_id": aviso["_id"]}
    if aviso.get("detalle"):
        # Reporte de Niubiz en Línea: cada venta con su fecha y monto → su pago, una por una
        pares = pares_de_aviso(mov, aviso, cands, cache)
        if pares and all(r for _, r in pares):
            combo = [r for _, r in pares]
            total = round(sum(abs(r["monto"]) for r in combo), 2)
            unico = bancos_niubiz.depositos_posibles(mov, bancos_lote.de(cache)) == 1
            return [{"vinculos": combo, "puntaje": 100 if unico else 80, "por_llave": unico and abs(total - aviso["ventas"]) < TOLERANCIA,
                     "aviso_id": aviso["_id"], "categoria": regla["categoria"],
                     "diferencia": round(total - abs(mov["monto"]), 2),
                     "razones": [f"cada venta del reporte de Niubiz ({len(combo)}) tiene su registro por su ID de operación",
                                 f"depósito del {aviso['fecha'][8:]}/{aviso['fecha'][5:7]}: {aviso['texto']}"]
                                + ([] if unico else ["hay más de un depósito de Niubiz con ese monto: confírmalo"])}]
        # Alguna venta sin llave: si su día y monto son de un solo cobro con tarjeta sin ID, se propone (nunca se liga sola)
        completos = [(v, r or tarjetas.para_venta_sin_llave(v, aviso["detalle"], _con_lote(cache))) for v, r in pares]
        combo = [r for _, r in completos if r]
        claves = [k for r in combo for k in r["claves"]]
        if combo and len(combo) == len(completos) and len(claves) == len(set(claves)):
            faltaban = sum(1 for _, r in pares if not r)
            return [{"vinculos": combo, "puntaje": 85, "aviso_id": aviso["_id"], "categoria": regla["categoria"],
                     "diferencia": round(sum(abs(r["monto"]) for r in combo) - abs(mov["monto"]), 2),
                     "razones": [f"{len(combo) - faltaban} de {len(combo)} ventas por su ID de Niubiz; {faltaban} sin ID anotado: "
                                 "el único cobro con tarjeta de ese día y monto, confírmalo"]}]
        return []   # lo resuelve una persona (la pantalla dice qué corregir)
    # Solo el correo: las ventas son TODAS las que faltaba depositar de esos días
    grupo = tarjetas.grupo_de(aviso["fecha"], _con_lote(cache), total=objetivo)
    if grupo and all(v["ligable"] for v in grupo):
        return [_sugerencia_de_grupo(mov, grupo, regla, f"suman lo que dice el aviso de Niubiz del {aviso['fecha'][8:]}/"
                                     f"{aviso['fecha'][5:7]}: {aviso['texto']}", aviso["_id"])]
    out = [sugerencia([r], 100, "la venta coincide con el aviso") for r in cands if exacto(abs(r["monto"]))]
    cercanos = sorted(cands, key=lambda r: _dias(ref, r.get("fecha") or ""))[:14]
    combos = _subconjuntos(cercanos, exacto, max_tam=6)
    for combo, _ in combos[:4]:
        out.append(sugerencia(combo, 95, f"{len(combo)} ventas suman lo del aviso"
                              + (f", pero hay {len(combos)} combinaciones con ese total: revisa cuáles son" if len(combos) > 1 else "")))
    return sorted(out, key=lambda s: -s["puntaje"])


def _subconjuntos(items: list, cumple, max_tam: int = 10, limite: int = 30000) -> list:
    """Subconjuntos de 2 o más registros cuyo total cumple `cumple(total)`, de menos a más registros (se queda con
    el menor número que funcione). Sin claves repetidas (un comprobante y un pago suyo no van juntos)."""
    hallados, intentos = [], 0
    for n in range(2, min(len(items), max_tam) + 1):
        for combo in itertools.combinations(items, n):
            intentos += 1
            if intentos > limite:
                return hallados
            claves = [k for r in combo for k in r["claves"]]
            if len(claves) != len(set(claves)):
                continue
            total = round(sum(abs(r["monto"]) for r in combo), 2)
            if cumple(total):
                hallados.append((list(combo), total))
        if hallados:
            return hallados
    return hallados


def _combinaciones(mov: dict, cands: list, regla: dict | None, solo_dueno: bool = False) -> list[dict]:
    """Un movimiento por varios registros:
    - del mismo dueño: un socio que paga varios años o varias cuotas, una empresa que paga a varios socios, un
      proveedor al que se le pagan varias facturas en una sola transferencia;
    - un abono neto (Niubiz): varias compras con tarjeta menos una comisión que cambia; se prueban primero las
      compras más antiguas sin liquidar, porque así liquida la pasarela;
    - cualquier otra combinación cercana en fecha (2 a 4 registros)."""
    neto = bool(regla and regla.get("accion") == "neto")
    monto = abs(mov["monto"])
    tope = float((regla or {}).get("comision_max") or 6) / 100
    def exacto(t):
        return abs(t - monto) < TOLERANCIA
    def con_comision(t):
        return monto + TOLERANCIA < t <= monto / (1 - tope) + TOLERANCIA
    cumple = con_comision if neto else exacto
    dni = bancos_bcp.dni_depositante(mov.get("descripcion"))
    cta = bancos_bcp.cuenta_destino(mov.get("descripcion"))
    def por_fecha(r):
        return r.get("fecha") or "9999"
    def sugerencia(combo, total, base, razones):
        d = max(_dias(mov["fecha"], r.get("fecha") or "") for r in combo)
        # Una pasarela liquida días después de la compra y un reembolso junta documentos de semanas: pesa poco
        pts = base - _castigo_fecha(d, neto, all(r.get("fecha_es_pago", True) for r in combo))
        if dni and any(r.get("dni") and dni.lstrip("0") == re.sub(r"\D", "", r["dni"]).lstrip("0") for r in combo):
            pts += 45
            razones = razones + ["DNI del depositante"]
        if cta and any(c and cta[0] in c and cta[1].lstrip("0") in c for r in combo for c in r.get("cuentas_destino") or []):
            pts += 45
            razones = razones + ["cuenta destino del proveedor"]
        dif = round(total - monto, 2)
        if dif:
            razones = razones + [f"comisión de {dif:,.2f} ({100 * dif / total:.1f} %)"]
        razones.append("mismo día" if d == 0 else f"hasta {d} día(s) de diferencia")
        return {"vinculos": combo, "puntaje": pts, "razones": razones, "diferencia": dif,
                "categoria": regla["categoria"] if neto and dif else ""}

    out = []
    # 1) Mismo dueño
    grupos: dict = {}
    for r in cands:
        for g in r.get("grupos") or []:
            grupos.setdefault(g, []).append(r)
    for g, items in grupos.items():
        if len(items) < 2:
            continue
        nombre = items[0].get("dueno") or ""
        # Los más cercanos al movimiento (quien tiene muchos egresos: los últimos antes de la transferencia)
        cerca = sorted(items, key=lambda r: _dias(mov["fecha"], r.get("fecha") or ""))[:16]
        for combo, total in _subconjuntos(sorted(cerca, key=por_fecha), cumple)[:3]:
            out.append(sugerencia(combo, total, 55, [f"{len(combo)} registros de {nombre} suman el monto".replace(" de  ", " ")]))
    # 2) Abono neto: las compras más antiguas sin liquidar
    if neto:
        orden = sorted(cands, key=por_fecha)
        for i in range(len(orden)):
            total = round(sum(abs(r["monto"]) for r in orden[:i + 1]), 2)
            if con_comision(total):
                out.append(sugerencia(orden[:i + 1], total, 50,
                                      [f"las {i + 1} compras más antiguas sin liquidar" if i else "la compra más antigua sin liquidar"]))
                break
            if total > monto / (1 - tope):
                break
        for combo, total in _subconjuntos(orden[:14], con_comision, max_tam=6)[:3]:
            out.append(sugerencia(combo, total, 35, [f"{len(combo)} compras con tarjeta"]))
    # 3) Cualquier combinación cercana en fecha
    if not out and not solo_dueno:
        cercanos = sorted(cands, key=lambda r: _dias(mov["fecha"], r.get("fecha") or ""))[:12]
        for combo, total in _subconjuntos(cercanos, cumple, max_tam=4)[:3]:
            out.append(sugerencia(combo, total, 40, [f"{len(combo)} registros suman el monto"]))
    return out


# ── Conciliar ────────────────────────────────────────────────────────────────

def _guardar_conciliacion(mov: dict, vinculos: list[dict], categoria: str, nota: str, origen: str, usuario: str) -> None:
    claves = sorted({k for v in vinculos for k in v["claves"]})
    total = round(sum(abs(v["monto"]) for v in vinculos), 2)
    diferencia = round(total - abs(mov["monto"]), 2) if vinculos else 0.0
    conc = {"estado": "conciliado", "origen": origen, "categoria": categoria, "nota": (nota or "").strip()[:300],
            "diferencia": diferencia, "usuario": usuario or "equipo", "fecha": _ahora(),
            "vinculos": [{"tipo": v["tipo"], "id": v["id"], "numero": v.get("numero"), "monto": v["monto"],
                          "etiqueta": v.get("etiqueta", "")[:160]} for v in vinculos]}
    # Abono de Niubiz con su correo: la diferencia queda desglosada (comisión, IGV, cargo anterior) y el aviso reservado
    regla = _regla_de(mov)
    aviso = _aviso_de(mov, regla) if regla and regla.get("accion") == "neto" else None
    bancos_niubiz.liberar(str(mov["_id"]))
    if aviso:
        conc["aviso"] = {"id": aviso["_id"], "fecha": aviso["fecha"], "ventas": aviso["ventas"],
                         "cuadra": bool(vinculos) and abs(total - aviso["ventas"]) < TOLERANCIA,
                         "desglose": aviso.get("desglose") or [{"concepto": nombre, "monto": aviso[k]} for k, nombre in bancos_niubiz.CONCEPTOS if aviso[k]]}
        bancos_niubiz.reservar(aviso["_id"], str(mov["_id"]))
    # Sin vínculos no se guarda `claves` (el índice único es disperso: una lista vacía chocaría entre movimientos)
    cambios = ({"$set": {"conciliacion": conc, "claves": claves}} if claves
               else {"$set": {"conciliacion": conc}, "$unset": {"claves": ""}})
    antes = movimientos_col.find_one_and_update({"_id": mov["_id"]}, cambios) or {}
    if mov["monto"] > 0:
        cobrar_creditos(_comprobantes_de_vinculos(vinculos + ((antes.get("conciliacion") or {}).get("vinculos") or [])))


def _comprobantes_de_vinculos(vinculos: list[dict]) -> set[str]:
    """Los comprobantes detrás de lo ligado a un movimiento, solo por FK."""
    from webapp import db as pdb, ingresos
    ids: set = set()
    for v in vinculos or []:
        if v["tipo"] == "comprobante":
            ids.add(str(v["id"]))
        elif v["tipo"] == "deposito":
            ids |= {p["comprobante_id"] for p in (ingresos.depositos_col.find_one({"_id": _oid(v["id"])}) or {}).get("partes") or []}
        elif v["tipo"] == "pago":
            ids.add(str((pdb.payments_col.find_one({"_id": _oid(v["id"])}, {"comprobante_id": 1}) or {}).get("comprobante_id") or ""))
    return {i for i in ids if _oid(i)}


def cobrar_creditos(ids) -> int:
    """Pone al día las cuotas de esas facturas al crédito con lo conciliado en el banco: una cuota está cobrada cuando
    sus depósitos conciliados la cubren completa, o cuando la factura entera (o todos sus pagos) está ligada a abonos.
    Se llama al ligar, al quitar y al corregir un depósito. Devuelve cuántas cambiaron."""
    from webapp import db as pdb, ingresos
    n = 0
    for c in pdb.comprobantes_col.find({"_id": {"$in": [_oid(i) for i in ids if _oid(i)]}, "tipo": "factura"}, pdb.SIN_XML):
        cuotas = forma_pago.cuotas_de(c)
        if not cuotas:
            continue
        cid = str(c["_id"])
        deps = list(ingresos.depositos_col.find({"estado": "vigente", "partes.comprobante_id": cid}))
        pagos = {clave_vinculo("pago", it["payment_id"]) for it in c.get("items") or []
                 if it.get("payment_id") and it.get("tipo_pago") == "principal" and not it.get("nc_id")}
        hallados = estado_de_registros([clave_vinculo("deposito", str(d["_id"])) for d in deps]
                                       + [clave_vinculo("comprobante", cid)] + list(pagos))
        cubiertas: dict = {}
        if deps:
            for q in cuotas:
                partes = [(hallados[k]["fecha"], float(p["monto"])) for d in deps
                          if (k := clave_vinculo("deposito", str(d["_id"]))) in hallados
                          for p in d["partes"] if p["comprobante_id"] == cid and str(p.get("cuota")) == str(q["numero"])]
                if partes and sum(m for _, m in partes) >= q["monto"] - TOLERANCIA:
                    cubiertas[int(q["numero"])] = max(f for f, _ in partes)
        else:
            directo = hallados.get(clave_vinculo("comprobante", cid))
            fecha = directo["fecha"] if directo else (max(hallados[k]["fecha"] for k in pagos)
                                                      if pagos and pagos <= set(hallados) else "")
            cubiertas = {int(q["numero"]): fecha for q in cuotas} if fecha else {}
        n += pdb.cobrar_segun_banco(cid, cubiertas)
    return n


def conciliar(mov_id: str, vinculos: list[dict], categoria: str = "", nota: str = "", usuario: str = "",
              origen: str = "manual") -> dict:
    """Liga el movimiento a esos registros ([{tipo, id, numero}]) y/o lo clasifica. Valida todo antes de escribir."""
    mov = movimientos_col.find_one({"_id": _oid(mov_id)})
    if not mov:
        raise ValueError("Movimiento no encontrado.")
    categoria = (categoria or "").strip()
    categorias = catalogos.get_catalogo("categorias_movimiento_banco")
    if categoria and categoria not in categorias:
        raise ValueError("Elige una categoría de la lista (Configuración → Categorías de movimientos del banco).")
    if mov["monto"] > 0 and any(v.get("tipo") == "comprobante" and v.get("monto") not in (None, "") for v in vinculos or []):
        hecho = _conciliar_por_partes(mov, vinculos, categoria, nota, usuario, origen)
        if hecho:
            return hecho
    regs, vistos = [], set()
    for v in vinculos or []:
        r = registro(v.get("tipo"), v.get("id"), v.get("numero"))
        if not r:
            raise ValueError("Uno de los registros ya no existe.")
        if r["clave"] in vistos:
            continue
        vistos.add(r["clave"])
        if not r["valido"]:
            raise ValueError(f"{r['etiqueta']}: {r['motivo']}")
        if (mov["monto"] > 0) != (r["monto"] > 0):
            raise ValueError("Un abono se liga a ingresos y un cargo a egresos.")
        regs.append(r)
    claves = [k for r in regs for k in r["claves"]]
    if len(claves) != len(set(claves)):
        raise ValueError("Elegiste un comprobante y uno de los pagos que ese comprobante ya incluye: deja solo uno.")
    usadas = _ya_conciliadas(claves, excepto=mov["_id"])
    if usadas:
        raise ValueError("Alguno de esos registros ya está conciliado con otro movimiento del banco.")
    if not regs and not categoria:
        raise ValueError("Liga al menos un registro o elige una categoría.")
    total = round(sum(abs(r["monto"]) for r in regs), 2)
    if regs and abs(total - abs(mov["monto"])) >= TOLERANCIA and not categoria:
        raise ValueError(f"Lo ligado suma {total:,.2f} y el banco dice {abs(mov['monto']):,.2f}: "
                         "elige una categoría para la diferencia (p. ej. comisión) o corrige los registros.")
    _guardar_conciliacion(mov, regs, categoria, nota, origen, usuario)
    if origen == "manual":
        _completar_desde_banco(mov, regs, categoria, usuario)
    elif mov["monto"] > 0:
        deposito_desde_banco(movimientos_col.find_one({"_id": mov["_id"]}), regs, categoria, usuario, origen)
    return movimientos_col.find_one({"_id": mov["_id"]})


def _conciliar_por_partes(mov: dict, vinculos: list[dict], categoria: str, nota: str, usuario: str, origen: str) -> dict | None:
    """Un abono ligado a comprobantes diciendo cuánto de él va a cada uno ({tipo: comprobante, id, cuota, monto}): una
    factura que se paga en dos depósitos, una cuota al crédito, o varios comprobantes en un abono. Forma el depósito de
    ingresos y liga el abono a él. None = cada comprobante va entero y basta el camino de siempre (un abono sin N.º de
    operación, o mezclado con registros sin comprobante)."""
    from webapp import db as pdb, ingresos
    op = (mov.get("operacion") or "").strip()
    partes, montos, enteros = [], [], True
    for v in vinculos:
        if v.get("tipo") != "comprobante":
            partes = None
            continue
        c = pdb.comprobantes_col.find_one({"_id": _oid(v.get("id"))}, pdb.SIN_XML)
        if not c:
            raise ValueError("Uno de los comprobantes ya no existe.")
        cuota = v.get("cuota") if v.get("cuota") not in (None, "") else None
        monto = ingresos._monto(v.get("monto"), c.get("numero") or "Monto", 0.01)
        montos.append(monto)
        enteros = enteros and abs(monto - ingresos.base_de(c)) < TOLERANCIA and not ingresos.depositado(str(c["_id"]))
        usadas = _ya_conciliadas((registro("comprobante", str(c["_id"])) or {}).get("claves") or [], excepto=mov["_id"])
        if usadas and not ingresos.depositado(str(c["_id"])):
            raise ValueError(f"{c.get('numero')} ya está conciliado con otro abono del banco.")
        if partes is not None:
            partes.append({"comprobante_id": str(c["_id"]), "cuota": cuota, "monto": monto})
    if partes is None or not ingresos.operacion_valida(op):
        if enteros:
            return None
        raise ValueError("Para ligar solo una parte de un comprobante, elige únicamente comprobantes." if partes is None else
                         "Este abono no trae N.º de operación: solo se puede ligar a comprobantes enteros.")
    total = round(sum(montos), 2)
    dif = round(total - mov["monto"], 2)
    if abs(dif) >= TOLERANCIA and not categoria:
        raise ValueError(f"Lo elegido suma {total:,.2f} y el banco dice {mov['monto']:,.2f}: corrige los montos, agrega el "
                         "comprobante que falta o elige qué es la diferencia (p. ej. comisión).")
    ya = ingresos.vigente_de(ingresos.operacion_valida(op), mov["fecha"])
    if ya:
        nums = ", ".join(p.get("numero") or "?" for p in ya.get("partes") or [])
        raise ValueError(f"La operación {ya['operacion']} ya está registrada en Comprobantes como el depósito N.º {ya['numero']} "
                         f"({nums}, S/ {float(ya.get('abono') or 0):,.2f}): corrígelo ahí o liga ese depósito.")
    dep, _ = ingresos.registrar(partes, mov["fecha"], op, usuario or "banco", comision=max(dif, 0.0), origen="banco",
                                movimiento_id=str(mov["_id"]))
    for p in partes:   # la fecha del banco completa la que falte (nunca el estado, R3)
        pdb.comprobantes_col.update_one({"_id": _oid(p["comprobante_id"]), "fecha_pago": {"$in": [None, ""]}},
                                        {"$set": {"fecha_pago": mov["fecha"]}})
    _guardar_conciliacion(mov, [registro("deposito", str(dep["_id"]))], categoria if abs(dif) >= TOLERANCIA else "", nota,
                          origen, usuario)
    return movimientos_col.find_one({"_id": mov["_id"]})


def _completar_desde_banco(mov: dict, regs: list[dict], categoria: str, usuario: str) -> None:
    """Lo que una persona ligó a mano queda con su llave para siempre: se copia del banco el N.º de operación y la fecha
    que le falten al registro (nunca su estado, R3). Varios egresos ligados a un cargo forman su pago de egresos."""
    from webapp import db as pdb, egresos
    op, fecha = (mov.get("operacion") or "").strip(), mov["fecha"]
    if not bancos_bcp.normal_operacion(op):
        return
    for r in regs:
        oid = _oid(r["id"])
        if r["tipo"] == "pago":
            pdb.payments_col.update_one({"_id": oid, "operacion": {"$in": [None, ""]}}, {"$set": {"operacion": op}})
            pdb.payments_col.update_one({"_id": oid, "fecha_pago": {"$in": [None, ""]}}, {"$set": {"fecha_pago": fecha}})
        elif r["tipo"] in ("cuota", "parcial"):
            campo = "cuotas" if r["tipo"] == "cuota" else "pagos_parciales"
            for k, v in (("operacion", op), ("fecha_pago", fecha)):
                pdb.payments_col.update_one({"_id": oid}, {"$set": {f"{campo}.$[el].{k}": v}},
                                            array_filters=[{"el.numero": int(r["numero"]), f"el.{k}": {"$in": [None, ""]}}])
        elif r["tipo"] == "comprobante":
            pdb.comprobantes_col.update_one({"_id": oid, "fecha_pago": {"$in": [None, ""]}}, {"$set": {"fecha_pago": fecha}})
    if mov["monto"] > 0:
        deposito_desde_banco(mov, regs, categoria, usuario, "manual")
        return
    sueltos = [r for r in regs if r["tipo"] == "egreso"]
    if sueltos and len(sueltos) == len(regs):
        docs = list(egresos.egresos_col.find({"_id": {"$in": [_oid(r["id"]) for r in sueltos]}}))
        total = round(sum(egresos.a_pagar(e) for e in docs), 2)
        comision = round(abs(mov["monto"]) - total, 2) if categoria and abs(mov["monto"]) > total else 0.0
        try:
            pago = egresos.crear_pago(docs, fecha, op, usuario or "equipo", medio="", comision=comision,
                                      origen="banco", movimiento_id=str(mov["_id"]))
        except ValueError:
            return   # p. ej. varios beneficiarios en un cargo: quedan ligados uno por uno
        r = registro("pago_egreso", str(pago["_id"]))
        if r:   # el cargo queda ligado a su pago (que reserva sus egresos)
            _guardar_conciliacion(mov, [r], "" if comision else categoria, (mov.get("conciliacion") or {}).get("nota", ""),
                                  "manual", usuario)


def _comprobante_de(r: dict) -> tuple[str, int | None] | None:
    """(comprobante_id, cuota al crédito) de un ingreso ligado, por FK. None si no tiene comprobante o, al crédito con
    varias cuotas, no se sabe cuál (eso lo elige una persona en Comprobantes)."""
    from webapp import db as pdb
    cid = ""
    if r["tipo"] == "comprobante":
        cid = r["id"]
    elif r["tipo"] in ("pago", "cuota", "parcial"):
        p = pdb.payments_col.find_one({"_id": _oid(r["id"])}, {"comprobante_id": 1, "cuotas": 1, "pagos_parciales": 1}) or {}
        fila = p if r["tipo"] == "pago" else next(
            (x for x in p.get("cuotas" if r["tipo"] == "cuota" else "pagos_parciales") or []
             if str(x.get("numero")) == str(r.get("numero"))), {})
        cid = str(fila.get("comprobante_id") or "")
    elif r["tipo"] == "orden":
        cid = str((db.web_ordenes.find_one({"_id": _oid(r["id"])}, {"comprobante_id": 1}) or {}).get("comprobante_id") or "")
    if not _oid(cid):
        return None
    c = pdb.comprobantes_col.find_one({"_id": _oid(cid)}, {"tipo": 1, "cuotas_credito": 1, "fecha_vencimiento": 1,
                                                          "monto_total": 1, "estado_credito": 1, "fecha_cobro": 1})
    if not c:
        return None
    cuotas = forma_pago.cuotas_de(c) if c.get("tipo") == "factura" else []
    if len(cuotas) > 1:
        return None
    return cid, (int(cuotas[0]["numero"]) if cuotas else None)


def deposito_desde_banco(mov: dict, regs: list[dict], categoria: str, usuario: str, origen: str) -> None:
    """Un abono ligado a comprobantes (o a pagos que tienen comprobante) forma su depósito de ingresos con el N.º de
    operación del banco, y el abono queda ligado a ese depósito. Así cada comprobante muestra su operación. Si algo de
    lo ligado no tiene comprobante, o no hay N.º de operación, queda como estaba."""
    from webapp import ingresos
    op = (mov.get("operacion") or "").strip()
    if mov["monto"] <= 0 or not regs or not ingresos.operacion_valida(op) or any(r["tipo"] == "deposito" for r in regs):
        return
    partes: dict = {}
    for r in regs:
        cc = _comprobante_de(r)
        if not cc:
            return
        partes[cc] = round(partes.get(cc, 0.0) + abs(r["monto"]), 2)
    total = round(sum(partes.values()), 2)
    comision = round(total - abs(mov["monto"]), 2) if categoria and total > abs(mov["monto"]) else 0.0
    try:
        dep, _ = ingresos.registrar([{"comprobante_id": c, "cuota": q, "monto": m} for (c, q), m in partes.items()],
                                    mov["fecha"], op, usuario or "banco", comision=comision, origen="banco",
                                    movimiento_id=str(mov["_id"]))
    except ValueError:
        return
    r = registro("deposito", str(dep["_id"]))
    if r:
        _guardar_conciliacion(mov, [r], categoria if comision else "", (mov.get("conciliacion") or {}).get("nota", ""),
                              origen, usuario)


def desconciliar(mov_id: str, usuario: str = "") -> None:
    bancos_niubiz.liberar(str(_oid(mov_id)))
    antes = movimientos_col.find_one_and_update(
        {"_id": _oid(mov_id)}, {"$set": {"conciliacion": {"estado": "pendiente", "usuario": usuario, "fecha": _ahora()}},
                                "$unset": {"claves": ""}}) or {}
    if (antes.get("monto") or 0) > 0:
        cobrar_creditos(_comprobantes_de_vinculos((antes.get("conciliacion") or {}).get("vinculos")))


def auto_conciliar(estado_id) -> dict:
    """Clasifica con las reglas y liga solo lo seguro. Nunca toca lo ya conciliado por una persona."""
    cache: dict = {"lote": bancos_lote.Lote()}
    hechos = {"reglas": 0, "ligados": 0}
    pendientes = list(movimientos_col.find({"estado_id": estado_id, "conciliacion.estado": {"$ne": "conciliado"}}))
    montos = {}
    for m in pendientes:
        montos[round(m["monto"], 2)] = montos.get(round(m["monto"], 2), 0) + 1
    for m in pendientes:
        regla = _regla_de(m)
        if regla and regla["accion"] == "categorizar" and regla["categoria"] in catalogos.get_catalogo("categorias_movimiento_banco"):
            _guardar_conciliacion(m, [], regla["categoria"], f"Regla: «{regla['contiene'].strip()}»", "regla", "automático")
            hechos["reglas"] += 1
            continue
        if _ligar_por_llave(m, cache):
            hechos["ligados"] += 1
            # Ligar reserva claves y puede crear un depósito: lo que sigue se mira con datos nuevos
            cache = {"lote": bancos_lote.Lote()}
    return hechos


def _para_ligar(v: dict) -> dict:
    """Lo que `conciliar` necesita de un registro sugerido (un comprobante dice cuánto del abono es suyo)."""
    return {"tipo": v["tipo"], "id": v["id"], "numero": v.get("numero")} | (
        {"cuota": v.get("cuota"), "monto": v["monto"]} if "numero_doc" in v else {})


def _ligar_por_llave(m: dict, cache: dict) -> bool:
    """Liga el movimiento solo si tiene UNA sugerencia por llave exacta (N.º de operación, o el depósito de Niubiz con
    todas sus ventas por su ID de operación). Nada por monto, fecha, DNI ni «monto único»: eso lo decide una persona."""
    llaves = [s for s in sugerencias(m, cache) if s.get("por_llave")]
    if len(llaves) != 1:
        return False
    s = llaves[0]
    categoria = s.get("categoria") or ""
    if abs(s["diferencia"]) >= TOLERANCIA and categoria not in catalogos.get_catalogo("categorias_movimiento_banco"):
        return False
    try:
        conciliar(str(m["_id"]), [_para_ligar(v) for v in s["vinculos"]],
                  categoria=categoria if abs(s["diferencia"]) >= TOLERANCIA else "",
                  nota="Por llave: " + ", ".join(s["razones"]), usuario="automático", origen="llave")
        return True
    except ValueError:
        return False


def abonos_de_operacion(operacion, fecha: str = "", conciliados: bool = True) -> list[dict]:
    """Los abonos del banco con ese N.º de operación (comparado por bancos_bcp.normal_operacion), a lo más 45 días de
    `fecha` si se da. Es la llave entre un depósito de Comprobantes y el banco."""
    op_n = bancos_bcp.normal_operacion(operacion)
    if not re.search(r"\d", op_n):
        return []
    q = {"monto": {"$gt": 0}, "operacion": {"$regex": re.escape(op_n)}}
    if not conciliados:
        q["conciliacion.estado"] = {"$ne": "conciliado"}
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha or ""):
        f = date.fromisoformat(fecha)
        q["fecha"] = {"$gte": (f - timedelta(days=45)).isoformat(), "$lte": (f + timedelta(days=45)).isoformat()}
    return [m for m in movimientos_col.find(q) if bancos_bcp.normal_operacion(m.get("operacion")) == op_n]


def ligar_operacion(operacion, fecha: str = "") -> int:
    """Tras registrar o corregir un depósito en Comprobantes: liga en el acto los abonos pendientes con esa operación,
    solo por llave (operación y monto exactos). Devuelve cuántos ligó."""
    n = 0
    for m in abonos_de_operacion(operacion, fecha, conciliados=False):
        if _ligar_por_llave(m, {"lote": bancos_lote.Lote()}):
            n += 1
    return n


# ── Cargar un estado de cuenta ───────────────────────────────────────────────

def cargar(raw: bytes, nombre_archivo: str, usuario: str, correo: bool = True) -> tuple[str, dict]:
    """Lee, valida y guarda. `correo=False`: los avisos de Niubiz ya se buscaron (varios meses a la vez). Devuelve (estado_id, resumen de lo hecho). Lanza ValueError si no se puede."""
    huella = hashlib.sha256(raw).hexdigest()
    previo = estados_col.find_one({"huella": huella}, {"_id": 1})
    if previo:
        raise ValueError("Ese estado de cuenta ya estaba cargado.")
    datos = bancos_bcp.leer(raw)
    otro = estados_col.find_one({"cuenta": datos["cuenta"], "previo": {"$ne": True},
                                 "desde": {"$lte": datos["hasta"]}, "hasta": {"$gte": datos["desde"]}},
                                {"desde": 1, "hasta": 1})
    if otro:
        raise ValueError(f"Ya hay un estado de cuenta de esa cuenta que cubre esas fechas ({otro['desde']} a {otro['hasta']}).")
    aviso = ""   # que los saldos sigan de un mes a otro se revisa al mostrar (`continuidad`): se cargan en cualquier orden
    doc = {k: datos[k] for k in ("banco", "cuenta", "moneda", "desde", "hasta", "resumen", "abonos", "cargos",
                                 "saldos_verificados")}
    doc.update(periodo=datos["hasta"][:7], huella=huella, nombre_archivo=(nombre_archivo or "")[:160],
               n_movimientos=len(datos["movimientos"]), archivo_url="", aviso=aviso,
               cargado_por=usuario or "equipo", created_at=_ahora())
    # Si el mes tenía movimientos previos (descargas del Excel), ese mismo mes pasa a ser el estado de cuenta:
    # cada movimiento del PDF confirma su previo y conserva lo ya conciliado (ver _confirmar_previos).
    prev = estados_col.find_one({"cuenta": datos["cuenta"], "previo": True, "desde": {"$lte": datos["hasta"]},
                                 "hasta": {"$gte": datos["desde"]}})
    if prev:
        eid = prev["_id"]
        estados_col.update_one({"_id": eid}, {"$set": doc, "$unset": {"previo": "", "cargas_previas": ""},
                                              "$push": {"historial": {"fecha": _ahora(), "usuario": usuario or "equipo",
                                                                      "accion": "Llegó el estado de cuenta: se confirmaron los previos"}}})
    else:
        eid = estados_col.insert_one(doc).inserted_id
    nuevos = repetidos = confirmados = 0
    previos = list(movimientos_col.find({"estado_id": eid, "previo": True})) if prev else []
    for i, m in enumerate(datos["movimientos"]):
        clave = f"{m['fecha']}|{m['operacion']}|{m['monto']:.2f}|{m['saldo']:.2f}"
        par = _par_previo(m, previos, datos["movimientos"])
        if par:
            previos.remove(par)
            op = m["operacion"]
            # El Excel trae el número completo (7 dígitos): se conserva si es la misma operación o si el PDF no trae
            # un número útil («SUC», «000TN»)
            if par.get("operacion") and (bancos_bcp.normal_operacion(par["operacion"]) == bancos_bcp.normal_operacion(op)
                                         or not re.search(r"\d", bancos_bcp.normal_operacion(op))):
                op = par["operacion"]
            movimientos_col.update_one({"_id": par["_id"]}, {"$set": {**m, "operacion": op, "orden": i, "clave": clave,
                                                                      "previo": False, "confirmado_at": _ahora()}})
            confirmados += 1
            continue
        fila = {**m, "estado_id": eid, "banco": datos["banco"], "cuenta": datos["cuenta"], "moneda": datos["moneda"],
                "orden": i, "clave": clave, "conciliacion": {"estado": "pendiente"}, "created_at": _ahora()}
        try:
            movimientos_col.insert_one(fila)
            nuevos += 1
        except Exception:
            repetidos += 1
    for p in previos:   # descargado del BCP pero no está en el estado de cuenta: se avisa, nunca se borra solo
        movimientos_col.update_one({"_id": p["_id"]}, {"$set": {"no_en_estado": True, "orden": 10_000 + p.get("orden", 0)}})
    if correo:
        _avisos_de_niubiz(datos["desde"])
    sigue = estados_col.find_one({"cuenta": datos["cuenta"], "previo": True, "desde": {"$gt": datos["hasta"]}}, {"_id": 1}, sort=[("desde", 1)])
    if sigue:   # los movimientos previos del mes siguiente parten de este saldo final
        _recalcular_previo(sigue["_id"])
    bancos_ordenantes.unir()
    hechos = auto_conciliar(eid)
    if previos:
        aviso = (aviso + " " if aviso else "") + (f"{len(previos)} movimiento(s) descargado(s) antes no aparecen en el estado "
                                                  "de cuenta: revísalos (marcados en rojo).")
    return str(eid), {"nuevos": nuevos, "repetidos": repetidos, "confirmados": confirmados, "aviso": aviso, **hechos}


def _avisos_de_niubiz(desde: str) -> None:
    """Los avisos de abono de Niubiz desde esa fecha, por si alguno no pasó por la cola de correos."""
    try:
        bancos_niubiz.revisar_correo(dias=max((date.today() - date.fromisoformat(desde)).days + 7, 15))
    except Exception as e:   # noqa: BLE001
        print(f"[bancos] avisos de Niubiz: {e}")


def _par_previo(m: dict, previos: list[dict], del_pdf: list[dict] | tuple = ()) -> dict | None:
    """El movimiento previo que es este del estado de cuenta: misma fecha, monto y descripción; si hay varios iguales,
    el de la misma operación (últimos 6 dígitos) y si no, el primero (p. ej. dos ITF iguales el mismo día)."""
    mismos = [p for p in previos if p["fecha"] == m["fecha"] and abs(p["monto"] - m["monto"]) < TOLERANCIA]
    iguales = [p for p in mismos
               if " ".join((p.get("descripcion") or "").split()) == " ".join((m.get("descripcion") or "").split())]
    op = bancos_bcp.normal_operacion(m.get("operacion"))
    exacto = next((p for p in iguales if op and bancos_bcp.normal_operacion(p.get("operacion")) == op), None)
    if exacto:
        return exacto
    # El PDF puede escribir la descripción distinto que el Excel: entonces la llave es la operación (últimos 6
    # dígitos, con números) con la misma fecha y monto, y solo si es una sola. Nunca se empareja por monto solo.
    por_op = [p for p in mismos if re.search(r"\d", op) and bancos_bcp.normal_operacion(p.get("operacion")) == op]
    if not por_op and len(op) >= _DIGITOS_PROPIOS:   # el banco le cambió la fecha después de descargarlo
        por_op = [p for p in previos if bancos_bcp.normal_operacion(p.get("operacion")) == op
                  and abs(p["monto"] - m["monto"]) < TOLERANCIA and _dias(p["fecha"], m["fecha"]) <= DIAS_CORRIDO
                  and not any(x["fecha"] == p["fecha"] and abs(x["monto"] - p["monto"]) < TOLERANCIA
                              and bancos_bcp.normal_operacion(x.get("operacion")) == op for x in del_pdf)]
    if len(por_op) == 1:
        return por_op[0]
    return iguales[0] if iguales else None


# ── Movimientos previos: las descargas del BCP durante el mes, antes del estado de cuenta ──

# El BCP a veces corre la fecha de un movimiento ya mostrado (lo del 24 por la noche o de un feriado pasa al siguiente día
# hábil, 2026-12-29): es el mismo si coinciden operación completa, monto y descripción a pocos días de distancia.
DIAS_CORRIDO = 5
_DIGITOS_PROPIOS = 5   # un número corto («104», «280») se repite entre operaciones distintas


def _base_previo(m: dict) -> str:
    return f"{m['fecha']}|{m['descripcion']}|{m['monto']:.2f}|{bancos_bcp.normal_operacion(m['operacion'])}"


def _con_otra_fecha(m: dict, cuenta: str, archivo: set, desde: str, hasta: str) -> dict | None:
    """El previo que es este mismo movimiento con la fecha que el banco le puso antes. Solo si la descarga ya no lo trae en
    su fecha anterior; con un número corto, además esa fecha tiene que estar dentro de lo descargado (el primer día puede
    venir a medias)."""
    op = str(m["operacion"] or "").lstrip("0")
    if not re.search(r"\d", op):
        return None
    hallados = [p for p in movimientos_col.find({"cuenta": cuenta, "previo": True, "descripcion": m["descripcion"], "monto": m["monto"],
                                                 "fecha": {"$ne": m["fecha"]}})
                if str(p.get("operacion") or "").lstrip("0") == op and _dias(p["fecha"], m["fecha"]) <= DIAS_CORRIDO
                and _base_previo(p) not in archivo and (len(op) >= _DIGITOS_PROPIOS or desde < p["fecha"] <= hasta)]
    return hallados[0] if len(hallados) == 1 else None


def _recalcular_previo(eid) -> None:
    """Saldo de cada movimiento previo (desde el saldo final del mes anterior), totales y cuadre con el saldo que
    el banco mostraba al descargar."""
    e = estados_col.find_one({"_id": eid})
    movs = list(movimientos_col.find({"estado_id": eid}).sort([("fecha", 1), ("orden", 1)]))
    ant = estados_col.find_one({"cuenta": e["cuenta"], "hasta": {"$lt": e["desde"]}, "_id": {"$ne": eid}}, sort=[("hasta", -1)])
    if ant and ant["hasta"][:7] != _rango(e["desde"][:7] + "-01", 1, 0)[0][:7]:
        ant = None   # falta un mes en medio: su saldo no sirve de partida
    # El saldo final del mes anterior; si ese mes también es previo y no sabe su saldo de partida, este tampoco
    sin_base = not ant or (ant.get("previo") and (ant.get("resumen") or {}).get("sin_saldo_anterior"))
    base = None if sin_base else round(float((ant.get("resumen") or {}).get("saldo_final") or 0), 2)
    saldo = base or 0.0
    for m in movs:
        saldo = round(saldo + m["monto"], 2)
        movimientos_col.update_one({"_id": m["_id"]}, {"$set": {"saldo": saldo if base is not None else None}})
    abonos = round(sum(m["monto"] for m in movs if m["monto"] > 0), 2)
    cargos = round(-sum(m["monto"] for m in movs if m["monto"] < 0), 2)
    ultima = (e.get("cargas_previas") or [{}])[-1]
    cuadre = None
    if base is not None and ultima.get("saldo_contable") is not None:
        cuadre = round(ultima["saldo_contable"] - saldo, 2)
    estados_col.update_one({"_id": eid}, {"$set": {
        "abonos": abonos, "cargos": cargos, "n_movimientos": len(movs),
        "hasta": max([m["fecha"] for m in movs] or [e["desde"]]),
        "resumen": {"saldo_anterior": base or 0.0, "saldo_final": saldo, "sin_saldo_anterior": base is None,
                    "diferencia_con_banco": cuadre}}})


def cargar_movimientos(raw: bytes, nombre_archivo: str, usuario: str) -> dict:
    """Agrega los movimientos de una descarga del BCP (Excel) a su mes como «previos». Lo repetido de otra descarga
    (fechas que se cruzan) no se vuelve a registrar: la llave es fecha + descripción + monto + N.º de operación + cuántas
    veces aparece ese día (dos ITF iguales el mismo día son dos). Un mes que ya tiene su estado de cuenta no cambia.
    Si el banco le cambió la fecha a un movimiento, se le cambia al que ya estaba y conserva su conciliación."""
    datos = bancos_bcp.leer_movimientos(raw)
    por_mes: dict[str, list] = {}
    for m in datos["movimientos"]:
        por_mes.setdefault(m["fecha"][:7], []).append(m)
    archivo = {_base_previo(m) for m in datos["movimientos"]}
    res = {"nuevos": 0, "repetidos": 0, "corridos": 0, "cerrados": 0, "anio_corregido": datos.get("anio_corregido", 0), "meses": [], "reglas": 0, "ligados": 0,
           "desde": datos["movimientos"][0]["fecha"], "hasta": datos["movimientos"][-1]["fecha"], "cuenta": datos["cuenta"]}
    for periodo, movs in sorted(por_mes.items()):
        oficial = estados_col.find_one({"cuenta": datos["cuenta"], "previo": {"$ne": True},
                                        "desde": {"$lte": movs[-1]["fecha"]}, "hasta": {"$gte": movs[0]["fecha"]}}, {"_id": 1})
        if oficial:
            res["cerrados"] += len(movs)
            continue
        e = estados_col.find_one({"cuenta": datos["cuenta"], "previo": True, "periodo": periodo})
        if not e:
            doc = {"banco": datos["banco"], "cuenta": datos["cuenta"], "moneda": datos["moneda"], "periodo": periodo,
                   "desde": f"{periodo}-01", "hasta": movs[-1]["fecha"], "previo": True, "huella": f"previo:{datos['cuenta']}:{periodo}",
                   "resumen": {"saldo_anterior": 0.0, "saldo_final": 0.0}, "abonos": 0.0, "cargos": 0.0, "n_movimientos": 0,
                   "nombre_archivo": "", "archivo_url": "", "aviso": "", "cargas_previas": [], "cargado_por": usuario or "equipo",
                   "created_at": _ahora()}
            doc["_id"] = estados_col.insert_one(doc).inserted_id
            e = doc
        ultimo_orden = (movimientos_col.find_one({"estado_id": e["_id"]}, sort=[("orden", -1)]) or {}).get("orden", -1)
        vistos: dict = {}
        nuevos = repetidos = corridos = 0
        for m in movs:
            base = _base_previo(m)
            vistos[base] = vistos.get(base, 0) + 1
            clave = f"previo|{base}|{vistos[base]}"
            if not movimientos_col.find_one({"cuenta": datos["cuenta"], "clave": clave}, {"_id": 1}):
                antes = _con_otra_fecha(m, datos["cuenta"], archivo, res["desde"], res["hasta"])
                if antes:
                    movimientos_col.update_one({"_id": antes["_id"]}, {
                        "$set": {"fecha": m["fecha"], "clave": clave, "estado_id": e["_id"], "orden": ultimo_orden + 1 + nuevos + corridos},
                        "$push": {"fechas_anteriores": antes["fecha"]}})
                    if antes["estado_id"] != e["_id"]:
                        _recalcular_previo(antes["estado_id"])
                    corridos += 1
                    continue
            fila = {**m, "estado_id": e["_id"], "banco": datos["banco"], "cuenta": datos["cuenta"], "moneda": datos["moneda"],
                    "fecha_valor": "", "medio": "", "hora": "", "origen": "excel", "tipo_op": "", "referencia": "",
                    "saldo": None, "previo": True, "orden": ultimo_orden + 1 + nuevos + corridos,
                    "clave": clave, "conciliacion": {"estado": "pendiente"}, "created_at": _ahora()}
            try:
                movimientos_col.insert_one(fila)
                nuevos += 1
            except Exception:   # índice único (cuenta, clave): ya estaba de otra descarga
                repetidos += 1
        carga = {"fecha": _ahora(), "archivo": (nombre_archivo or "")[:160], "usuario": usuario or "equipo",
                 "desde": movs[0]["fecha"], "hasta": movs[-1]["fecha"], "nuevos": nuevos, "repetidos": repetidos,
                 "saldo_contable": datos["saldo_contable"] if periodo == max(por_mes) else None, "corridos": corridos,
                 # Estaba en una descarga anterior y esta, que cubre su fecha, ya no lo trae: se avisa, nunca se borra solo
                 "ya_no_estan": [{k: p.get(k) for k in ("fecha", "descripcion", "monto", "operacion")} for p in movimientos_col.find(
                     {"estado_id": e["_id"], "previo": True, "fecha": {"$gt": res["desde"], "$lte": res["hasta"]}})
                     if _base_previo(p) not in archivo]}
        estados_col.update_one({"_id": e["_id"]}, {"$push": {"cargas_previas": carga}})
        _recalcular_previo(e["_id"])
        bancos_ordenantes.unir()   # quién hizo cada abono, si «Pagos recibidos» se cargó antes
        h = auto_conciliar(e["_id"])
        res["nuevos"] += nuevos
        res["repetidos"] += repetidos
        res["corridos"] += corridos
        res["reglas"] += h["reglas"]
        res["ligados"] += h["ligados"]
        res["meses"].append(str(e["_id"]))
    return res


# ── Lectura para pantallas y módulos ─────────────────────────────────────────

def estado_de_registros(claves: list[str], movimientos: list | None = None) -> dict:
    """{clave: {fecha, cuenta, banco, movimiento_id, estado_id}} — para que cada módulo muestre si ya está en el banco."""
    if not claves:
        return {}
    res = {}
    for m in movimientos if movimientos is not None else movimientos_col.find(
            {"claves": {"$in": list(claves)}}, {"claves": 1, "fecha": 1, "cuenta": 1, "banco": 1, "estado_id": 1}):
        for k in set(m.get("claves") or []) & set(claves):
            res[k] = {"fecha": m.get("fecha"), "cuenta": m.get("cuenta"), "banco": m.get("banco"),
                      "movimiento_id": str(m["_id"]), "estado_id": str(m.get("estado_id"))}
    return res


def marcar_en_banco(docs: list, tipo: str) -> None:
    """Pone `en_banco` ({fecha, cuenta, estado_id} o None) en cada egreso o comprobante de una lista, con una sola
    consulta. Un comprobante está en el banco si se concilió él o alguno de los pagos que salda."""
    por_doc = {}
    for d in docs:
        claves = [clave_vinculo(tipo, str(d["_id"]))]
        if tipo == "comprobante":
            for it in d.get("items") or []:
                pid, tp = it.get("payment_id"), it.get("tipo_pago")
                if pid and tp == "principal":
                    claves.append(clave_vinculo("pago", pid))
                elif pid and tp in ("cuota", "parcial") and it.get("cuota_numero") is not None:
                    claves.append(clave_vinculo(tp, pid, it.get("cuota_numero")))
                if it.get("orden_id"):
                    claves.append(clave_vinculo("orden", it["orden_id"]))
            if d.get("orden_id"):
                claves.append(clave_vinculo("orden", d["orden_id"]))
        por_doc[id(d)] = claves
    # Un comprobante en varios depósitos (el cliente pagó en partes) está en el banco solo cuando TODOS sus depósitos
    # están conciliados y ya se depositó todo lo que vale (salvo una factura al crédito, que se deposita por cuota).
    deps_de: dict = {}
    depositado: dict = {}
    if tipo == "comprobante" and docs:
        from webapp import ingresos
        ids = {str(d["_id"]): id(d) for d in docs}
        for dep in ingresos.depositos_col.find({"estado": "vigente", "partes.comprobante_id": {"$in": list(ids)}},
                                               {"partes.comprobante_id": 1, "partes.monto": 1}):
            for p in dep.get("partes") or []:
                if p["comprobante_id"] in ids:
                    k, clave = ids[p["comprobante_id"]], clave_vinculo("deposito", str(dep["_id"]))
                    deps_de.setdefault(k, set()).add(clave)
                    depositado[k] = depositado.get(k, 0.0) + float(p.get("monto") or 0)
    hallados = estado_de_registros([k for ks in por_doc.values() for k in ks] + [k for ks in deps_de.values() for k in ks])
    for d in docs:
        deps = deps_de.get(id(d))
        if not deps:
            d["en_banco"] = next((hallados[k] for k in por_doc[id(d)] if k in hallados), None)
            continue
        vale = round(float(d.get("monto_total") or 0) - float(d.get("monto_acreditado") or 0), 2)
        completo = ("monto_total" not in d or bool(forma_pago.cuotas_de(d))
                    or depositado.get(id(d), 0.0) >= vale - TOLERANCIA)
        if completo and all(k in hallados for k in deps):
            d["en_banco"] = max((hallados[k] for k in deps), key=lambda h: h.get("fecha") or "")
        else:
            d["en_banco"] = None


def _revisar_vinculos(mov: dict, cache: dict) -> list[str]:
    """Avisos si lo ligado cambió en su módulo después de conciliar (anulado, ya no pagado, monto distinto)."""
    avisos = []
    for v in (mov.get("conciliacion") or {}).get("vinculos") or []:
        r = registro(v["tipo"], v["id"], v.get("numero"), cache)
        if not r:
            avisos.append(f"«{v.get('etiqueta')}» ya no existe.")
        elif not r["valido"]:
            avisos.append(f"«{r['etiqueta']}»: {r['motivo']}")
        elif abs(abs(r["monto"]) - abs(v["monto"])) >= TOLERANCIA:
            avisos.append(f"«{r['etiqueta']}» cambió de monto ({abs(v['monto']):,.2f} → {abs(r['monto']):,.2f}).")
    return avisos


def _egresos_del_pago(pago_id: str, cache: dict) -> list[dict]:
    """Los egresos que forman un pago de egresos (una operación del banco), para mostrarlos bajo el movimiento."""
    k = ("egresos_del_pago", pago_id)
    if k not in cache:
        from webapp import egresos
        pg = bancos_lote.leer(cache, egresos.pagos_col, _oid(pago_id), {"egreso_ids": 1}) or {}
        lote, ids = bancos_lote.de(cache), [_oid(i) for i in pg.get("egreso_ids") or []]
        docs = (sorted((e for e in (lote.por_id("egresos", i) for i in dict.fromkeys(ids)) if e), key=lambda e: e.get("numero") or 0)
                if lote else egresos.egresos_col.find({"_id": {"$in": ids}},
                                                      {"numero": 1, "concepto": 1, "monto": 1, "retencion": 1}).sort("numero", 1))
        cache[k] = [{"numero": x.get("numero"), "concepto": x.get("concepto") or "", "monto": egresos.a_pagar(x),
                     "url": f"/egresos/{x['_id']}"}
                    for x in docs]
    return cache[k]


def _nombre_de_quien(quien: dict, lote) -> str:
    """El nombre de quien hizo el abono: el de Telecrédito o, por su llave, el del padrón (DNI) o Empresas (RUC)."""
    if quien.get("nombre"):
        return quien["nombre"]
    if quien.get("dni"):
        return next((_nombre_socio(s) for s in lote.todos("members") if (s.get("dni") or "").strip() == quien["dni"]), "")
    if quien.get("ruc"):
        return next((e.get("razon_social") or e.get("nombre") or "" for e in lote.todos("companies") if e.get("ruc") == quien["ruc"]), "")
    return ""


# ── El DNI del depósito completa la ficha del asociado ───────────────────────

def _socios_sin_dni(mov: dict, cache: dict) -> list[dict]:
    """[{member_id, nombre}] de los asociados de lo ligado a este abono que no tienen DNI en su ficha, si el abono trae un
    DNI que el padrón no conoce. Todo por llave: comprobante o pago → asociado."""
    dni = cruce.quien_paga(mov)["dni"]
    lote = cache["lote"]
    if not dni or mov.get("dni_de_otro") or mov["monto"] <= 0 or any((s.get("dni") or "").strip() == dni for s in lote.todos("members")):
        return []
    ids: list = []
    for cid in cruce._comprobantes_de(mov, cache):
        c = lote.por_id("comprobantes", _oid(cid)) or {}
        ids += [i.get("member_id") for i in c.get("items") or []] + list(c.get("socios") or []) + [c.get("destinatario_id")]
    for v in (mov.get("conciliacion") or {}).get("vinculos") or []:
        if v["tipo"] in ("pago", "cuota", "parcial"):
            ids.append((lote.por_id("payments", _oid(v["id"])) or {}).get("member_id"))
    socios = [(i, lote.socio(i)) for i in dict.fromkeys(ids) if i]
    return [{"member_id": i, "nombre": _nombre_socio(s)} for i, s in socios if s and not (s.get("dni") or "").strip()]


def dni_del_deposito(mov_id: str, guardar: str, email: str) -> dict:
    """¿El DNI con que se hizo el depósito es de un asociado del comprobante? Lo dice el servicio de DNI, no el parecido.
    Sin `guardar` solo responde de quién es; con `guardar` (N.º del asociado, lo confirma una persona) completa su ficha.
    Nunca reemplaza un DNI ya escrito; si es de otra persona no se vuelve a preguntar."""
    from webapp import consulta_documento, db as pdb
    from webapp.sitio import cuentas
    mov = movimientos_col.find_one({"_id": _oid(mov_id)})
    socios = _socios_sin_dni(mov, {"lote": bancos_lote.Lote()}) if mov else []
    if not socios:
        return {"ok": True, "socio": None}
    dni = cruce.quien_paga(mov)["dni"]
    if not consulta_documento.en_memoria(dni) and not cuentas.permitido(f"consulta-doc:{email}", 60, 3600):
        return {"ok": False, "error": "Hiciste muchas consultas seguidas. Espera un rato."}
    persona = consulta_documento.persona_de_dni(dni)
    if persona.get("error"):
        return {"ok": False, "error": persona["error"]}
    suyos = [s for s in socios if consulta_documento.comparar(s["nombre"], persona) != "otro"]
    if len(suyos) != 1:
        if not suyos:
            movimientos_col.update_one({"_id": mov["_id"]}, {"$set": {"dni_de_otro": True}})
        return {"ok": True, "socio": None, "nombre": persona["nombre"]}
    socio = suyos[0]
    if guardar:
        if guardar != socio["member_id"]:
            return {"ok": False, "error": "Ese DNI no es de ese asociado."}
        r = pdb.members_col.update_one({"member_id": guardar, "dni": {"$in": [None, ""]}}, {"$set": {"dni": dni}})
        if not r.modified_count:
            return {"ok": False, "error": "La ficha ya tiene un DNI."}
        pdb.add_comentario(guardar, f"DNI completado con el de su depósito del {mov['fecha'][8:10]}/{mov['fecha'][5:7]}/{mov['fecha'][:4]} ({email or 'equipo'}).")
    return {"ok": True, "socio": socio, "nombre": persona["nombre"], "dni": dni, "guardado": bool(guardar)}


def detalle_estado(estado_id: str, ver: str = "", tipo: str = "") -> dict | None:
    e = estados_col.find_one({"_id": _oid(estado_id)})
    if not e:
        return None
    lote = bancos_lote.Lote()   # todo el mes con una lectura por colección, todas a la vez
    cache: dict = {"lote": lote}
    leido = a_la_vez({"lote": lambda: lote.precargar(*bancos_lote.DEL_MES),
                      "movs": lambda: list(movimientos_col.find({"estado_id": e["_id"]}).sort("orden", 1)),
                      "hermanos": lambda: list(estados_col.find({"cuenta": e["cuenta"]}, {"cuenta": 1, "desde": 1, "hasta": 1, "resumen": 1}))})
    movs = leido["movs"]
    for m in movs:
        m["_id"] = str(m["_id"])
        conc = m.get("conciliacion") or {}
        m["conciliado"] = conc.get("estado") == "conciliado"
        m["avisos"] = _revisar_vinculos(m, cache) if m["conciliado"] else []
        for v in conc.get("vinculos") or []:
            r = registro(v["tipo"], v["id"], v.get("numero"), cache)
            v["url"] = (r or {}).get("url", "")
            if v["tipo"] == "pago_egreso":
                v["egresos"] = _egresos_del_pago(v["id"], cache)
    resumen = _resumen_conciliacion(movs)
    filtrados = [m for m in movs
                 if (not ver or (ver == "pendientes" and not m["conciliado"]) or (ver == "conciliados" and m["conciliado"])
                     or (ver == "revisar" and (m["avisos"] or (m.get("conciliacion") or {}).get("origen") == "automatico")))
                 and (not tipo or (tipo == "abonos" and m["monto"] > 0) or (tipo == "cargos" and m["monto"] < 0))]
    for m in filtrados:
        regla = _regla_de(m) if m["monto"] > 0 else None
        if regla and regla.get("accion") == "neto":
            m["aviso_niubiz"] = av = _aviso_de({**m, "_id": _oid(m["_id"])}, regla, cache)
            if av and av.get("detalle") and not m["conciliado"]:
                cands = _candidatos({**m, "_id": _oid(m["_id"])}, regla, cache)
                av["ventas_estado"] = [{**v, "pago": (r or {}).get("etiqueta", ""), "url": (r or {}).get("url", ""),
                                        "pago_motivo": (r or {}).get("motivo", ""), "pista": None if r else pista_venta(v, cache)}
                                       for v, r in pares_de_aviso({**m, "_id": _oid(m["_id"])}, av, cands, cache)]
        if not m["conciliado"] and m["monto"]:
            m["sugerencias"] = sugerencias({**m, "_id": _oid(m["_id"])}, cache)
            for s in m["sugerencias"]:
                s["para_ligar"] = [_para_ligar(v) for v in s["vinculos"]]
                for v in s["vinculos"]:
                    if v["tipo"] == "pago_egreso":
                        v["egresos"] = _egresos_del_pago(v["id"], cache)
        quien = cruce.quien_paga(m) if m["monto"] > 0 else {}
        m["quien"] = _nombre_de_quien(quien, cache["lote"]) if quien else ""
        m["dni_de"] = [s["nombre"] for s in _socios_sin_dni(m, cache)] if m["conciliado"] and quien.get("dni") else []
        m["pistas"] = [p for p in ("RUC " + quien["ruc"] if quien.get("ruc") else "", "DNI " + quien["dni"] if quien.get("dni") else "",
                                   ("Cuenta " + "-".join(bancos_bcp.cuenta_destino(m["descripcion"]))) if bancos_bcp.cuenta_destino(m["descripcion"]) else "")
                       if p]
    e["_id"] = str(e["_id"])
    e["aviso"] = " ".join(x for x in (e.get("aviso"), continuidad(leido["hermanos"]).get(e["_id"])) if x)
    hermanos = [{"_id": str(x["_id"]), "desde": x["desde"]}
                for x in leido["hermanos"]]
    return {"estado": e, "movimientos": filtrados, "resumen": resumen, "grafico": grafico_saldo(e, movs),
            "fuera_del_banco": fuera_del_banco(e["desde"], e["hasta"], cache),
            "anterior": next((x for x in sorted(hermanos, key=lambda x: x["desde"], reverse=True) if x["desde"] < e["desde"]), None),
            "siguiente": next((x for x in sorted(hermanos, key=lambda x: x["desde"]) if x["desde"] > e["desde"]), None)}


def _resumen_conciliacion(movs: list) -> dict:
    r = {"abonos": 0.0, "cargos": 0.0, "abonos_conc": 0.0, "cargos_conc": 0.0, "pendientes": 0, "revisar": 0,
         "automaticos": 0, "por_categoria": {}}
    for m in movs:
        signo = "abonos" if m["monto"] > 0 else "cargos"
        r[signo] += abs(m["monto"])
        conc = m.get("conciliacion") or {}
        if m.get("conciliado"):
            r[signo + "_conc"] += abs(m["monto"])
            if conc.get("origen") == "automatico":
                r["automaticos"] += 1
            # Grupo del cuadre: la categoría si se clasificó; si no, el tipo de registro (y la categoría del egreso)
            if conc.get("vinculos"):
                tipos = {v["tipo"] for v in conc["vinculos"]}
                grupo = ("Ingresos: pagos de socios" if tipos <= {"pago", "cuota", "parcial"} else
                         "Ingresos: comprobantes" if tipos <= {"comprobante", "pago", "cuota", "parcial"} else
                         "Ingresos: pagos web" if tipos <= {"orden"} else "Egresos" if tipos <= {"egreso"} else "Varios")
                r["por_categoria"][grupo] = round(r["por_categoria"].get(grupo, 0) + m["monto"]
                                                  + (conc.get("diferencia") or 0) * (1 if m["monto"] > 0 else -1), 2)
                if conc.get("diferencia") and conc.get("categoria"):
                    k = conc["categoria"]
                    r["por_categoria"][k] = round(r["por_categoria"].get(k, 0)
                                                  - (conc["diferencia"] if m["monto"] > 0 else -conc["diferencia"]), 2)
            else:
                k = conc.get("categoria") or "Sin categoría"
                r["por_categoria"][k] = round(r["por_categoria"].get(k, 0) + m["monto"], 2)
        else:
            r["pendientes"] += 1
        if m.get("avisos"):
            r["revisar"] += 1
    for k in ("abonos", "cargos", "abonos_conc", "cargos_conc"):
        r[k] = round(r[k], 2)
    r["total"] = len(movs)
    r["conciliados"] = len(movs) - r["pendientes"]
    # Para dibujar el cuadre: barras proporcionales al mayor monto (ingresos a la derecha, egresos a la izquierda)
    tope = max([abs(v) for v in r["por_categoria"].values()] or [1]) or 1
    r["grupos"] = sorted(({"nombre": k, "monto": v, "pct": round(48 * abs(v) / tope, 1)} for k, v in r["por_categoria"].items()),
                         key=lambda g: (-g["monto"]))
    total = r["abonos"] + r["cargos"]
    r["avance"] = round(100 * (r["abonos_conc"] + r["cargos_conc"]) / total) if total else 100
    return r


def fuera_del_banco(desde: str, hasta: str, cache: dict | None = None) -> dict:
    """Lo registrado en la plataforma en esas fechas que no está conciliado con ningún movimiento del banco
    (en cualquier cuenta cargada). Es la otra mitad del cuadre: ingresos y egresos que el banco no muestra."""
    from webapp import db as pdb
    from webapp import egresos
    cache = cache if cache is not None else {}
    ingresos, gastos = [], []
    lote = bancos_lote.de(cache)
    r = a_la_vez({"pagos": lambda: list(pdb.payments_col.find({"$or": [{"fecha_pago": {"$gte": desde, "$lte": hasta}},
                                            {"cuotas.fecha_pago": {"$gte": desde, "$lte": hasta}},
                                            {"pagos_parciales.fecha_pago": {"$gte": desde, "$lte": hasta}}]},
                                   {"_id": 1, "fecha_pago": 1, "cuotas": 1, "pagos_parciales": 1})),
                  "ordenes": lambda: list(db.web_ordenes.find({"estado": "confirmada", "fecha_pago": {"$gte": desde, "$lte": hasta}}, {"_id": 1})),
                  "egresos": lambda: list(egresos.egresos_col.find({"estado": "pagado", "fecha_pago": {"$gte": desde, "$lte": hasta}}, {"_id": 1}))})
    for p in r["pagos"]:
        pid = str(p["_id"])
        if desde <= (p.get("fecha_pago") or "") <= hasta and not p.get("cuotas") and not p.get("pagos_parciales"):
            ingresos.append(registro("pago", pid, cache=cache))
        for c in p.get("cuotas") or []:
            if desde <= (c.get("fecha_pago") or "") <= hasta:
                ingresos.append(registro("cuota", pid, c.get("numero"), cache))
        for c in p.get("pagos_parciales") or []:
            if desde <= (c.get("fecha_pago") or "") <= hasta:
                ingresos.append(registro("parcial", pid, c.get("numero"), cache))
    for o in r["ordenes"]:
        ingresos.append(registro("orden", str(o["_id"]), cache=cache))
    for e in r["egresos"]:
        gastos.append(registro("egreso", str(e["_id"]), cache=cache))
    ingresos = [r for r in ingresos if r and r["valido"]]
    gastos = [r for r in gastos if r and r["valido"]]
    # Un pago cuenta como «en el banco» si se concilió él o el comprobante / pedido que lo incluye
    enbanco = estado_de_registros([k for r in ingresos + gastos for k in r["claves"]], lote.todos("bancos_movimientos") if lote else None)
    ingresos = [r for r in ingresos if not any(k in enbanco for k in r["claves"])]
    gastos = [r for r in gastos if not any(k in enbanco for k in r["claves"])]
    return {"ingresos": sorted(ingresos, key=lambda r: r.get("fecha") or ""),
            "egresos": sorted(gastos, key=lambda r: r.get("fecha") or ""),
            "total_ingresos": round(sum(r["monto"] for r in ingresos), 2),
            "total_egresos": round(sum(-r["monto"] for r in gastos), 2)}


# ── Gráficos (geometría calculada aquí; el template solo dibuja) ─────────────

def _escala(vmin: float, vmax: float, n: int = 4) -> list[float]:
    """Marcas «redondas» del eje entre vmin y vmax."""
    import math
    rango = max(vmax - vmin, 1)
    paso = 10 ** math.floor(math.log10(rango / n))
    for m in (1, 2, 2.5, 5, 10):
        if rango / (paso * m) <= n:
            paso *= m
            break
    ini = math.floor(vmin / paso) * paso
    return [round(ini + i * paso, 2) for i in range(n + 2) if ini + i * paso <= vmax + paso]


def grafico_saldo(estado: dict, movs: list, w: int = 760, h: int = 220) -> dict:
    """Saldo al cierre de cada día del período (escalón), con lo que entró y salió ese día para el tooltip."""
    desde, hasta = date.fromisoformat(estado["desde"]), date.fromisoformat(estado["hasta"])
    saldo = estado["resumen"]["saldo_anterior"]
    por_dia: dict = {}
    for m in sorted(movs, key=lambda x: (x["fecha"], x.get("orden", 0))):
        d = por_dia.setdefault(m["fecha"], {"abonos": 0.0, "cargos": 0.0, "n": 0})
        d["abonos" if m["monto"] > 0 else "cargos"] += abs(m["monto"])
        d["n"] += 1
    dias, x = [], desde
    while x <= hasta:
        info = por_dia.get(x.isoformat(), {})
        saldo = round(saldo + info.get("abonos", 0) - info.get("cargos", 0), 2)
        dias.append({"fecha": x.isoformat(), "saldo": saldo, "abonos": round(info.get("abonos", 0), 2),
                     "cargos": round(info.get("cargos", 0), 2), "n": info.get("n", 0)})
        x += timedelta(days=1)
    valores = [estado["resumen"]["saldo_anterior"]] + [d["saldo"] for d in dias]
    marcas = _escala(min(valores), max(valores))
    lo, hi = marcas[0], marcas[-1]
    izq, der, arr, aba = 64, 12, 12, 28
    ancho, alto = w - izq - der, h - arr - aba
    def px(i):
        return round(izq + ancho * i / max(len(dias) - 1, 1), 1)
    def py(v):
        return round(arr + alto * (1 - (v - lo) / max(hi - lo, 1)), 1)
    puntos, trazo = [], f"M{izq},{py(estado['resumen']['saldo_anterior'])}"
    for i, d in enumerate(dias):
        trazo += f" H{px(i)} V{py(d['saldo'])}"
        puntos.append({**d, "x": px(i), "y": py(d["saldo"]), "ancho": round(ancho / max(len(dias) - 1, 1), 1)})
    area = trazo + f" V{arr + alto} H{izq} Z"
    return {"w": w, "h": h, "trazo": trazo, "area": area, "puntos": puntos, "base": arr + alto,
            "eje_y": [{"y": py(v), "valor": v} for v in marcas],
            "eje_x": [p for p in puntos if p["fecha"][8:] in ("01", "08", "15", "22")
                      and _dias(p["fecha"], puntos[-1]["fecha"]) > 3] + puntos[-1:]}


def _saldos_del_anio(estados: list) -> dict:
    """{empezo, termino}: saldo con que empezó y terminó el año, solo si explican el movimiento (empezó + entró − salió =
    terminó). Con un mes sin cargar en medio no cuadra y no se muestran."""
    l = sorted(estados, key=lambda e: e["desde"])
    if any((e.get("resumen") or {}).get("sin_saldo_anterior") for e in l):
        return {}
    a, b = (l[0].get("resumen") or {}).get("saldo_anterior"), (l[-1].get("resumen") or {}).get("saldo_final")
    if a is None or b is None or abs(a + sum(e["abonos"] - e["cargos"] for e in l) - b) >= 0.01:
        return {}
    return {"empezo": a, "termino": b}


def datos_comparar(estados: list) -> dict:
    """{año: {mes «01»…«12»: {ingresos, egresos, parcial}}} de una cuenta, para comparar dos años mes a mes. Un mes en curso
    es parcial: se dibuja, pero no entra en los totales que se comparan."""
    hoy, out = date.today().isoformat()[:7], {}
    for e in estados:
        out.setdefault(e["desde"][:4], {})[e["desde"][5:7]] = {
            "ingresos": round(e["abonos"], 2), "egresos": round(e["cargos"], 2), "parcial": bool(e.get("previo")) and e["desde"][:7] >= hoy}
    return out


def grafico_meses(estados: list, w: int = 760, h: int = 220) -> dict | None:
    """Abonos y cargos de cada mes cargado de una cuenta (barras agrupadas), del más antiguo al más reciente."""
    meses = sorted(estados, key=lambda e: e["desde"])[-12:]
    if not meses:
        return None
    tope = max(max(e["abonos"], e["cargos"]) for e in meses) or 1
    marcas = _escala(0, tope)
    hi = marcas[-1]
    izq, der, arr, aba = 64, 12, 12, 28
    ancho, alto = w - izq - der, h - arr - aba
    grupo = ancho / len(meses)
    barra = min(28, grupo * 0.32)
    nombres = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "set", "oct", "nov", "dic")
    cols = []
    for i, e in enumerate(meses):
        cx = izq + grupo * i + grupo / 2
        def alto_de(v):
            return round(alto * v / hi, 1)
        cols.append({"id": e["_id"], "mes": f"{nombres[int(e['desde'][5:7]) - 1]} {e['desde'][2:4]}", "cx": round(cx, 1),
                     "abonos": e["abonos"], "cargos": e["cargos"], "saldo": e["resumen"]["saldo_final"],
                     "xa": round(cx - barra - 1, 1), "xc": round(cx + 1, 1), "barra": round(barra, 1),
                     "ha": alto_de(e["abonos"]), "hc": alto_de(e["cargos"]),
                     "ya": round(arr + alto - alto_de(e["abonos"]), 1), "yc": round(arr + alto - alto_de(e["cargos"]), 1),
                     "x0": round(izq + grupo * i, 1), "gw": round(grupo, 1)})
    return {"w": w, "h": h, "cols": cols, "base": arr + alto, "alto": alto, "arr": arr,
            "eje_y": [{"y": round(arr + alto * (1 - v / hi), 1), "valor": v} for v in marcas]}


def lista_estados() -> list[dict]:
    res, por_estado = [], {}
    for m in movimientos_col.find({}, {"estado_id": 1, "monto": 1, "conciliacion": 1}):   # una consulta, no una por mes
        por_estado.setdefault(m.get("estado_id"), []).append(m)
    for e in estados_col.find({}).sort([("cuenta", 1), ("desde", -1)]):
        movs = por_estado.get(e["_id"], [])
        for m in movs:
            m["conciliado"] = (m.get("conciliacion") or {}).get("estado") == "conciliado"
        e["conc"] = _resumen_conciliacion(movs)
        e["_id"] = str(e["_id"])
        res.append(e)
    avisos = continuidad(res)
    for e in res:
        e["aviso"] = " ".join(x for x in (e.get("aviso"), avisos.get(e["_id"])) if x)
    return res


_NOMBRES_MES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "setiembre", "octubre", "noviembre", "diciembre")


def _mes_mas(periodo: str, n: int) -> str:
    i = int(periodo[:4]) * 12 + int(periodo[5:7]) - 1 + n
    return f"{i // 12}-{i % 12 + 1:02d}"


def _nombre_mes(periodo: str) -> str:
    return f"{_NOMBRES_MES[int(periodo[5:7]) - 1]} {periodo[:4]}"


def continuidad(estados: list[dict]) -> dict[str, str]:
    """{estado_id: aviso} cuando un mes no sigue al anterior cargado de su cuenta: falta uno en medio o su saldo anterior
    no es el saldo final de ese mes. Se calcula al mostrar, así vale en cualquier orden de carga."""
    out, por_cuenta = {}, {}
    for e in estados:
        por_cuenta.setdefault(e["cuenta"], []).append(e)
    for lista in por_cuenta.values():
        lista = sorted(lista, key=lambda e: e["desde"])
        for a, b in zip(lista, lista[1:]):
            debe = _mes_mas(a["desde"][:7], 1)
            if b["desde"][:7] > debe:
                ultimo = _mes_mas(b["desde"][:7], -1)
                out[str(b["_id"])] = ("Falta cargar " + _nombre_mes(debe) + (f" a {_nombre_mes(ultimo)}" if ultimo != debe else "") + ".")
                continue
            ra, rb = a.get("resumen") or {}, b.get("resumen") or {}
            if ra.get("sin_saldo_anterior") or rb.get("sin_saldo_anterior") or "saldo_final" not in ra or "saldo_anterior" not in rb:
                continue
            if abs(ra["saldo_final"] - rb["saldo_anterior"]) >= TOLERANCIA:
                out[str(b["_id"])] = (f"Empieza con {rb['saldo_anterior']:,.2f} y {_nombre_mes(a['desde'][:7])} terminó en "
                                      f"{ra['saldo_final']:,.2f}: los saldos no siguen.")
    return out


def por_anio(estados: list[dict]) -> list[dict]:
    """Los estados de cuenta agrupados por año (el más reciente primero) y, dentro, por cuenta: sus 12 meses (cargado, falta
    o aún no llega), totales y cuánto está conciliado."""
    hoy, anios = date.today().isoformat()[:7], {}
    for e in estados:
        anios.setdefault(e["desde"][:4], {}).setdefault(e["cuenta"], []).append(e)
    primeros = {c: min(e["desde"][:7] for e in estados if e["cuenta"] == c) for c in {e["cuenta"] for e in estados}}
    out = []
    for anio, cuentas in sorted(anios.items(), reverse=True):
        grupos = []
        for cuenta, lista in cuentas.items():
            lista.sort(key=lambda e: e["desde"])
            de_mes = {e["desde"][5:7]: e for e in lista}
            meses = []
            for i, nombre in enumerate(_NOMBRES_MES, 1):
                e, periodo = de_mes.get(f"{i:02d}"), f"{anio}-{i:02d}"
                meses.append({"corto": nombre[:3], "nombre": _nombre_mes(periodo), "estado": e,
                              "falta": not e and primeros[cuenta] < periodo < hoy})
            sumas = {k: sum(e["conc"][k] for e in lista) for k in ("abonos", "cargos", "abonos_conc", "cargos_conc", "pendientes", "automaticos")}
            total = sumas["abonos"] + sumas["cargos"]
            grupos.append({"cuenta": cuenta, "banco": lista[0]["banco"], "moneda": lista[0]["moneda"], "meses": meses,
                           "estados": lista[::-1], "primero": lista[0], "ultimo": lista[-1],
                           "abonos": sum(e["abonos"] for e in lista), "cargos": sum(e["cargos"] for e in lista),
                           "pendientes": sumas["pendientes"], "automaticos": sumas["automaticos"],
                           "avance": int((sumas["abonos_conc"] + sumas["cargos_conc"]) * 100 / total) if total else 0,
                           "faltan": [m["nombre"] for m in meses if m["falta"]]})
        out.append({"anio": anio, "cuentas": grupos, "n": sum(len(g["estados"]) for g in grupos),
                    "pendientes": sum(g["pendientes"] for g in grupos), "faltan": sum(len(g["faltan"]) for g in grupos)})
    return out


def buscar_registros(mov_id: str, q: str = "") -> list[dict]:
    """Búsqueda manual para ligar. Un abono: los comprobantes por cruzar (`cruce`, también sin escribir nada) y lo que aún
    no tiene comprobante. Un cargo: egresos por concepto, proveedor, N.º o monto."""
    mov = movimientos_col.find_one({"_id": _oid(mov_id)})
    q = (q or "").strip()
    if not mov:
        return []
    cache: dict = {"lote": bancos_lote.Lote()}
    if mov["monto"] > 0:
        filas = cruce.buscar_en_bancos(mov, q, cache)
        return filas + _sin_comprobante(mov, q, cache)
    lote, out = cache["lote"], []
    provs = {str(p["_id"]): p.get("nombre") or "" for p in lote.todos("proveedores")}
    for e in lote.todos("egresos"):
        if e.get("estado") == "anulado" or e.get("pago_id"):
            continue
        texto = cruce.normal(" ".join(str(x or "") for x in (e.get("numero"), e.get("concepto"), e.get("numero_doc"),
                                                             provs.get(str(e.get("proveedor_id"))), provs.get(str(e.get("reembolsar_a_id"))))))
        r = registro("egreso", str(e["_id"]), cache=cache)
        if r and (cruce._cumple(q, texto, [abs(r["monto"])]) if q else abs(abs(r["monto"]) - abs(mov["monto"])) < TOLERANCIA):
            out.append(r)
    for pg in lote.todos("egresos_pagos"):
        r = registro("pago_egreso", str(pg["_id"]), cache=cache) if pg.get("estado") == "vigente" else None
        if r and (cruce._cumple(q, cruce.normal(f"{r['etiqueta']} {pg.get('operacion')}"), [abs(r["monto"])]) if q
                  else abs(abs(r["monto"]) - abs(mov["monto"])) < TOLERANCIA):
            out.append(r)
    usadas = _ya_conciliadas([k for r in out for k in r["claves"]], excepto=mov["_id"], cache=cache)
    for r in out:
        r["ya_conciliado"] = bool(set(r["claves"]) & usadas)
    return sorted(out, key=lambda r: (r["ya_conciliado"], not r["valido"], abs(abs(r["monto"]) - abs(mov["monto"])),
                                      _dias(mov["fecha"], r.get("fecha") or "")))[:40]


def _sin_comprobante(mov: dict, q: str, cache: dict, maximo: int = 15) -> list[dict]:
    """Pagos de Cobranzas y pedidos web sin comprobante, y depósitos de Comprobantes sin conciliar. Sin texto, solo los
    del mismo monto a menos de 30 días."""
    lote, out = cache["lote"], []
    def agregar(r, texto):
        if not r or not r["valido"] or not r["monto"]:
            return
        if q:
            ok = cruce._cumple(q, cruce.normal(texto), [abs(r["monto"])])
        else:
            ok = abs(abs(r["monto"]) - mov["monto"]) < TOLERANCIA and _dias(mov["fecha"], r.get("fecha") or "") <= 30
        if ok:
            out.append(r)
    for p in lote.todos("payments"):
        m = _socio(p.get("member_id"), cache)
        texto = f"{_nombre_socio(m)} {p.get('member_id')} {m.get('dni') or ''} {p.get('periodo')} {p.get('empresa_pagadora') or ''}"
        pid = str(p["_id"])
        if p.get("cuotas") or p.get("pagos_parciales"):
            for tipo, lista in (("cuota", p.get("cuotas") or []), ("parcial", p.get("pagos_parciales") or [])):
                for c in lista:
                    if not c.get("comprobante_id"):
                        agregar(registro(tipo, pid, c.get("numero"), cache), texto)
        elif p.get("estado") == "pagado" and not p.get("comprobante_id"):
            agregar(registro("pago", pid, cache=cache), texto)
    for o in lote.todos("web_ordenes"):
        if o.get("estado") == "confirmada" and not o.get("comprobante_id"):
            agregar(registro("orden", str(o["_id"]), cache=cache), f"{o.get('nombre')} {o.get('email')} {o.get('codigo')} {o.get('operacion')}")
    for d in lote.todos("ingresos_depositos"):
        if d.get("estado") == "vigente":
            r = registro("deposito", str(d["_id"]), cache=cache)
            clientes = " ".join(f["_texto"] for f in cruce.fichas(cache) if f["id"] in {p["comprobante_id"] for p in d.get("partes") or []})
            agregar(r, f"{(r or {}).get('detalle', '')} {clientes}")
    usadas = _ya_conciliadas([k for r in out for k in r["claves"]], excepto=mov["_id"], cache=cache)
    out = [{**r, "ya_conciliado": False} for r in out if not set(r["claves"]) & usadas]
    return sorted(out, key=lambda r: (abs(abs(r["monto"]) - mov["monto"]), _dias(mov["fecha"], r.get("fecha") or "")))[:maximo]


# ── Rutas ────────────────────────────────────────────────────────────────────

def _usuario(request: Request) -> str:
    return request.session.get("user_email", "")


def _volver(destino: str, ok: str = "", error: str = "") -> RedirectResponse:
    from urllib.parse import quote
    q = ("?ok=" + quote(ok)) if ok else ("?error=" + quote(error)) if error else ""
    return RedirectResponse(destino + q, status_code=303)


def _ctx_comun() -> dict:
    return {"tipos_vinculo": TIPOS_VINCULO, "categorias_mov": catalogos.get_catalogo("categorias_movimiento_banco")}


@router.get("/bancos", response_class=HTMLResponse)
def ver_lista(request: Request):
    from webapp.app import templates, _ctx
    estados = lista_estados()
    cuentas: dict = {}
    for e in estados:
        c = cuentas.setdefault(e["cuenta"], {"cuenta": e["cuenta"], "banco": e["banco"], "moneda": e["moneda"], "estados": []})
        c["estados"].append(e)
    for c in cuentas.values():
        c["ultimo"] = max(c["estados"], key=lambda x: x["desde"])
        # El gráfico: los últimos 12 meses o un año completo (pedido del usuario, 2027-01-01)
        del_anio = {a: [x for x in c["estados"] if x["desde"][:4] == a] for a in sorted({x["desde"][:4] for x in c["estados"]}, reverse=True)}
        c["graficos"] = [{"clave": "", "nombre": "Últimos 12 meses", "g": grafico_meses(c["estados"])}] + [
            {"clave": a, "nombre": a, "g": grafico_meses(l), "abonos": sum(x["abonos"] for x in l), "cargos": sum(x["cargos"] for x in l), **_saldos_del_anio(l)}
            for a, l in del_anio.items()]
        c["comparar"] = datos_comparar(c["estados"]) if len(del_anio) > 1 else {}
        c["anio"] = c["ultimo"]["desde"][:4]   # lo que falta conciliar de otros años se ve en su año, abajo
        suyos = [x for x in c["estados"] if x["desde"][:4] == c["anio"]]
        c["pendientes"] = sum(x["conc"]["pendientes"] for x in suyos)
        c["revisar"] = sum(x["conc"]["automaticos"] for x in suyos)
    return templates.TemplateResponse(request, "bancos.html", _ctx(
        request, anios=por_anio(estados), cuentas=list(cuentas.values()), reglas=get_reglas(), acciones_regla=ACCIONES_REGLA,
        **_ctx_comun()))


def _de_a_una(cargador, *args):
    with _CANDADO_CARGA:
        return cargador(*args)


@router.post("/bancos/subir")
async def subir(request: Request, archivo: list[UploadFile] = File(...)):
    if len(archivo) > MAX_ESTADOS:
        return _volver("/bancos", error=f"Sube como máximo {MAX_ESTADOS} estados de cuenta a la vez.")
    archivos = [(a.filename or "archivo", await a.read()) for a in archivo]
    if any(len(raw) > 15_000_000 for _, raw in archivos):
        return _volver("/bancos", error="Un archivo pesa más de 15 MB.")
    return _aparte(request, "Cargando el estado de cuenta" if len(archivos) == 1 else f"Cargando {len(archivos)} estados de cuenta",
                   _subir_estados, archivos, _usuario(request))


@router.get("/bancos/duplicados", response_class=HTMLResponse)
def ver_duplicados(request: Request):
    """Operaciones repetidas entre Comprobantes, Egresos, la página web y el banco (se pide aparte desde /bancos)."""
    from webapp import duplicados
    from webapp.app import templates, _ctx
    return templates.TemplateResponse(request, "_duplicados.html", _ctx(request, **duplicados.revisar()))


def _aparte(request: Request, titulo: str, funcion, *args) -> RedirectResponse:
    """Cargar y conciliar tarda: sigue en segundo plano y el resultado llega a la pantalla en la que esté la persona."""
    trabajos.lanzar(titulo, _usuario(request), _de_a_una, funcion, *args, enlace="/bancos")
    return _volver("/bancos", ok="Archivo recibido. Puedes seguir trabajando: te avisamos aquí cuando esté conciliado.")


MAX_ESTADOS = 12   # un año


def _subir_estados(archivos: list[tuple[str, bytes]], usuario: str) -> tuple[str, str]:
    """Uno o varios PDF (p. ej. los 12 de un año), del más antiguo al más reciente sin importar cómo se eligieron. Uno que no
    sirve no detiene a los demás: se dice cuál y por qué."""
    buenos, errores = [], []
    for nombre, raw in archivos:
        try:
            buenos.append((bancos_bcp.leer(raw)["desde"], nombre, raw))
        except ValueError as e:
            errores.append(f"{nombre}: {e}")
    if buenos:
        _avisos_de_niubiz(min(buenos)[0])
    hechos, destino = [], "/bancos"
    for desde, nombre, raw in sorted(buenos, key=lambda x: x[0]):
        try:
            msg, destino = _subir_estado(raw, nombre, usuario)
            hechos.append((_nombre_mes(desde[:7]), msg))
        except ValueError as e:
            errores.append(f"{nombre}: {e}")
    if not hechos:
        raise ValueError(" · ".join(errores) or "No se cargó ningún archivo.")
    if len(hechos) == 1:
        msg = hechos[0][1]
    else:
        msg, destino = f"Cargados {len(hechos)} estados de cuenta: " + ", ".join(m for m, _ in hechos) + ".", "/bancos"
    return msg + (" No se cargó: " + " · ".join(errores) if errores else ""), destino


def _subir_estado(raw: bytes, nombre: str, usuario: str) -> tuple[str, str]:
    eid, h = cargar(raw, nombre, usuario, correo=False)
    partes = [f"{h['nuevos']} movimientos cargados"]
    if h["repetidos"]:
        partes.append(f"{h['repetidos']} ya estaban")
    if h["reglas"]:
        partes.append(f"{h['reglas']} comisiones clasificadas")
    if h["ligados"]:
        partes.append(f"{h['ligados']} ligados solos (revísalos)")
    msg = ". ".join(partes) + "." + (" " + h["aviso"] if h["aviso"] else "")
    return msg, f"/bancos/{eid}"


@router.post("/bancos/movimientos")
async def subir_movimientos(request: Request, archivo: list[UploadFile] = File(...)):
    """Durante el mes: descarga de movimientos del BCP (entran como previos del estado de cuenta) y «Pagos recibidos» de
    Telecrédito, que dice quién hizo cada abono. También acepta el reporte de Niubiz."""
    archivos = [(a.filename or "archivo", await a.read()) for a in archivo[:8]]
    if any(len(raw) > 10_000_000 for _, raw in archivos):
        return _volver("/bancos", error="Un archivo pesa más de 10 MB.")

    def cargar_y_conciliar():
        msg, mes = _cargar_archivos(archivos, _usuario(request))
        return msg, f"/bancos/{mes}" if mes else "/bancos"

    return _aparte(request, "Cargando los archivos del banco", cargar_y_conciliar)


@router.post("/bancos/reglas")
async def guardar_reglas(request: Request):
    data = await request.json()
    return {"ok": True, "reglas": set_reglas(data.get("reglas") or [])}


@router.get("/bancos/niubiz", response_class=HTMLResponse)
def ver_avisos_niubiz(request: Request, anio: str = ""):
    from webapp.app import templates, _ctx
    anio = anio if re.fullmatch(r"\d{4}", anio or "") else ""
    anio = anio or bancos_niubiz.ultimo_anio()
    lote = bancos_lote.Lote()
    r = a_la_vez({"datos": lambda: bancos_niubiz.lista(anio), "revision": bancos_niubiz.ultima_revision,
                  "lote": lambda: lote.precargar(*bancos_lote.DE_TARJETAS)})
    datos = r["datos"]
    cuenta = tarjetas.cuenta(datos["filas"], lote)
    return templates.TemplateResponse(request, "bancos_niubiz.html", _ctx(
        request, **datos, **cuenta, anio=anio, revision=r["revision"]))


def _cargar_reporte_niubiz(raw: bytes, nombre: str, usuario: str) -> tuple[dict, int]:
    h = bancos_niubiz.cargar_reporte(raw, nombre, usuario)
    # Los meses del banco de esas fechas se revisan otra vez: ahora cada depósito trae sus ventas
    # (Niubiz fecha el depósito uno o dos días después que el banco: sin margen, el último abono cargado no se revisaba)
    ligados = 0
    desde = (date.fromisoformat(h["desde"]) - timedelta(days=5)).isoformat()
    for e in list(estados_col.find({"desde": {"$lte": h["hasta"]}, "hasta": {"$gte": desde}}, {"_id": 1})):
        ligados += auto_conciliar(e["_id"])["ligados"]
    return h, ligados


def cargar_archivos(archivos: list[tuple[str, bytes]], usuario: str) -> str:
    return _cargar_archivos(archivos, usuario)[0]


def _cargar_archivos(archivos: list[tuple[str, bytes]], usuario: str) -> tuple[str, str]:
    """Movimientos del BCP, «Pagos recibidos» de Telecrédito (sus tres pestañas) y reporte de Niubiz, juntos o por separado
    y en cualquier orden: cada archivo se reconoce por su contenido. Todos se leen antes de guardar nada: si uno no sirve,
    no se carga ninguno. El banco entra primero, así lo demás ya encuentra sus abonos. Devuelve (resumen para la pantalla,
    el mes del banco que se tocó al final)."""
    banco, niubiz, ordenantes, mes = [], [], [], ""
    for nombre, raw in archivos:
        try:
            bancos_bcp.leer_movimientos(raw)
            banco.append((nombre, raw))
            continue
        except ValueError as e:
            motivo_bcp = str(e)
        try:
            ordenantes.append((nombre, bancos_ordenantes.leer(raw)))
            continue
        except ValueError as e:
            motivo_orden = str(e)
        try:
            bancos_niubiz.leer_reporte(raw, nombre)
            niubiz.append((nombre, raw))
        except ValueError as e:
            raise ValueError(f"«{nombre}» no se reconoce, y no se cargó ningún archivo. Como movimientos del BCP: {motivo_bcp} "
                             f"Como Pagos recibidos: {motivo_orden} Como reporte de Niubiz: {e}")
    ligados, partes = 0, []
    for nombre, raw in banco:
        h = cargar_movimientos(raw, nombre, usuario)
        ligados += h["ligados"]
        partes.append(f"BCP: {h['nuevos']} movimiento(s) nuevo(s)"
                      + (f", a {h['anio_corregido']} el archivo del BCP les ponía el año siguiente (se corrigió)" if h.get("anio_corregido") else "")
                      + (f", a {h['corridos']} el banco le cambió la fecha (se corrigió, sin duplicar)" if h["corridos"] else "")
                      + (f", {h['cerrados']} de un mes que ya tiene estado de cuenta" if h["cerrados"] else ""))
        mes = h["meses"][-1] if h["meses"] else mes
    if ordenantes:
        filas = sum(len(d["filas"]) for _, d in ordenantes)
        nuevas = sum(bancos_ordenantes.guardar(d["filas"], nombre, usuario) for nombre, d in ordenantes)
        for eid in sorted(bancos_ordenantes.unir(), key=str):
            ligados += auto_conciliar(eid)["ligados"]
            mes = mes or str(eid)
        sin = bancos_ordenantes.ordenantes_col.count_documents({"movimiento_id": None})
        partes.append(f"Pagos recibidos: {filas} leído(s), {nuevas} nuevo(s)" + (
            f"; {sin} aún sin su abono (falta cargar los movimientos de esos días, o hay dos iguales)" if sin else ""))
    for nombre, raw in niubiz:
        h, n = _cargar_reporte_niubiz(raw, nombre, usuario)
        ligados += n
        partes.append(f"Niubiz: {h['nuevas']} operación(es) nueva(s)")
    return ". ".join(partes) + f". Abonos y cargos ligados solos: {ligados}.", mes


@router.post("/bancos/niubiz/subir")
async def subir_reporte_niubiz(request: Request, archivo: list[UploadFile] = File(...)):
    archivos = [(a.filename or "archivo", await a.read()) for a in archivo[:8]]
    if any(len(raw) > 10_000_000 for _, raw in archivos):
        return _volver("/bancos/niubiz", error="Un archivo pesa más de 10 MB.")
    return _aparte(request, "Cargando los archivos del banco", lambda: (cargar_archivos(archivos, _usuario(request)), "/bancos/niubiz"))


@router.post("/bancos/niubiz/revisar")
def revisar_avisos_niubiz(request: Request, todo: str = Form("")):
    trabajos.lanzar("Buscando avisos de Niubiz en el correo", _usuario(request), _revisar_avisos, todo, clave="niubiz", enlace="/bancos/niubiz")
    return _volver("/bancos/niubiz", ok="En marcha. Puedes seguir trabajando: te avisamos aquí cuando termine.")


def _revisar_avisos(todo: str) -> str:
    h = bancos_niubiz.revisar_correo(dias=None if todo else 30)
    if h["errores"] and not h["leidos"]:
        raise ValueError("No se pudo leer el correo: " + "; ".join(h["errores"])[:300])
    msg = (f"{h['nuevos']} aviso(s) nuevo(s)" if h["nuevos"] else "No hay avisos nuevos") + f" ({h['leidos']} leídos)."
    if h["errores"]:
        msg += " Un buzón no respondió: " + "; ".join(h["errores"])[:200]
    return msg


# ── Comprobantes ↔ banco: que ningún comprobante quede «al aire» ─────────────

GRUPOS_COBRO = {
    "sin_deposito": ("Sin depósito", "Cobrado según la plataforma, pero no aparece en el banco: ligarlo o explicar por qué.", "red"),
    "por_cobrar":   ("Por cobrar", "Factura al crédito pendiente, o emitida antes de cobrarse.", "amber"),
    "fuera":        ("Cobrado fuera del banco", "Efectivo, otra cuenta o compensación, con su motivo.", "gray"),
    "en_banco":     ("En el banco", "Ligado a un depósito (él, su pago o su pedido web).", "green"),
    "sin_estado":   ("Sin estado de cuenta", "Su mes aún no tiene estado de cuenta cargado: no se puede verificar.", "slate"),
}


def _fecha_cobro(d: dict) -> str:
    from webapp import forma_pago
    pagadas = [c["fecha_pago"] for c in forma_pago.cuotas_de(d) if c.get("fecha_pago")]
    return d.get("fecha_pago") or (max(pagadas) if pagadas else "") or d.get("fecha_emision") or ""


def estado_cobro(d: dict, meses: list) -> str:
    """El grupo de un comprobante frente al banco (el mismo de `control_comprobantes`), para la lista de Comprobantes.
    Vacío si no aplica (notas de crédito, anulados, borradores, facturas de crédito antiguas). Usa `en_banco`
    ya calculado por `marcar_en_banco`."""
    from webapp import forma_pago
    if d.get("_tipo_doc") not in (None, "comprobante") or d.get("tipo") == "nota_credito" \
            or d.get("estado") in ("anulado", "pre_registrado") or d.get("anulado_por_nc") or not d.get("numero"):
        return ""
    if d.get("en_banco"):
        return "conciliado"
    if d.get("cobro_fuera_banco"):
        return "fuera"
    if d.get("cobro_pendiente") or (forma_pago.es_credito(d) and any(c["estado"] != "pagado" for c in forma_pago.cuotas_de(d))):
        return "por_cobrar"
    fecha = _fecha_cobro(d)
    return "sin_deposito" if any(a <= fecha <= b for a, b in meses) else "sin_estado"


def control_comprobantes(anio: str = "", desde: str = "") -> dict:
    """Cada comprobante vigente del año en un solo grupo (GRUPOS_COBRO). Meta: «Sin depósito» en cero.
    Solo lectura: lo marcan las personas (ligar en el banco, «por cobrar» o «cobrado fuera del banco»).
    `desde`: solo lo cobrado desde esa fecha («Qué toca hoy» de Cobranzas mira desde nov. 2026)."""
    from webapp import db as pdb, forma_pago
    desde = desde if re.fullmatch(r"\d{4}-\d{2}-\d{2}", desde or "") else ""
    anio = anio if re.fullmatch(r"\d{4}", anio or "") else _ahora().strftime("%Y")
    meses = [(e["desde"], e["hasta"], str(e["_id"])) for e in estados_col.find({}, {"desde": 1, "hasta": 1})]
    docs = list(pdb.comprobantes_col.find(
        {"tipo": {"$ne": "nota_credito"}, "estado": {"$nin": ["anulado", "pre_registrado"]}, "numero": {"$nin": [None, ""]},
         "anulado_por_nc": {"$ne": True},
         "$or": [{"fecha_emision": {"$regex": f"^{anio}"}}, {"fecha_pago": {"$regex": f"^{anio}"}}]},
        {"numero": 1, "tipo": 1, "fecha_emision": 1, "fecha_pago": 1, "monto_total": 1, "empresa": 1,
         "destinatario_nombre": 1, "items": 1, "orden_id": 1, "cuotas_credito": 1, "fecha_vencimiento": 1,
         "estado_credito": 1, "fecha_cobro": 1, "cobro_fuera_banco": 1, "cobro_pendiente": 1, "socios": 1,
         "monto_acreditado": 1}))
    marcar_en_banco(docs, "comprobante")
    grupos = {k: [] for k in GRUPOS_COBRO}
    for d in docs:
        fecha = _fecha_cobro(d)
        if desde and fecha < desde:
            continue
        credito_pendiente = forma_pago.es_credito(d) and any(c["estado"] != "pagado" for c in forma_pago.cuotas_de(d))
        mes = next((m for m in meses if m[0] <= fecha <= m[1]), None)
        if d.get("en_banco"):
            g = "en_banco"
        elif d.get("cobro_fuera_banco"):
            g = "fuera"
        elif credito_pendiente or d.get("cobro_pendiente"):
            g = "por_cobrar"
        elif mes:
            g = "sin_deposito"
        else:
            g = "sin_estado"
        monto = round(float(d.get("monto_total") or 0) - float(d.get("monto_acreditado") or 0), 2)
        grupos[g].append({"id": str(d["_id"]), "numero": d["numero"], "tipo": d.get("tipo", ""), "fecha": fecha,
                          "emision": d.get("fecha_emision", ""), "monto": monto,
                          "cliente": d.get("empresa") or d.get("destinatario_nombre") or ", ".join(d.get("socios") or []),
                          "en_banco": d.get("en_banco"), "fuera": d.get("cobro_fuera_banco"),
                          "pendiente": d.get("cobro_pendiente"), "credito": credito_pendiente,
                          "estado_id": mes[2] if mes else ""})
    for filas in grupos.values():
        filas.sort(key=lambda f: f["fecha"])
    anios = sorted({str(e["desde"])[:4] for e in estados_col.find({}, {"desde": 1})} | {anio}, reverse=True)
    return {"anio": anio, "grupos": grupos, "info": GRUPOS_COBRO, "total": sum(map(len, grupos.values())), "anios": anios, "desde": desde,
            "totales": {k: {"n": len(v), "monto": round(sum(f["monto"] for f in v), 2)} for k, v in grupos.items()}}


def marcar_cobro(comp_id: str, tipo: str, motivo: str, nota: str, usuario: str) -> None:
    """«fuera» = cobrado fuera del banco (motivo del catálogo); «pendiente» = aún no se cobra. No toca pagos (R3)."""
    from webapp import db as pdb
    if tipo not in ("fuera", "pendiente"):
        raise ValueError("Acción no válida.")
    if tipo == "fuera" and motivo not in catalogos.get_catalogo("motivos_cobro_fuera_banco"):
        raise ValueError("Elige el motivo.")
    campo = "cobro_fuera_banco" if tipo == "fuera" else "cobro_pendiente"
    dato = {"motivo": motivo if tipo == "fuera" else "", "nota": (nota or "").strip()[:300], "usuario": usuario,
            "fecha": _ahora()}
    if not pdb.comprobantes_col.update_one({"_id": _oid(comp_id)}, {"$set": {campo: dato}}).matched_count:
        raise ValueError("Comprobante no encontrado.")


def quitar_marca_cobro(comp_id: str) -> None:
    from webapp import db as pdb
    pdb.comprobantes_col.update_one({"_id": _oid(comp_id)}, {"$unset": {"cobro_fuera_banco": "", "cobro_pendiente": ""}})


@router.get("/bancos/comprobantes", response_class=HTMLResponse)
def ver_control_comprobantes(request: Request, anio: str = "", desde: str = ""):
    from webapp.app import templates, _ctx
    return templates.TemplateResponse(request, "bancos_comprobantes.html", _ctx(
        request, ctl=control_comprobantes(anio, desde), motivos=catalogos.get_catalogo("motivos_cobro_fuera_banco")))


@router.post("/bancos/comprobantes/{comp_id}/marcar")
def api_marcar_cobro(request: Request, comp_id: str, tipo: str = Form(""), motivo: str = Form(""), nota: str = Form(""),
                     anio: str = Form("")):
    try:
        marcar_cobro(comp_id, tipo, motivo, nota, _usuario(request))
    except ValueError as e:
        return _volver(f"/bancos/comprobantes?anio={anio}", error=str(e))
    return _volver(f"/bancos/comprobantes?anio={anio}", ok="Comprobante marcado")


@router.post("/bancos/comprobantes/{comp_id}/desmarcar")
def api_desmarcar_cobro(comp_id: str, anio: str = Form("")):
    quitar_marca_cobro(comp_id)
    return _volver(f"/bancos/comprobantes?anio={anio}", ok="Marca quitada")


def _puede_fichas(request: Request) -> bool:
    from webapp import auth
    return auth.nivel(request.session.get("user_email", ""), "members") == "editar"


@router.get("/bancos/{estado_id}", response_class=HTMLResponse)
def ver_estado(request: Request, estado_id: str, ver: str = "", tipo: str = ""):
    from webapp.app import templates, _ctx
    d = detalle_estado(estado_id, ver, tipo)
    if not d:
        return _volver("/bancos", error="Estado de cuenta no encontrado.")
    return templates.TemplateResponse(request, "banco_estado.html", _ctx(
        request, **d, completa_dni=_puede_fichas(request), f={"ver": ver, "tipo": tipo}, **_ctx_comun()))


@router.post("/bancos/{estado_id}/resugerir")
def resugerir(estado_id: str):
    e = estados_col.find_one({"_id": _oid(estado_id)}, {"_id": 1})
    if not e:
        return _volver("/bancos", error="Estado de cuenta no encontrado.")
    h = auto_conciliar(e["_id"])
    return _volver(f"/bancos/{estado_id}", ok=f"Revisado otra vez: {h['reglas']} clasificados y {h['ligados']} ligados solos.")


@router.post("/bancos/{estado_id}/archivo")
def guardar_archivo(estado_id: str, archivo_url: str = Form("")):
    url = archivo_url.strip()[:500]
    if url and not re.fullmatch(r"https://[^\s<>\"']+", url):
        return _volver(f"/bancos/{estado_id}", error="El enlace debe empezar con https:// (por ejemplo, de Drive).")
    estados_col.update_one({"_id": _oid(estado_id)}, {"$set": {"archivo_url": url}})
    return _volver(f"/bancos/{estado_id}", ok="Enlace guardado.")


@router.post("/bancos/{estado_id}/eliminar")
def eliminar_estado(request: Request, estado_id: str):
    from webapp import auth
    if not auth.puede_req(request, "bancos.eliminar"):
        return _volver(f"/bancos/{estado_id}", error="No tienes permiso para eliminar estados de cuenta. "
                                                    "Pídeselo a un administrador.")
    e = estados_col.find_one({"_id": _oid(estado_id)}, {"_id": 1})
    if e:
        movimientos_col.delete_many({"estado_id": e["_id"]})
        estados_col.delete_one({"_id": e["_id"]})
    return _volver("/bancos", ok="Estado de cuenta eliminado con sus movimientos y conciliaciones.")


@router.get("/bancos/{estado_id}/excel")
def exportar(estado_id: str):
    """Conciliación del mes para el contador: varias hojas legibles (webapp/bancos_excel.py)."""
    from webapp import bancos_excel
    r = bancos_excel.libro(estado_id)
    if not r:
        return _volver("/bancos", error="Estado de cuenta no encontrado.")
    datos, nombre = r
    return StreamingResponse(io.BytesIO(datos), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{nombre}"'})


def ventas_con_tarjeta(mov_id: str) -> list[dict]:
    """Para un abono que junta varias ventas con tarjeta (Niubiz u otra marca que liquida por separado): los pagos
    con tarjeta sin conciliar de los 20 días anteriores. Los medios salen de las reglas «abono neto» (R10).
    Solo lista: quien concilia marca cuáles son (nunca se adivina)."""
    mov = movimientos_col.find_one({"_id": _oid(mov_id)})
    if not mov or mov["monto"] <= 0:
        return []
    medios = sorted({m.strip() for r in get_reglas() if r.get("accion") == "neto"
                     for m in (r.get("medio") or "").split(",") if m.strip()}) or ["Niubiz"]
    cands = _candidatos(mov, {"accion": "neto", "medio": ", ".join(medios)}, {})
    return sorted(cands, key=lambda r: r.get("fecha") or "", reverse=True)[:40]


@router.get("/bancos/movimientos/{mov_id}/tarjeta")
def api_tarjeta(mov_id: str):
    return {"registros": [{k: r.get(k) for k in ("tipo", "id", "numero", "monto", "fecha", "etiqueta", "detalle", "valido",
                                                  "motivo")} | {"ya_conciliado": False} for r in ventas_con_tarjeta(mov_id)]}


@router.get("/bancos/movimientos/{mov_id}/buscar")
def api_buscar(mov_id: str, q: str = ""):
    campos = ("tipo", "id", "numero", "monto", "fecha", "etiqueta", "detalle", "valido", "motivo", "ya_conciliado", "clave", "url",
              "numero_doc", "clase", "cliente", "ruc", "dni", "socios", "conceptos", "medio", "emision", "pago", "vence", "cuota",
              "n_cuotas", "constancias", "total", "falta", "cruzado", "razones", "exacto", "identidad")
    return {"registros": [{k: r[k] for k in campos if k in r} for r in buscar_registros(mov_id, q)]}


@router.post("/bancos/movimientos/{mov_id}/conciliar")
async def api_conciliar(request: Request, mov_id: str):
    data = await request.json()
    try:
        conciliar(mov_id, data.get("vinculos") or [], data.get("categoria") or "", data.get("nota") or "",
                  _usuario(request), "manual")
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    mov = movimientos_col.find_one({"_id": _oid(mov_id)}) if _puede_fichas(request) else None
    return {"ok": True, "dni": bool(mov and cruce.quien_paga(mov)["dni"] and _socios_sin_dni(mov, {"lote": bancos_lote.Lote()}))}


@router.post("/bancos/movimientos/{mov_id}/dni")
async def api_dni(request: Request, mov_id: str):
    if not _puede_fichas(request):
        return JSONResponse({"ok": False, "error": "Necesitas permiso para editar Socios."}, status_code=403)
    data = await request.json()
    d = await run_in_threadpool(dni_del_deposito, mov_id, str(data.get("guardar") or ""), request.session.get("user_email", ""))
    return JSONResponse(d, status_code=200 if d["ok"] else 400)


@router.post("/bancos/movimientos/{mov_id}/confirmar")
def api_confirmar(request: Request, mov_id: str):
    """Da por bueno lo que se ligó solo (deja de estar «para revisar»)."""
    r = movimientos_col.update_one({"_id": _oid(mov_id), "conciliacion.origen": "automatico"},
                                   {"$set": {"conciliacion.origen": "manual", "conciliacion.usuario": _usuario(request),
                                             "conciliacion.fecha": _ahora()}})
    if r.modified_count:
        mov = movimientos_col.find_one({"_id": _oid(mov_id)})
        regs = [x for x in (registro(v["tipo"], v["id"], v.get("numero")) for v in (mov.get("conciliacion") or {}).get("vinculos") or []) if x]
        _completar_desde_banco(mov, regs, (mov.get("conciliacion") or {}).get("categoria") or "", _usuario(request))
    return {"ok": True}


@router.post("/bancos/movimientos/{mov_id}/quitar")
def api_quitar(request: Request, mov_id: str):
    from webapp import ingresos
    mov = movimientos_col.find_one({"_id": _oid(mov_id)}, {"conciliacion.vinculos": 1}) or {}
    deps = [v["id"] for v in (mov.get("conciliacion") or {}).get("vinculos") or [] if v.get("tipo") == "deposito"]
    desconciliar(mov_id, _usuario(request))
    # El depósito que se formó al ligar este abono (y nadie cambió después) se deshace con él: si no, sus
    # comprobantes seguirían «depositados» en esa operación sin estar en el banco
    for d in deps:
        ingresos.deshacer_de_banco(d, str(_oid(mov_id)), _usuario(request))
    return {"ok": True}
