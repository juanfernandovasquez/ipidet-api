"""Egresos de IPIDET (Finanzas → Egresos). Decisiones del usuario, 2026-11-28:

- Flujo: el ADMINISTRADOR registra → el TESORERO aprueba → el administrador paga (en BCP Telecrédito, fuera de la
  plataforma) y lo marca pagado con fecha, operación y cuenta de origen. El tesorero puede observar (vuelve a
  «registrado» con el motivo). Quien registra no aprueba su propio egreso.
- Quién aprueba: quien ocupe HOY el cargo de tesorero en el consejo directivo (IPIDET y consejo). El cargo cambia de
  persona cada cierto tiempo, así que se consulta en cada aprobación (`organizacion.quien_ocupa`), nunca se guarda una
  lista de personas. Aprueba con su usuario del panel, que debe ser uno de los correos de su ficha de socio. El nombre
  del cargo es configurable (`config.egresos_config.cargo_aprobador`, por defecto «Tesorero»). Si el cargo está vacante,
  aprueba un administrador (y la pantalla lo avisa). Cada aprobación guarda quién era el tesorero en ese momento.
- Archivos: en un Drive; cada egreso guarda los enlaces (`archivos`). No se suben archivos ni XML, ni se registra
  desde la cola de correos. Sin Telegram.
- Retención (recibos por honorarios): campo `retencion`; se paga `monto - retencion`.
- Moneda: lo pagado en dólares guarda `monto_original` y `tipo_cambio`; `monto` es siempre en soles.
- Reembolsos: si lo pagó una persona, `reembolsar_a_id` = FK a `proveedores` (tipo «persona», con su DNI o RUC y su
  cuenta o CCI); `/egresos/reembolsos` muestra cada transferencia con los gastos que devolvió. Como con el proveedor, el egreso guarda solo el vínculo.

Colecciones: `egresos` y `proveedores` (a quién paga IPIDET; distinto de `companies`, que son empleadoras).
"""
import re
from datetime import date, datetime, timezone
from urllib.parse import urlencode

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from config import catalogos
from config.mongo_client import db
from webapp import auth
from webapp.paralelo import a_la_vez

router = APIRouter()
egresos_col = db.egresos
proveedores_col = db.proveedores
# Pago de egresos (lote): lo que sale del banco en UNA operación (un Telecrédito a un beneficiario, un pago de servicio).
# Agrupa uno o varios egresos y guarda el N.º de operación del banco, que es la llave con el estado de cuenta y la que
# se usa en los cierres (decisión del usuario, 2026-12-13).
pagos_col = db.egresos_pagos

ESTADOS = {
    "registrado": ("Por aprobar", "amber"),
    "aprobado":   ("Por pagar", "blue"),
    "pagado":     ("Pagado", "green"),
    "anulado":    ("Anulado", "gray"),
}
MONEDAS = {"PEN": "Soles", "USD": "Dólares"}
_CONFIG = "egresos_config"
MAX_FILAS = 500   # filas en pantalla y, por eso, cuántas se pueden elegir a la vez; el Excel las trae todas


def asegurar_indices() -> None:
    for col, claves, opciones in ((egresos_col, [("numero", 1)], {"unique": True}),
                                  (egresos_col, [("estado", 1), ("fecha_documento", -1)], {}),
                                  (egresos_col, [("proveedor_id", 1)], {}),
                                  (egresos_col, [("origen.fila", 1)], {"unique": True, "sparse": True}),
                                  (proveedores_col, [("ruc", 1)], {}),
                                  (egresos_col, [("pago_id", 1)], {"sparse": True}),
                                  (pagos_col, [("numero", 1)], {"unique": True}),
                                  (pagos_col, [("operacion_n", 1), ("fecha", 1)],   # los 6 dígitos se repiten entre años
                                   {"unique": True, "partialFilterExpression": {"estado": "vigente"}})):
        try:
            col.create_index(claves, **opciones)
        except Exception as e:  # noqa: BLE001
            print(f"[egresos] Aviso: índice {col.name}.{claves}: {e}")
    try:   # el índice anterior no dejaba que una operación de 2025 terminara en los mismos 6 dígitos que una de 2026
        if "operacion_n_1" in pagos_col.index_information():
            pagos_col.drop_index("operacion_n_1")
    except Exception as e:  # noqa: BLE001
        print(f"[egresos] Aviso: índice operacion_n_1: {e}")


def pago_de(operacion_n: str, fecha: str = "", excepto=None) -> dict | None:
    """El pago vigente de esa operación del banco, por esas fechas (`bancos_bcp.fechas_cercanas`)."""
    from webapp import bancos_bcp
    if not operacion_n:
        return None
    return bancos_bcp.la_mas_cercana(pagos_col.find({"operacion_n": operacion_n, "estado": "vigente", "_id": {"$ne": excepto}}), fecha)


def ajustes() -> dict:
    return catalogos._cached(_CONFIG, lambda: db.config.find_one({"_id": _CONFIG}) or {})


def con_aprobacion() -> bool:
    """¿Se pide la aprobación del tesorero antes de pagar? Apagado por decisión del usuario (2026-12-13: «por el
    momento, quita eso de la aprobación del tesorero»); se vuelve a encender en Egresos → Configuración. Apagado,
    un egreso registrado ya se puede pagar y se muestra «Por pagar»; no se reescribe ningún dato."""
    return bool(ajustes().get("aprobacion_tesorero", False))


def estados() -> dict:
    """Etiquetas de estado según el ajuste: sin aprobación, lo registrado está «Por pagar»."""
    return ESTADOS if con_aprobacion() else {**ESTADOS, "registrado": ("Por pagar", "blue")}


def pagables() -> list[str]:
    return ["aprobado"] if con_aprobacion() else ["registrado", "aprobado"]


def cargo_aprobador() -> str:
    return (ajustes().get("cargo_aprobador") or "Tesorero").strip()


def tesoreros() -> list[dict]:
    """Quién ocupa hoy el cargo que aprueba, con si tiene usuario en el panel para hacerlo."""
    from webapp import organizacion
    res = organizacion.quien_ocupa(cargo_aprobador())
    for t in res:
        u = db.users.find_one({"email": {"$in": t["emails"]}, "active": {"$ne": False}}, {"email": 1}) if t["emails"] else None
        t["usuario"] = u["email"] if u else ""
        # Sus permisos vigentes, incluidos los que le da su cargo (perfiles de acceso en Usuarios)
        t["con_finanzas"] = bool(u and auth.nivel(u["email"], "egresos") == "editar")
    return res


def aprobador_de(request: Request) -> dict | None:
    """El tesorero vigente que tiene esta sesión, o None. Sin tesorero vigente, un administrador hace sus veces."""
    email = (request.session.get("user_email") or "").lower()
    vigentes = tesoreros()
    t = next((t for t in vigentes if email and email in t["emails"]), None)
    if t:
        return {"email": email, "nombre": t["nombre"], "member_id": t["member_id"], "cargo": cargo_aprobador()}
    if not vigentes and request.session.get("user_role") == "admin":
        return {"email": email, "nombre": email, "member_id": "", "cargo": f"Administrador (sin {cargo_aprobador().lower()} vigente)"}
    return None


def puede_aprobar(request: Request) -> bool:
    return con_aprobacion() and aprobador_de(request) is not None


def _usuario(request: Request) -> str:
    return request.session.get("user_email", "")


def _ahora():
    return datetime.now(timezone.utc)


def _oid(x: str):
    return ObjectId(x) if ObjectId.is_valid(x or "") and x == x.lower() else None


def siguiente_numero() -> int:
    ultimo = egresos_col.find_one({}, {"numero": 1}, sort=[("numero", -1)])
    return int((ultimo or {}).get("numero") or 0) + 1


def a_pagar(e: dict) -> float:
    return round(float(e.get("monto") or 0) - float(e.get("retencion") or 0), 2)


_ABREV_DOC = {"factura": "F", "recibo por honorarios": "RH", "boleta": "B", "factura del exterior": "FE",
              "comprobante de egreso": "CE", "foto del gasto por aplicativo": "Foto", "contrato de prácticas": "Contrato",
              "sin comprobante": "SC", "tasa": "Tasa"}


def nombre_documento(e: dict, proveedor: dict | None = None, reembolso: dict | None = None) -> str:
    """Nombre propuesto para el archivo del egreso, con la costumbre del equipo («02.07.2026_F004 - 0000153 …»):
    fecha del documento, N.º de egreso, tipo y número del comprobante y a quién se le paga (o el concepto).
    Sin caracteres que el Drive o Windows no aceptan. En una lista, pasar `proveedor` y `reembolso` ya leídos
    (también {} si no hay): así no hace una consulta por fila."""
    f = e.get("fecha_documento") or ""
    fecha = f"{f[8:10]}.{f[5:7]}.{f[:4]}" if len(f) >= 10 else "sin-fecha"
    tipo = (e.get("tipo_doc") or "").strip()
    abrev, num = _ABREV_DOC.get(tipo.lower(), tipo), (e.get("numero_doc") or "").strip()
    if num and abrev and num.upper().startswith(abrev.upper()):
        abrev = ""   # «F FCT-00064382» ya dice que es factura
    doc = " ".join(x for x in (abrev, num) if x)
    if proveedor is None and e.get("proveedor_id"):
        proveedor = proveedores_col.find_one({"_id": _oid(e["proveedor_id"])}, {"nombre": 1})
    if reembolso is None and not proveedor and e.get("reembolsar_a_id"):
        reembolso = proveedores_col.find_one({"_id": _oid(e["reembolsar_a_id"])}, {"nombre": 1})
    quien = (proveedor or {}).get("nombre") or (reembolso or {}).get("nombre") or e.get("concepto") or ""
    partes = [fecha, f"EG-{int(e.get('numero') or 0):03d}"] + ([doc] if doc else []) + ([quien.strip()] if quien.strip() else [])
    nombre = "_".join(partes)
    nombre = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", nombre)
    return re.sub(r"\s+", " ", nombre).strip()[:150]


def motivo_no_eliminar(e: dict) -> str:
    """Por qué un egreso no se puede eliminar (vacío = se puede). Lo pagado, lo que está en un pago de egresos o lo
    conciliado con el banco ya es contabilidad: eso se anula, no se borra."""
    if e.get("estado") == "pagado":
        return f"El egreso N.º {e.get('numero')} está pagado: se anula (solo un administrador), no se elimina."
    if e.get("pago_id"):
        return f"El egreso N.º {e.get('numero')} está en un pago de egresos: se anula, no se elimina."
    if db.bancos_movimientos.find_one({"claves": f"egreso:{e['_id']}"}, {"_id": 1}):
        return f"El egreso N.º {e.get('numero')} está conciliado con el banco: se anula, no se elimina."
    return ""


def eliminar(ids: list, usuario: str) -> tuple[int, list[str]]:
    """Elimina egresos registrados por error (por aprobar, por pagar o anulados sin pagar). Guarda una copia en
    `egresos_eliminados` (quién y cuándo). Devuelve (eliminados, motivos de los que no se pudieron)."""
    hechos, no = 0, []
    for e in egresos_col.find({"_id": {"$in": ids}}):
        motivo = motivo_no_eliminar(e)
        if motivo:
            no.append(motivo)
            continue
        db.egresos_eliminados.insert_one({**e, "_id": ObjectId(), "egreso_id": str(e["_id"]),
                                          "eliminado_por": usuario, "eliminado_at": _ahora()})
        egresos_col.delete_one({"_id": e["_id"]})
        hechos += 1
    return hechos, no


def beneficiario(e: dict) -> tuple[str, str]:
    """(clave, nombre) de a quién se le transfiere: el proveedor o la persona a reembolsar."""
    if e.get("reembolsar_a_id"):
        p = proveedores_col.find_one({"_id": _oid(e["reembolsar_a_id"])}, {"nombre": 1}) or {}
        return "proveedor:" + str(e["reembolsar_a_id"]), p.get("nombre") or ""
    if e.get("proveedor_id"):
        p = proveedores_col.find_one({"_id": _oid(e["proveedor_id"])}, {"nombre": 1}) or {}
        return "proveedor:" + str(e["proveedor_id"]), p.get("nombre") or ""
    return "", ""


def aplicar_reembolso(egresos: list[dict], reembolsar_a_id: str, usuario: str) -> None:
    """Pone a la persona elegida (FK a proveedores) en «Reembolsar a» de esos egresos. Lo decide quien registra el pago
    («Es un reembolso a…»), nunca se deduce. Si un egreso ya se reembolsa a otra persona, no se pisa: error."""
    rid = str(reembolsar_a_id or "").strip()
    persona = proveedores_col.find_one({"_id": _oid(rid)}, {"nombre": 1}) if _oid(rid) else None
    if not persona:
        raise ValueError("Esa persona ya no está en Proveedores: elige otra.")
    otros = [e["numero"] for e in egresos if e.get("reembolsar_a_id") and str(e["reembolsar_a_id"]) != rid]
    if otros:
        raise ValueError(f"El egreso N.º {otros[0]} ya se reembolsa a otra persona. Corrígelo en su ficha antes de juntarlo.")
    for e in egresos:
        if str(e.get("reembolsar_a_id") or "") != rid:
            egresos_col.update_one({"_id": e["_id"]}, {"$set": {"reembolsar_a_id": rid}, "$push": {"historial": _hist(
                "reembolsar a", usuario, f"{persona.get('nombre', '')} (al registrar el pago)")}})
            e["reembolsar_a_id"] = rid


def crear_pago(egresos: list[dict], fecha: str, operacion: str, usuario: str, cuenta_origen: str = "", medio: str = "",
               comision: float = 0.0, origen: str = "egresos", movimiento_id: str = "", reembolsar_a_id: str = "") -> dict:
    """Crea el pago de egresos (una operación del banco) y marca cada egreso con su `pago_id`, fecha y operación.
    Valida antes de escribir: N.º de operación (la llave con el banco), un solo beneficiario (una transferencia va a
    una cuenta). Si la operación ya es un pago vigente del mismo beneficiario, los egresos se suman a ese pago
    (`sumado: True`): una transferencia puede reembolsar varios gastos. No cambia estados: eso lo hace quien llama (R3)."""
    from webapp import bancos_bcp
    op = str(operacion or "").strip()[:40]
    op_n = bancos_bcp.normal_operacion(op)
    if not op_n:
        raise ValueError("Escribe el N.º de operación del banco: es lo que liga el pago con el estado de cuenta.")
    if not egresos:
        raise ValueError("Elige al menos un egreso.")
    if reembolsar_a_id:   # «Es un reembolso a…»: a estos egresos y a los que ya tiene esa operación (misma transferencia)
        existente = pago_de(op_n, fecha)
        ya_en_pago = list(egresos_col.find({"_id": {"$in": [_oid(i) for i in (existente or {}).get("egreso_ids") or []]}}))
        aplicar_reembolso(egresos + ya_en_pago, reembolsar_a_id, usuario)
    por_benef: dict = {}
    for e in egresos:
        por_benef.setdefault(beneficiario(e), []).append(e["numero"])
    if len(por_benef) > 1:
        detalle = "; ".join(f"N.º {', '.join(map(str, ns))} → {n or 'sin proveedor'}" for (_, n), ns in por_benef.items())
        raise ValueError(f"Cada transferencia va a una sola cuenta: estos egresos van a beneficiarios distintos ({detalle}). "
                         f"Si es un reembolso a quien pagó por IPIDET, elige a esa persona en «Es un reembolso a» al registrar "
                         f"el pago y se pondrá en todos.")
    ya = [e["numero"] for e in egresos if e.get("pago_id")]
    if ya:
        raise ValueError(f"El egreso N.º {ya[0]} ya está en otro pago.")
    clave, nombre = next(iter(por_benef))
    existente = pago_de(op_n, fecha)
    if existente:   # misma operación = misma transferencia: se suman a ese pago (pedido del usuario, 2026-12-13)
        return _sumar_a_pago(existente, egresos, clave, nombre, usuario, comision, cuenta_origen, medio)
    ultimo = pagos_col.find_one({}, {"numero": 1}, sort=[("numero", -1)])
    total = round(sum(a_pagar(e) for e in egresos), 2)
    doc = {"numero": int((ultimo or {}).get("numero") or 0) + 1, "fecha": fecha, "operacion": op, "operacion_n": op_n,
           "egreso_ids": [str(e["_id"]) for e in egresos], "total": total, "comision": round(float(comision or 0), 2),
           "beneficiario": nombre, "beneficiario_clave": clave, "cuenta_origen": cuenta_origen, "medio_pago": medio,
           "estado": "vigente", "origen": origen, "movimiento_id": movimiento_id, "usuario": usuario, "created_at": _ahora()}
    doc["_id"] = pagos_col.insert_one(doc).inserted_id
    for e in egresos:
        cambios = {"pago_id": str(doc["_id"]), "operacion": op}
        if not e.get("fecha_pago"):
            cambios["fecha_pago"] = fecha
        if cuenta_origen and not e.get("cuenta_origen"):
            cambios["cuenta_origen"] = cuenta_origen
        if medio and not e.get("medio_pago"):
            cambios["medio_pago"] = medio
        egresos_col.update_one({"_id": e["_id"]}, {"$set": cambios, "$push": {"historial": _hist(
            "en pago", usuario, f"Pago N.º {doc['numero']} · operación {op}")}})
    return doc


def _sumar_a_pago(p: dict, egresos: list[dict], clave: str, nombre: str, usuario: str, comision: float,
                  cuenta_origen: str, medio: str) -> dict:
    """Suma egresos a un pago que ya tiene esa operación (p. ej. un reembolso de varios gastos en una sola
    transferencia). Solo si van al mismo beneficiario. Toman la fecha del pago; el total se recalcula y, si el pago
    estaba conciliado con el banco, esa conciliación vuelve a pendiente (el monto cambió)."""
    # Se compara con los egresos que el pago tiene HOY (si a uno se le puso después «Reembolsar a», manda eso)
    actuales = list(egresos_col.find({"_id": {"$in": [_oid(i) for i in p.get("egreso_ids") or []]}}))
    distintos = sorted({(n or "sin proveedor ni «Reembolsar a»", x["numero"]) for x in actuales
                        for c, n in [beneficiario(x)] if c != clave}, key=lambda t: t[1])
    if distintos:
        a_quien = ", ".join(f"N.º {num} → {n}" for n, num in distintos)
        raise ValueError(f"La operación {p['operacion']} ya es el pago N.º {p['numero']} ({a_quien}), y este egreso va a "
                         f"{nombre or 'nadie (sin proveedor ni «Reembolsar a»)'}. Una operación es una transferencia a una sola "
                         f"cuenta: si es un reembolso a una persona, elígela en «Es un reembolso a» y se pondrá en todos los "
                         f"egresos de esa operación. No se cambió nada.")
    ids = list(p.get("egreso_ids") or []) + [str(e["_id"]) for e in egresos if str(e["_id"]) not in (p.get("egreso_ids") or [])]
    total = round(sum(a_pagar(x) for x in egresos_col.find({"_id": {"$in": [_oid(i) for i in ids]}})), 2)
    cambios = {"egreso_ids": ids, "total": total, "beneficiario": nombre, "beneficiario_clave": clave, "updated_at": _ahora()}
    if comision and not p.get("comision"):
        cambios["comision"] = round(float(comision), 2)
    for k, v in (("cuenta_origen", cuenta_origen), ("medio_pago", medio)):
        if v and not p.get(k):
            cambios[k] = v
    pagos_col.update_one({"_id": p["_id"]}, {"$set": cambios, "$push": {"historial": _hist(
        "egresos sumados", usuario, "N.º " + ", ".join(str(e["numero"]) for e in egresos))}})
    for e in egresos:
        sets = {"pago_id": str(p["_id"]), "operacion": p["operacion"]}
        if not e.get("fecha_pago"):
            sets["fecha_pago"] = p["fecha"]
        egresos_col.update_one({"_id": e["_id"]}, {"$set": sets, "$push": {"historial": _hist(
            "en pago", usuario, f"Pago N.º {p['numero']} · operación {p['operacion']}")}})
    soltado = _soltar_del_banco(p, f"se sumaron egresos al pago N.º {p['numero']}")
    return {**p, **cambios, "sumado": True, "soltado": soltado}


def resumen_pagos(pago_ids) -> dict:
    """{pago_id: {numero, operacion, n, total, comision, fecha, beneficiario}} en una sola consulta: cuántos egresos
    lleva cada N.º de operación."""
    oids = [o for o in {_oid(i) for i in pago_ids if i} if o]
    if not oids:
        return {}
    return {str(p["_id"]): {"numero": p.get("numero"), "operacion": p.get("operacion"), "n": len(p.get("egreso_ids") or []),
                            "total": p.get("total") or 0, "comision": p.get("comision") or 0, "fecha": p.get("fecha"),
                            "beneficiario": p.get("beneficiario") or ""}
            for p in pagos_col.find({"_id": {"$in": oids}}, {"numero": 1, "operacion": 1, "egreso_ids": 1, "total": 1,
                                                             "comision": 1, "fecha": 1, "beneficiario": 1})}


def quitar_de_pago(e: dict, usuario: str) -> None:
    """Saca un egreso (anulado) de su pago: el pago se recalcula y, si queda vacío, se anula."""
    if not e.get("pago_id"):
        return
    p = pagos_col.find_one({"_id": _oid(e["pago_id"])})
    egresos_col.update_one({"_id": e["_id"]}, {"$unset": {"pago_id": "", "operacion": ""},
                                               "$push": {"historial": _hist("fuera del pago", usuario, f"Pago N.º {(p or {}).get('numero', '?')}")}})
    if not p:
        return
    _soltar_del_banco(p, "se sacó un egreso del pago")
    resto = [x for x in p.get("egreso_ids") or [] if x != str(e["_id"])]
    total = round(sum(a_pagar(x) for x in egresos_col.find({"_id": {"$in": [_oid(i) for i in resto]}})), 2)
    pagos_col.update_one({"_id": p["_id"]}, {"$set": {"egreso_ids": resto, "total": total,
                                                      **({} if resto else {"estado": "anulado"})}})


def _soltar_del_banco(pago: dict, motivo: str) -> bool:
    """Si el pago estaba conciliado con un movimiento del banco, esa conciliación vuelve a pendiente (ya no cuadraría):
    se vuelve a ligar en Bancos, sola si la operación y el monto coinciden."""
    from webapp import bancos
    mov = db.bancos_movimientos.find_one({"claves": f"pago_egreso:{pago['_id']}"}, {"_id": 1})
    if not mov:
        return False
    bancos.desconciliar(str(mov["_id"]), f"Egresos: {motivo}")
    return True


def editar_pago(pago_id: str, form, usuario: str) -> tuple[dict, bool]:
    """Corrige fecha, N.º de operación, comisión, cuenta y medio de un pago de egresos. El cambio llega a sus egresos
    (operación y la fecha que venía del pago). Si estaba conciliado y cambia la operación o el monto, la conciliación
    vuelve a pendiente. Devuelve (pago, se soltó del banco)."""
    from webapp import bancos_bcp
    p = pagos_col.find_one({"_id": _oid(pago_id), "estado": "vigente"})
    if not p:
        raise ValueError("Ese pago ya no existe.")
    fecha = _fecha(str(form.get("fecha") or ""), "Fecha de pago", obligatoria=True)
    op = str(form.get("operacion") or "").strip()[:40]
    op_n = bancos_bcp.normal_operacion(op)
    if not op_n:
        raise ValueError("Escribe el N.º de operación del banco.")
    otro = pago_de(op_n, fecha, excepto=p["_id"])
    if otro:
        raise ValueError(f"La operación {op} ya está en el pago N.º {otro['numero']}. Para juntar este egreso con ese pago, "
                         f"usa «Sacar este egreso del pago» y luego «Guardar operación» con {op}: se suma a ese pago.")
    comision = _num(form.get("comision") or 0, "Comisión") if str(form.get("comision") or "").strip() else 0.0
    cambios = {"fecha": fecha, "operacion": op, "operacion_n": op_n, "comision": round(comision, 2),
               "cuenta_origen": str(form.get("cuenta_origen") or "")[:40], "medio_pago": str(form.get("medio_pago") or "").strip()[:60],
               "updated_at": _ahora()}
    rid = str(form.get("reembolsar_a_id") or "").strip()
    if rid:
        suyos = list(egresos_col.find({"_id": {"$in": [_oid(i) for i in p.get("egreso_ids") or []]}}))
        aplicar_reembolso(suyos, rid, usuario)
        cambios["beneficiario_clave"], cambios["beneficiario"] = beneficiario(suyos[0]) if suyos else ("", "")
    antes = {k: p.get(k) for k in ("fecha", "operacion", "comision")}
    pagos_col.update_one({"_id": p["_id"]}, {"$set": cambios, "$push": {"historial": _hist("editado", usuario, f"antes: {antes}")}})
    ids = [_oid(i) for i in p.get("egreso_ids") or []]
    egresos_col.update_many({"_id": {"$in": ids}}, {"$set": {"operacion": op},
                                                    "$push": {"historial": _hist("pago editado", usuario, f"Pago N.º {p['numero']} · operación {op}")}})
    if fecha != p.get("fecha"):   # la fecha de cada egreso que venía de este pago
        egresos_col.update_many({"_id": {"$in": ids}, "fecha_pago": p.get("fecha")}, {"$set": {"fecha_pago": fecha}})
    soltado = False
    if op_n != p.get("operacion_n") or abs(round(comision, 2) - float(p.get("comision") or 0)) >= 0.005:
        soltado = _soltar_del_banco(p, f"se corrigió el pago N.º {p['numero']}")
    return {**p, **cambios}, soltado


class ErroresFormulario(ValueError):
    """Todos los errores de un formulario a la vez, por campo ({nombre del campo: mensaje}), para mostrarlos junto a
    cada campo sin borrar lo que se escribió."""
    def __init__(self, errores: dict):
        self.errores = errores
        super().__init__(" ".join(errores.values()))


def _quiere_json(request: Request) -> bool:
    return "application/json" in (request.headers.get("accept") or "")


def _num(valor, nombre: str, minimo: float = 0) -> float:
    try:
        n = round(float(str(valor or "0").replace(",", "").strip() or 0), 4)
    except ValueError:
        raise ValueError(f"{nombre}: no es un número.")
    if n < minimo:
        raise ValueError(f"{nombre}: escribe un valor mayor que cero." if minimo > 0 else f"{nombre}: no puede ser negativo.")
    if n > 10_000_000:
        raise ValueError(f"{nombre}: el valor es demasiado grande.")
    return n


def _fecha(valor: str, nombre: str, obligatoria: bool = False) -> str:
    v = (valor or "").strip()
    if not v:
        if obligatoria:
            raise ValueError(f"Falta {nombre.lower()}.")
        return ""
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise ValueError(f"{nombre}: fecha no válida.")


def observaciones_de(e: dict, excluir_id=None) -> list[str]:
    """Lo que conviene revisar de un egreso (no impide guardarlo)."""
    obs = []
    tipo = e.get("tipo_doc") or ""
    if tipo in ("Factura", "Recibo por honorarios") and not e.get("proveedor_id"):
        obs.append("Falta el proveedor con su RUC.")
    if tipo in TIPOS_CON_NUMERO and not e.get("numero_doc"):
        obs.append("Falta el número del comprobante.")
    if e.get("numero_doc") and e.get("proveedor_id"):
        q = {"numero_doc": e["numero_doc"], "proveedor_id": e["proveedor_id"], "estado": {"$ne": "anulado"}}
        if excluir_id:
            q["_id"] = {"$ne": excluir_id}
        otro = egresos_col.find_one(q, {"numero": 1})
        if otro:
            obs.append(f"El mismo comprobante ya está en el egreso N.º {otro['numero']}.")
    if e.get("moneda") == "USD" and e.get("monto_original") and e.get("tipo_cambio"):
        if abs(round(e["monto_original"] * e["tipo_cambio"], 2) - float(e.get("monto") or 0)) > 0.1:
            obs.append("El monto en soles no coincide con el monto en dólares por el tipo de cambio.")
    return obs


def _limpio(f, previo: dict | None = None) -> dict:
    """Valida todo el formulario y devuelve los datos; si algo está mal, lanza ErroresFormulario con TODOS los errores
    por campo (las mismas reglas que la pantalla revisa mientras se escribe)."""
    t = lambda k, n=300: re.sub(r"\s+", " ", str(f.get(k) or "")).strip()[:n]  # noqa: E731
    errores: dict = {}

    def campo(nombre, fn):
        try:
            return fn()
        except ValueError as e:
            errores[nombre] = str(e)
            return 0
    concepto = t("concepto", 400)
    if not concepto:
        errores["concepto"] = "Escribe el concepto."
    moneda = f.get("moneda") if f.get("moneda") in MONEDAS else "PEN"
    datos = {
        "concepto": concepto, "categoria": t("categoria", 80), "tipo_doc": t("tipo_doc", 60),
        "numero_doc": t("numero_doc", 60).upper(),
        "fecha_documento": campo("fecha_documento", lambda: _fecha(f.get("fecha_documento"), "Fecha del documento", obligatoria=True)),
        "moneda": moneda, "retencion": campo("retencion", lambda: _num(f.get("retencion"), "Retención")),
        "evento_id": t("evento_id", 24) if _oid(t("evento_id", 24)) else "",
        "notas": str(f.get("notas") or "").strip()[:2000],
    }
    if datos["categoria"] and datos["categoria"] not in catalogos.get_catalogo("categorias_egreso"):
        errores["categoria"] = "Elige una categoría de la lista (se edita en Configuración)."
    if moneda == "USD":
        datos["monto_original"] = campo("monto_original", lambda: _num(f.get("monto_original"), "Monto en dólares", 0.01))
        datos["tipo_cambio"] = campo("tipo_cambio", lambda: _num(f.get("tipo_cambio"), "Tipo de cambio", 0.01))
        datos["monto"] = round((datos["monto_original"] or 0) * (datos["tipo_cambio"] or 0), 2)
    else:
        datos["monto"] = round(campo("monto", lambda: _num(f.get("monto"), "Monto", 0.01)) or 0, 2)
        datos["monto_original"] = datos["monto"]
        datos["tipo_cambio"] = 1
    if datos["monto"] and (datos["retencion"] or 0) > datos["monto"]:
        errores["retencion"] = "La retención no puede ser mayor que el monto."
    prov = t("proveedor_id", 24)
    if prov and not (_oid(prov) and proveedores_col.find_one({"_id": _oid(prov)}, {"_id": 1})):
        errores["proveedor_id"] = "Ese proveedor ya no existe: elige otro."
    datos["proveedor_id"] = prov if "proveedor_id" not in errores else ""
    reemb = t("reembolsar_a_id", 24)
    if reemb and not (_oid(reemb) and proveedores_col.find_one({"_id": _oid(reemb)}, {"_id": 1})):
        errores["reembolsar_a_id"] = "Esa persona ya no está en Proveedores: elige otra."
    datos["reembolsar_a_id"] = reemb if "reembolsar_a_id" not in errores else ""
    archivos = []
    for u in f.getlist("archivo") if hasattr(f, "getlist") else []:
        u = str(u).strip()
        if not u:
            continue
        if not re.match(r"https://", u):
            errores["archivo"] = "Los enlaces deben empezar con https:// (enlace del Drive)."
        archivos.append(u[:600])
    datos["archivos"] = archivos[:10]
    if errores:
        raise ErroresFormulario(errores)
    return datos


def _hist(accion: str, usuario: str, detalle: str = "") -> dict:
    return {"fecha": _ahora(), "accion": accion, "usuario": usuario, "detalle": detalle[:300]}


def _volver(ruta: str = "/egresos", **q) -> RedirectResponse:
    return RedirectResponse(ruta + ("?" + urlencode(q) if q else ""), status_code=303)


def _ctx_comun() -> dict:
    proveedores = [{**p, "_id": str(p["_id"])} for p in proveedores_col.find(
        {}, {"nombre": 1, "ruc": 1, "tipo": 1, "banco": 1, "cuenta": 1, "cci": 1, "email": 1, "notas": 1}).sort("nombre", 1)]
    return {"estados": estados(), "con_aprobacion": con_aprobacion(), "pagables": pagables(), "monedas": MONEDAS, "categorias": catalogos.get_catalogo("categorias_egreso"),
            "tipos_doc": catalogos.get_catalogo("tipos_comprobante_egreso"),
            "proveedores": proveedores,
            "cuentas": [m for m in (db.config.find_one({"_id": "sitio_metodos_pago"}) or {}).get("valores") or []
                        if m.get("tipo") in ("deposito", "yape", "plin", "billetera")],
            "medios": catalogos.get_catalogo("medios_pago"),
            "personas": [{"_id": p["_id"], "nombre": p.get("nombre", "")} for p in proveedores if p.get("tipo") == "persona"],
            "bancos_catalogo": catalogos.get_catalogo("bancos"), "etiquetas_catalogo": catalogos.get_catalogo("etiquetas_egreso"),
            "tipos_con_numero": list(TIPOS_CON_NUMERO)}


TIPOS_CON_NUMERO = ("Factura", "Boleta", "Recibo por honorarios", "Factura del exterior")


def _datos_form(e: dict) -> dict:
    """Lo que la pantalla del egreso necesita para llenar el formulario (solo texto y números)."""
    usd = e.get("moneda") == "USD"
    v = lambda k: "" if e.get(k) is None else e.get(k)  # noqa: E731
    return {"id": str(e.get("_id") or ""), "numero": e.get("numero") or "", "moneda": e.get("moneda") or "PEN",
            **{k: v(k) for k in ("concepto", "fecha_documento", "categoria", "proveedor_id", "evento_id", "tipo_doc",
                                 "numero_doc", "reembolsar_a_id", "notas")},
            "monto": "" if usd else v("monto"), "monto_original": v("monto_original") if usd else "",
            "tipo_cambio": v("tipo_cambio") if usd else "", "retencion": e.get("retencion") or ""}


def _personas_reembolso() -> list[str]:
    """Ids de quienes ya recibieron reembolsos: el buscador los muestra primero."""
    return [str(x) for x in egresos_col.distinct("reembolsar_a_id") if x]


# ── Lista ─────────────────────────────────────────────────────────────────────

VISTAS = {"todos": "Todos", "por_aprobar": "Por aprobar", "por_pagar": "Por pagar", "reembolsos": "Por reembolsar",
          "pagados": "Pagados", "revisar": "Para revisar"}
SIN = "sin:"   # «sin:<etiqueta>» en el filtro = los que no la tienen


def filtros_lista(vista: str = "todos", mes: str = "", categoria: str = "", buscar: str = "", proveedor: str = "",
                  etiqueta: str = "") -> dict:
    """Los filtros de la lista. La pantalla y su Excel los reciben de aquí: un filtro nuevo llega a los dos."""
    return {"vista": vista, "mes": mes, "categoria": categoria, "buscar": buscar, "proveedor": proveedor, "etiqueta": etiqueta}


def _filtros_en_palabras(f: dict) -> str:
    """Los filtros puestos, para la cabecera del Excel."""
    partes = [VISTAS.get(f["vista"], "Todos")]
    if re.fullmatch(r"\d{4}-\d{2}", f["mes"]):
        partes.append(f"mes {f['mes'][5:]}/{f['mes'][:4]}")
    if f["categoria"]:
        partes.append(f"categoría «{f['categoria']}»")
    if _oid(f["proveedor"]):
        p = proveedores_col.find_one({"_id": _oid(f["proveedor"])}, {"nombre": 1}) or {}
        partes.append(f"proveedor o persona «{p.get('nombre', '')}»")
    if f["etiqueta"]:
        sin = f["etiqueta"].startswith(SIN)
        partes.append(f"{'sin' if sin else 'con'} la etiqueta «{f['etiqueta'][len(SIN):] if sin else f['etiqueta']}»")
    if f["buscar"].strip():
        partes.append(f"búsqueda «{f['buscar'].strip()[:80]}»")
    return " · ".join(partes)


def _filtro(vista: str, mes: str = "", categoria: str = "", buscar: str = "", proveedor: str = "", etiqueta: str = "") -> dict:
    q: dict = {}
    if vista == "por_aprobar" and con_aprobacion():
        q["estado"] = "registrado"
    elif vista in ("por_pagar", "por_aprobar"):
        q["estado"] = {"$in": pagables()}
    elif vista == "pagados":
        q["estado"] = "pagado"
    elif vista == "reembolsos":
        q.update(estado={"$in": ["registrado", "aprobado"]}, reembolsar_a_id={"$nin": ["", None]})
    elif vista == "revisar":
        q["observaciones.0"] = {"$exists": True}
        q["estado"] = {"$ne": "anulado"}
    else:
        q["estado"] = {"$ne": "anulado"}
    y = q.setdefault("$and", [])
    if re.fullmatch(r"\d{4}-\d{2}", mes or ""):   # el mes de la fecha de pago (sin pagar: el del documento)
        y.append({"$or": [{"fecha_pago": {"$regex": f"^{mes}"}},
                          {"fecha_pago": {"$in": [None, ""]}, "fecha_documento": {"$regex": f"^{mes}"}}]})
    if categoria:
        q["categoria"] = categoria
    if etiqueta.startswith(SIN):
        q["etiquetas"] = {"$ne": etiqueta[len(SIN):]}
    elif etiqueta:
        q["etiquetas"] = etiqueta
    if _oid(proveedor):   # un proveedor o una persona: sus gastos y lo que se le reembolsa
        y.append({"$or": [{"proveedor_id": proveedor}, {"reembolsar_a_id": proveedor}]})
    if buscar.strip():
        rx = {"$regex": re.escape(buscar.strip()[:80]), "$options": "i"}
        ids = [str(p["_id"]) for p in proveedores_col.find({"$or": [{"nombre": rx}, {"ruc": rx}]}, {"_id": 1})]
        y.append({"$or": [{"concepto": rx}, {"numero_doc": rx}, {"operacion": rx}, {"proveedor_id": {"$in": ids}},
                          {"reembolsar_a_id": {"$in": ids}}]})
    if not y:
        del q["$and"]
    return q


# La fecha que ordena todo es la de pago (decisión del usuario, 2026-12-13); lo que aún no se paga, por la del documento.
_FECHA_ORDEN = {"$cond": [{"$gt": [{"$ifNull": ["$fecha_pago", ""]}, ""]}, "$fecha_pago", {"$ifNull": ["$fecha_documento", ""]}]}


def _ordenados(q: dict, desc: bool = True, limite: int = 0) -> list[dict]:
    d = -1 if desc else 1
    etapas = [{"$match": q}, {"$addFields": {"_fecha_orden": _FECHA_ORDEN}}, {"$sort": {"_fecha_orden": d, "numero": d}}]
    if limite:
        etapas.append({"$limit": limite})
    return list(egresos_col.aggregate(etapas))


@router.get("/egresos")
def lista(request: Request, f: dict = Depends(filtros_lista)):
    from webapp.app import templates, _ctx
    mes = f["mes"]
    todas = _ordenados(_filtro(**f), desc=True)   # los totales son de todas; en pantalla, las primeras
    filas = todas[:MAX_FILAS]
    from webapp import bancos
    contar = lambda k: [{"$match": _filtro(k)}, {"$count": "n"}]  # noqa: E731
    r = a_la_vez({
        "pagos": lambda: resumen_pagos([e.get("pago_id") for e in filas]),   # cuántos egresos lleva cada N.º de operación
        "comun": _ctx_comun, "banco": lambda: bancos.marcar_en_banco(filas, "egreso"),   # ¿ya aparece en un estado de cuenta conciliado?
        "etiquetas": lambda: sorted(egresos_col.distinct("etiquetas")), "tesoreros": tesoreros,
        # Contadores de las pestañas y resúmenes en UNA consulta (antes eran siete idas a la base)
        "facetas": lambda: next(egresos_col.aggregate([{"$facet": {
            **{k: contar(k) for k in (("por_aprobar",) if con_aprobacion() else ()) + ("por_pagar", "reembolsos", "revisar")},
            # Resumen: por mes y por categoría (pagados y por pagar), de los últimos 12 meses
            "resumen_mes": [
                {"$match": {"estado": {"$in": ["aprobado", "pagado"]}}},
                {"$addFields": {"_f": _FECHA_ORDEN}},
                {"$match": {"_f": {"$gte": f"{date.today().year - 1}-{date.today().month:02d}"}}},
                {"$group": {"_id": {"$substr": ["$_f", 0, 7]}, "total": {"$sum": "$monto"}, "n": {"$sum": 1}}},
                {"$sort": {"_id": -1}}, {"$limit": 12}],
            "resumen_cat": [
                {"$match": {"estado": {"$in": ["aprobado", "pagado"]}}},
                {"$addFields": {"_f": _FECHA_ORDEN}},
                {"$match": {"_f": {"$regex": f"^{mes}"}} if re.fullmatch(r"\d{4}-\d{2}", mes or "") else {}},
                {"$group": {"_id": "$categoria", "total": {"$sum": "$monto"}}}, {"$sort": {"total": -1}}],
        }}]), {})})
    pagos_info, facetas, comun = r["pagos"], r["facetas"], r["comun"]
    provs = {p["_id"]: p for p in comun["proveedores"]}
    for e in filas:
        e["_id"] = str(e["_id"])
        e["a_pagar"] = a_pagar(e)
        e["proveedor"] = provs.get(e.get("proveedor_id") or "", {})
        e["reembolso"] = provs.get(e.get("reembolsar_a_id") or "", {})
        e["nombre_doc"] = nombre_documento(e, e["proveedor"], e["reembolso"])
        e["eliminable"] = e.get("estado") != "pagado" and not e.get("pago_id")
    conteos = {k: ((facetas.get(k) or [{}])[0] or {}).get("n", 0)
               for k in (("por_aprobar",) if con_aprobacion() else ()) + ("por_pagar", "reembolsos", "revisar")}
    return templates.TemplateResponse(request, "egresos.html", _ctx(
        request, filas=filas, n_total=len(todas), pagos_info=pagos_info, **f,
        conteos=conteos, total=round(sum(e["monto"] for e in todas), 2), total_a_pagar=round(sum(a_pagar(e) for e in todas), 2),
        resumen_mes=facetas.get("resumen_mes", []), resumen_cat=facetas.get("resumen_cat", []), puede_aprobar=puede_aprobar(request),
        etiquetas_filtro=list(dict.fromkeys(catalogos.get_catalogo("etiquetas_egreso") + r["etiquetas"])),
        tesoreros=r["tesoreros"], cargo_aprobador=cargo_aprobador(), cargos=list(dict.fromkeys(catalogos.get_catalogo("cargos_consejo"))),
        **comun))


# ── Etiquetas ─────────────────────────────────────────────────────────────────

@router.post("/egresos/etiquetar")
async def etiquetar(request: Request):
    """Pone o quita una etiqueta (catálogo `etiquetas_egreso`, p. ej. «Cargado en la plataforma») a uno o varios egresos.
    Solo es una marca del equipo: no cambia el estado, el pago ni la conciliación."""
    ids, form = await _ids(request)
    etiqueta, poner = str(form.get("etiqueta") or "").strip()[:80], str(form.get("poner") or "") == "1"
    error = ""
    if not ids:
        error = "Elige al menos un egreso."
    elif not etiqueta or (poner and etiqueta not in catalogos.get_catalogo("etiquetas_egreso")):
        error = "Elige una etiqueta de la lista (se edita en Configuración)."
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400) if _quiere_json(request) else _volver_a(_destino(form), error=error)
    q = {"_id": {"$in": ids}, "estado": {"$ne": "anulado"}, "etiquetas": {"$ne": etiqueta} if poner else etiqueta}
    n = egresos_col.update_many(q, {("$addToSet" if poner else "$pull"): {"etiquetas": etiqueta}, "$push": {"historial": _hist(
        "etiqueta puesta" if poner else "etiqueta quitada", _usuario(request), etiqueta)}}).modified_count
    msg = f"«{etiqueta}» {'puesta en' if poner else 'quitada de'} {n} egreso(s)."
    if n < len(ids):
        msg += f" {len(ids) - n} ya {'la tenía(n)' if poner else 'no la tenía(n)'} o está(n) anulado(s)."
    return {"ok": True, "n": n, "mensaje": msg} if _quiere_json(request) else _volver_a(_destino(form), ok=msg)


# ── Reembolsos: lo devuelto y lo que falta devolver a cada persona ────────────

ESTADOS_REEMBOLSO = {"pendiente": ("Por reembolsar", "blue"), "hecho": ("Reembolsado", "green"),
                     "sin_operacion": ("Reembolsado, sin N.º de operación", "amber")}


def reembolsos(estado: str = "", mes: str = "", persona: str = "", buscar: str = "") -> dict:
    """Los reembolsos como ocurren en el banco: una transferencia (pago de egresos) con los gastos que devolvió. Aparte,
    por persona, lo que falta devolver y lo que figura pagado sin N.º de operación. Todo por llave (`reembolsar_a_id`,
    `pago_id`). El mes es el del reembolso; en lo pendiente, el del documento. Al buscar, una transferencia sale entera."""
    import unicodedata
    from webapp import bancos
    plano = lambda t: unicodedata.normalize("NFD", str(t or "")).encode("ascii", "ignore").decode().lower()  # noqa: E731
    mes = mes if re.fullmatch(r"\d{4}-\d{2}", mes or "") else ""
    docs = _ordenados({"estado": {"$ne": "anulado"}, "reembolsar_a_id": {"$nin": ["", None]}})
    provs = {str(p["_id"]): p for p in proveedores_col.find({}, {"nombre": 1, "ruc": 1, "banco": 1, "cuenta": 1, "cci": 1})}
    pagos = resumen_pagos(e.get("pago_id") for e in docs)
    bancos.marcar_en_banco(docs, "egreso")
    grupos: dict = {}
    for e in docs:
        e["_id"], e["a_pagar"] = str(e["_id"]), a_pagar(e)
        e["proveedor"], e["pagable"] = provs.get(e.get("proveedor_id") or "", {}), e.get("estado") in pagables()
        rid, pago = str(e["reembolsar_a_id"]), pagos.get(e.get("pago_id") or "")
        tipo = "pendiente" if e.get("estado") != "pagado" else "hecho" if pago else "sin_operacion"
        fecha = pago["fecha"] if tipo == "hecho" else (e.get("fecha_pago") if tipo == "sin_operacion" else "") or e.get("fecha_documento") or ""
        if mes and not str(fecha or "").startswith(mes):
            continue
        g = grupos.setdefault((tipo, rid, e["pago_id"] if tipo == "hecho" else ""), {
            "tipo": tipo, "persona_id": rid, "persona": provs.get(rid) or {"nombre": "—"}, "pago": pago if tipo == "hecho" else None,
            "fecha": fecha if tipo == "hecho" else "", "en_banco": e.get("en_banco") if tipo == "hecho" else None, "egresos": []})
        g["egresos"].append(e)
    lista_ = list(grupos.values())
    if buscar.strip():
        b = plano(buscar.strip()[:80])
        texto = lambda e: plano(" ".join(str(x or "") for x in (  # noqa: E731
            e.get("numero"), e.get("concepto"), e.get("numero_doc"), e.get("operacion"), e["proveedor"].get("nombre"), e["proveedor"].get("ruc"))))
        quedan = []
        for g in lista_:
            if b in plano(f"{g['persona'].get('nombre')} {g['persona'].get('ruc') or ''}"):
                quedan.append(g)
                continue
            hay = [e for e in g["egresos"] if b in texto(e)]
            if hay:
                quedan.append(g if g["tipo"] == "hecho" else {**g, "egresos": hay})
        lista_ = quedan
    for g in lista_:
        g["total"] = round(sum(e["a_pagar"] for e in g["egresos"]), 2)
    personas: dict = {}
    for g in lista_:   # una línea por persona, sin importar qué situación o persona se esté mirando
        p = personas.setdefault(g["persona_id"], {"id": g["persona_id"], "nombre": g["persona"].get("nombre") or "—", "pendiente": 0.0,
                                                  "hecho": 0.0, "sin_operacion": 0.0, "transferencias": 0, "ultimo": ""})
        p[g["tipo"]] = round(p[g["tipo"]] + g["total"], 2)
        if g["tipo"] == "hecho":
            p["transferencias"] += 1
            p["ultimo"] = max(p["ultimo"], g["fecha"] or "")
    if _oid(persona):
        lista_ = [g for g in lista_ if g["persona_id"] == persona]
    totales = {k: round(sum(g["total"] for g in lista_ if g["tipo"] == k), 2) for k in ESTADOS_REEMBOLSO}
    if estado in ESTADOS_REEMBOLSO:
        lista_ = [g for g in lista_ if g["tipo"] == estado]
    orden = list(ESTADOS_REEMBOLSO)
    lista_.sort(key=lambda g: g["persona"].get("nombre") or "")
    lista_.sort(key=lambda g: g["fecha"] or "", reverse=True)
    lista_.sort(key=lambda g: orden.index(g["tipo"]))
    return {"grupos": lista_, "por_persona": sorted(personas.values(), key=lambda p: (-p["pendiente"], p["nombre"])), "totales": totales}


@router.get("/egresos/reembolsos")
def pagina_reembolsos(request: Request, estado: str = "", mes: str = "", persona: str = "", buscar: str = ""):
    from webapp.app import templates, _ctx
    comun = _ctx_comun()
    con_reembolsos = set(_personas_reembolso())
    return templates.TemplateResponse(request, "egresos_reembolsos.html", _ctx(
        request, **reembolsos(estado, mes, persona, buscar), estado=estado, mes=mes, persona=persona, buscar=buscar,
        estados_reembolso=ESTADOS_REEMBOLSO, elegibles=[p for p in comun["proveedores"] if p["_id"] in con_reembolsos], **comun))


# ── Ficha (nuevo / editar) ────────────────────────────────────────────────────

@router.get("/egresos/nuevo")
def nuevo(request: Request, monto: str = "", fecha: str = "", concepto: str = "", notas: str = ""):
    """Nuevo egreso. Desde Bancos llega con el monto, la fecha y la operación de un cargo que aún no estaba registrado."""
    from webapp.app import templates, _ctx
    e = {"moneda": "PEN", "fecha_documento": date.today().isoformat(), "archivos": []}
    try:
        if monto and float(monto) > 0:
            e["monto"] = round(float(monto), 2)
    except ValueError:
        pass
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha or ""):
        e["fecha_documento"] = fecha
    e["concepto"] = (concepto or "").strip()[:400]
    e["notas"] = (notas or "").strip()[:600]
    return templates.TemplateResponse(request, "egreso_ficha.html", _ctx(
        request, e=e, form_datos=_datos_form(e), nuevo=True, personas_reembolso=_personas_reembolso(),
        eventos=_eventos_recientes(), puede_aprobar=puede_aprobar(request), **_ctx_comun()))


def _eventos_recientes() -> list[dict]:
    return list(db.eventos_ipidet.find({"estado": {"$ne": "cancelado"}}, {"titulo": 1, "fecha": 1}).sort("fecha", -1).limit(80))


@router.get("/egresos/{egreso_id}")
def ficha(request: Request, egreso_id: str):
    from webapp.app import templates, _ctx
    e = egresos_col.find_one({"_id": _oid(egreso_id)}) if _oid(egreso_id) else None
    if not e:
        raise HTTPException(404)
    e["_id"] = str(e["_id"])
    e["a_pagar"] = a_pagar(e)
    pago = pagos_col.find_one({"_id": _oid(e["pago_id"])}) if e.get("pago_id") else None
    if pago:
        pago["_id"] = str(pago["_id"])
        pago["egresos"] = [{"id": str(x["_id"]), "numero": x.get("numero"), "concepto": x.get("concepto") or "", "a_pagar": a_pagar(x)}
                           for x in egresos_col.find({"_id": {"$in": [_oid(i) for i in pago.get("egreso_ids") or []]}}).sort("numero", 1)]
        pago["en_banco"] = bool(db.bancos_movimientos.find_one({"claves": f"pago_egreso:{pago['_id']}"}, {"_id": 1}))
    from webapp import drive
    e["nombre_doc"] = nombre_documento(e)
    return templates.TemplateResponse(request, "egreso_ficha.html", _ctx(
        request, e=e, form_datos=_datos_form(e), nuevo=False, eventos=_eventos_recientes(), puede_aprobar=puede_aprobar(request),
        personas_reembolso=_personas_reembolso(), pago=pago, drive_listo=drive.disponible(),
        **_ctx_comun()))


@router.post("/egresos/guardar")
async def guardar(request: Request):
    form = await request.form()
    egreso_id = str(form.get("id") or "")
    json_ = _quiere_json(request)
    try:
        datos = _limpio(form)
    except ValueError as e:
        if json_:
            return JSONResponse({"ok": False, "errores": getattr(e, "errores", {"_": str(e)})}, status_code=422)
        return _volver(f"/egresos/{egreso_id}" if egreso_id else "/egresos/nuevo", error=str(e))
    usuario = _usuario(request)
    if egreso_id:
        oid = _oid(egreso_id)
        previo = egresos_col.find_one({"_id": oid}) if oid else None
        if not previo:
            raise HTTPException(404)
        if previo["estado"] == "anulado":   # todo lo demás se edita, también lo pagado (pedido del usuario, 2026-12-13)
            msg = "Un egreso anulado no se edita."
            if json_:
                return JSONResponse({"ok": False, "errores": {"_": msg}}, status_code=409)
            return _volver(f"/egresos/{egreso_id}", error=msg)
        datos["observaciones"] = observaciones_de({**previo, **datos}, excluir_id=oid)
        cambios = {**datos, "updated_at": _ahora()}
        # Si cambia el monto de algo ya aprobado, vuelve a aprobación.
        vuelve = con_aprobacion() and previo["estado"] == "aprobado" and (abs(previo.get("monto", 0) - datos["monto"]) > 0.009
                                                     or abs((previo.get("retencion") or 0) - datos["retencion"]) > 0.009)
        if vuelve:
            cambios.update(estado="registrado", aprobado_por="", aprobado_at=None)
        egresos_col.update_one({"_id": oid}, {"$set": cambios, "$push": {"historial": _hist(
            "editado" + (" (vuelve a aprobación por el cambio de monto)" if vuelve else ""), usuario)}})
        msg = "Egreso guardado." + (" Cambió el monto: vuelve a aprobación." if vuelve else "")
        # En un pago de egresos: si cambió lo que se paga, el total del pago se recalcula y, si estaba conciliado con el
        # banco, esa conciliación vuelve a pendiente (ya no cuadraría).
        cambio_monto = round(a_pagar(previo), 2) != round(a_pagar({**previo, **datos}), 2)
        if cambio_monto and previo.get("pago_id"):
            p = pagos_col.find_one({"_id": _oid(previo["pago_id"])})
            if p:
                total = round(sum(a_pagar(x) for x in egresos_col.find({"_id": {"$in": [_oid(i) for i in p.get("egreso_ids") or []]}})), 2)
                pagos_col.update_one({"_id": p["_id"]}, {"$set": {"total": total}})
                msg += f" El pago N.º {p['numero']} ahora suma S/ {total + float(p.get('comision') or 0):,.2f}."
                if _soltar_del_banco(p, f"cambió el monto del egreso N.º {previo.get('numero')}"):
                    msg += " Estaba conciliado con el banco: esa conciliación quedó pendiente para revisarla."
        elif cambio_monto and db.bancos_movimientos.find_one({"claves": f"egreso:{oid}"}, {"_id": 1}):
            msg += " Está conciliado con el banco: en Bancos aparecerá «por revisar» por el cambio de monto."
        if json_:
            return {"ok": True, "id": egreso_id, "numero": previo.get("numero"), "mensaje": msg,
                    "estado": cambios.get("estado", previo["estado"]), "observaciones": datos["observaciones"]}
        return _volver(f"/egresos/{egreso_id}", ok=msg)
    datos.update(numero=siguiente_numero(), estado="registrado", registrado_por=usuario, created_at=_ahora(), updated_at=_ahora(),
                 historial=[_hist("registrado", usuario)])
    datos["observaciones"] = observaciones_de(datos)
    nuevo_id = egresos_col.insert_one(datos).inserted_id
    msg = f"Egreso N.º {datos['numero']} registrado. Queda " + ("por aprobar." if con_aprobacion() else "por pagar.")
    estado, ir_a_ficha = "registrado", False
    # ¿Ya se pagó? Con fecha y N.º de operación se registra el pago en el mismo paso (pedido del usuario, 2026-12-14).
    if str(form.get("operacion") or "").strip() and not con_aprobacion():
        try:
            fecha = _fecha(str(form.get("fecha_pago") or ""), "Fecha de pago", obligatoria=True)
            comision = _num(form.get("comision") or 0, "Comisión") if str(form.get("comision") or "").strip() else 0.0
            e = egresos_col.find_one({"_id": nuevo_id})
            cuenta, medio = str(form.get("cuenta_origen") or "")[:40], str(form.get("medio_pago") or "").strip()[:60]
            pago = crear_pago([e], fecha, str(form.get("operacion") or ""), usuario, cuenta, medio, comision)
            egresos_col.update_one({"_id": nuevo_id}, {"$set": {
                "estado": "pagado", "fecha_pago": pago["fecha"], "operacion": pago["operacion"],
                "cuenta_origen": cuenta or pago.get("cuenta_origen") or "", "medio_pago": medio or pago.get("medio_pago") or "",
                "pagado_por_usuario": usuario, "pagado_at": _ahora()},
                "$push": {"historial": _hist("pagado", usuario, pago["operacion"])}})
            estado = "pagado"
            msg = f"Egreso N.º {datos['numero']} registrado y pagado. " + _mensaje_pago(pago, 1, 0, fecha)
        except ValueError as ex:
            ir_a_ficha = True
            msg = f"Egreso N.º {datos['numero']} registrado, pero el pago no se guardó: {ex} Regístralo desde aquí."
    if json_:
        return {"ok": True, "id": str(nuevo_id), "numero": datos["numero"], "mensaje": msg, "nuevo": True,
                "estado": estado, "ir_a_ficha": ir_a_ficha, "observaciones": datos["observaciones"]}
    return _volver(f"/egresos/{nuevo_id}", ok=msg)


@router.get("/egresos/api/movimientos")
def api_movimientos(fecha: str = "", monto: str = ""):
    """Cargos del banco cerca de la fecha de pago, para elegir el N.º de operación con un clic en vez de copiarlo.
    Solo lista los estados de cuenta cargados; quien registra elige cuál es (nunca se liga solo)."""
    from datetime import date, timedelta
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha or ""):
        return {"ok": True, "cubierto": False, "movimientos": [], "falta_fecha": True}
    d = date.fromisoformat(fecha)
    desde, hasta = (d - timedelta(days=4)).isoformat(), (d + timedelta(days=4)).isoformat()
    cubierto = bool(db.bancos_estados.find_one({"desde": {"$lte": fecha}, "hasta": {"$gte": fecha}}, {"_id": 1}))
    try:
        objetivo = round(abs(float(str(monto or "0").replace(",", ""))), 2)
    except ValueError:
        objetivo = 0.0
    from webapp import bancos_bcp
    movs = list(db.bancos_movimientos.find({"monto": {"$lt": 0}, "fecha": {"$gte": desde, "$lte": hasta}},
                                           {"fecha": 1, "operacion": 1, "descripcion": 1, "monto": 1, "conciliacion": 1}))
    ops = {bancos_bcp.normal_operacion(m.get("operacion")) for m in movs if m.get("operacion")}
    pagos = {p["operacion_n"]: p.get("numero") for p in pagos_col.find({"operacion_n": {"$in": list(ops)}, "estado": "vigente"},
                                                                      {"operacion_n": 1, "numero": 1, "fecha": 1})
             if bancos_bcp.fechas_cercanas(p.get("fecha"), fecha)}
    filas = []
    for m in movs:
        op_n = bancos_bcp.normal_operacion(m.get("operacion"))
        filas.append({"fecha": m["fecha"], "operacion": m.get("operacion") or "", "descripcion": m.get("descripcion") or "",
                      "monto": round(-m["monto"], 2), "exacto": bool(objetivo) and abs(-m["monto"] - objetivo) < 0.005,
                      "conciliado": (m.get("conciliacion") or {}).get("estado") == "conciliado",
                      "pago": pagos.get(op_n)})
    filas.sort(key=lambda x: (not x["exacto"], abs(x["monto"] - objetivo) if objetivo else 0,
                              abs((date.fromisoformat(x["fecha"]) - d).days)))
    return {"ok": True, "cubierto": cubierto, "movimientos": filas[:25]}


@router.get("/egresos/api/operacion")
def api_operacion(op: str = "", fecha: str = ""):
    """Mientras se escribe el N.º de operación: ¿ya es un pago? (a quién, cuántos egresos y por cuánto)."""
    from webapp import bancos_bcp
    op_n = bancos_bcp.normal_operacion(str(op or "")[:40])
    p = pago_de(op_n, fecha)
    if not p:
        otro = pagos_col.find_one({"operacion_n": op_n, "estado": "vigente"}, sort=[("fecha", -1)]) if op_n else None
        return {"existe": False, "otra_fecha": {"numero": otro.get("numero"), "fecha": otro.get("fecha") or ""} if otro else None}
    return {"existe": True, "id": str(p["_id"]), "numero": p.get("numero"), "operacion": p.get("operacion"),
            "beneficiario": p.get("beneficiario") or "", "n": len(p.get("egreso_ids") or []),
            "total": round((p.get("total") or 0) + (p.get("comision") or 0), 2), "fecha": p.get("fecha") or ""}


@router.get("/egresos/api/comprobante-repetido")
def api_comprobante_repetido(proveedor_id: str = "", numero_doc: str = "", id: str = ""):
    """Mientras se escribe: ¿ese comprobante del mismo proveedor ya está en otro egreso?"""
    numero_doc = (numero_doc or "").strip().upper()[:60]
    if not _oid(proveedor_id) or not numero_doc:
        return {"repetido": None}
    q = {"numero_doc": numero_doc, "proveedor_id": proveedor_id, "estado": {"$ne": "anulado"}}
    if _oid(id):
        q["_id"] = {"$ne": _oid(id)}
    otro = egresos_col.find_one(q, {"numero": 1})
    return {"repetido": {"id": str(otro["_id"]), "numero": otro.get("numero")} if otro else None}


# ── Aprobar, observar, pagar, anular ──────────────────────────────────────────

async def _ids(request: Request) -> tuple[list, dict]:
    form = await request.form()
    ids = [_oid(str(x)) for x in form.getlist("id")]
    return [i for i in ids if i][:MAX_FILAS], form


@router.post("/egresos/aprobar")
async def aprobar(request: Request):
    ap = aprobador_de(request)
    if not ap:
        raise HTTPException(403, f"Solo quien ocupa hoy el cargo de {cargo_aprobador().lower()} aprueba egresos.")
    ids, form = await _ids(request)
    usuario = _usuario(request)
    propios = egresos_col.count_documents({"_id": {"$in": ids}, "registrado_por": usuario})
    # Se guarda quién era el tesorero ese día: el cargo cambia de persona con el tiempo.
    r = egresos_col.update_many({"_id": {"$in": ids}, "estado": "registrado", "registrado_por": {"$ne": usuario}},
                                {"$set": {"estado": "aprobado", "aprobado_por": usuario, "aprobado_at": _ahora(), "observacion_tesorero": "",
                                          "aprobado_por_nombre": ap["nombre"], "aprobado_cargo": ap["cargo"],
                                          "aprobado_member_id": ap["member_id"]},
                                 "$push": {"historial": _hist("aprobado", usuario, f"{ap['nombre']} · {ap['cargo']}")}})
    msg = f"{r.modified_count} egreso(s) aprobado(s)."
    if propios:
        msg += f" {propios} no: quien registra no aprueba su propio egreso."
    return _volver_a(_destino(form), ok=msg)


@router.post("/egresos/{egreso_id}/observar")
async def observar(request: Request, egreso_id: str):
    if not puede_aprobar(request):
        raise HTTPException(403, f"Solo quien ocupa hoy el cargo de {cargo_aprobador().lower()} observa egresos.")
    form = await request.form()
    motivo = str(form.get("motivo") or "").strip()[:500]
    if not motivo:
        return _volver(f"/egresos/{egreso_id}", error="Escribe qué hay que corregir.")
    egresos_col.update_one({"_id": _oid(egreso_id), "estado": {"$in": ["registrado", "aprobado"]}},
                           {"$set": {"estado": "registrado", "observacion_tesorero": motivo, "aprobado_por": "", "aprobado_at": None},
                            "$push": {"historial": _hist("observado", _usuario(request), motivo)}})
    return _volver(f"/egresos/{egreso_id}", ok="Observación enviada: el egreso vuelve a «Por aprobar».")


@router.post("/egresos/pagar")
async def pagar(request: Request):
    ids, form = await _ids(request)
    try:
        fecha = _fecha(str(form.get("fecha_pago") or ""), "Fecha de pago", obligatoria=True)
    except ValueError as e:
        return _volver_a(_destino(form), error=str(e))
    cuenta = str(form.get("cuenta_origen") or "")[:40]
    medio = str(form.get("medio_pago") or "").strip()[:60]
    operacion = str(form.get("operacion") or "").strip()[:40]
    try:
        comision = _num(form.get("comision") or 0, "Comisión") if str(form.get("comision") or "").strip() else 0.0
    except ValueError as e:
        return _volver_a(_destino(form), error=str(e))
    egresos = list(egresos_col.find({"_id": {"$in": ids}}))
    # Varios elegidos, un mismo N.º de operación: los por pagar quedan pagados y los que ya figuraban pagados sin
    # operación (p. ej. importados de la hoja) la reciben sin cambiar su estado (pedido del usuario, 2026-12-13).
    ya_pagados = [e for e in egresos if e.get("estado") == "pagado" and not e.get("pago_id")]
    no_validos = [e["numero"] for e in egresos if e.get("estado") not in pagables() and e not in ya_pagados]
    if no_validos:
        motivo = "lo aprobado por el tesorero" if con_aprobacion() else "lo que está por pagar"
        return _volver_a(_destino(form), error=f"Solo se registra el pago de {motivo} o de lo pagado que aún no tiene "
                                               f"operación (no: N.º {', '.join(map(str, no_validos[:5]))}; anulados o ya en otro pago).")
    try:
        pago = crear_pago(egresos, fecha, operacion, _usuario(request), cuenta, medio, comision,
                          reembolsar_a_id=str(form.get("reembolsar_a_id") or "")[:24])
    except ValueError as e:
        return _volver_a(_destino(form), error=str(e))
    datos = {"estado": "pagado", "fecha_pago": pago["fecha"], "operacion": pago["operacion"], "cuenta_origen": cuenta or pago.get("cuenta_origen") or "",
             "medio_pago": medio or pago.get("medio_pago") or "", "pagado_por_usuario": _usuario(request), "pagado_at": _ahora()}
    egresos_col.update_many({"_id": {"$in": [e["_id"] for e in egresos]}, "estado": {"$in": pagables()}},
                            {"$set": datos, "$push": {"historial": _hist("pagado", _usuario(request), pago["operacion"])}})
    return _volver_a(_destino(form), ok=_mensaje_pago(pago, len(egresos) - len(ya_pagados), len(ya_pagados), fecha))


def _mensaje_pago(pago: dict, nuevos: int, ya_pagados: int, fecha_pedida: str = "") -> str:
    detalle = (f"{nuevos} marcado(s) como pagado(s)" if nuevos else "") + (" y " if nuevos and ya_pagados else "") + \
              (f"{ya_pagados} que ya figuraba(n) pagado(s) recibieron la operación" if ya_pagados else "")
    total = f"S/ {pago['total'] + (pago.get('comision') or 0):,.2f}"
    if pago.get("sumado"):
        msg = (f"La operación {pago['operacion']} ya era el pago N.º {pago['numero']}: se sumó a ese pago ({detalle}). "
               f"Ahora tiene {len(pago['egreso_ids'])} egresos por {total}.")
        if fecha_pedida and fecha_pedida != pago["fecha"]:
            msg += f" Quedó con la fecha de ese pago ({pago['fecha'][8:10]}/{pago['fecha'][5:7]}/{pago['fecha'][:4]})."
        if pago.get("soltado"):
            msg += " Estaba conciliado con el banco: como cambió el monto, vuelve a ligarlo en Bancos."
        return msg
    return f"Pago N.º {pago['numero']} con la operación {pago['operacion']} ({total}): {detalle}."


@router.post("/egresos/{egreso_id}/operacion")
async def registrar_operacion(request: Request, egreso_id: str):
    """Para un egreso ya pagado sin N.º de operación: crea su pago de egresos con la operación del banco (la llave con
    el estado de cuenta y los cierres). No cambia su estado."""
    form = await request.form()
    e = egresos_col.find_one({"_id": _oid(egreso_id)}) if _oid(egreso_id) else None
    if not e:
        raise HTTPException(404)
    volver = f"/egresos/{egreso_id}"
    if e.get("estado") != "pagado":
        return _volver(volver, error="Este egreso no está pagado: regístralo al pagarlo.")
    try:
        fecha = _fecha(str(form.get("fecha_pago") or e.get("fecha_pago") or ""), "Fecha de pago", obligatoria=True)
        comision = _num(form.get("comision") or 0, "Comisión") if str(form.get("comision") or "").strip() else 0.0
        pago = crear_pago([e], fecha, str(form.get("operacion") or ""), _usuario(request),
                          str(form.get("cuenta_origen") or e.get("cuenta_origen") or "")[:40], e.get("medio_pago") or "", comision,
                          reembolsar_a_id=str(form.get("reembolsar_a_id") or "")[:24])
    except ValueError as ex:
        return _volver(volver, error=str(ex))
    return _volver(volver, ok=_mensaje_pago(pago, 0, 1, fecha) if pago.get("sumado")
                   else f"Operación {pago['operacion']} registrada (pago de egresos N.º {pago['numero']}).")


@router.post("/egresos/pagos/{pago_id}/editar")
async def editar_pago_ruta(request: Request, pago_id: str):
    form = await request.form()
    volver = _destino(form)
    try:
        p, soltado = editar_pago(pago_id, form, _usuario(request))
    except ValueError as ex:
        return _volver_a(volver, error=str(ex))
    return _volver_a(volver, ok=f"Pago N.º {p['numero']} corregido (operación {p['operacion']})."
                                + (" Estaba conciliado con el banco: esa conciliación quedó pendiente para volver a ligarla." if soltado else ""))


@router.post("/egresos/{egreso_id}/quitar-del-pago")
async def quitar_del_pago_ruta(request: Request, egreso_id: str):
    e = egresos_col.find_one({"_id": _oid(egreso_id)}) if _oid(egreso_id) else None
    if not e or not e.get("pago_id"):
        return _volver(f"/egresos/{egreso_id}", error="Este egreso no está en un pago.")
    quitar_de_pago(e, _usuario(request))
    return _volver(f"/egresos/{egreso_id}", ok="El egreso salió del pago: sigue pagado y sin N.º de operación (regístralo de nuevo si corresponde).")


@router.post("/egresos/eliminar")
async def eliminar_varios(request: Request):
    """Desde la lista: elimina los elegidos que se registraron por error (no los pagados ni los conciliados)."""
    ids, form = await _ids(request)
    hechos, no = eliminar(ids, _usuario(request))
    msg = f"{hechos} egreso(s) eliminado(s)." if hechos else "No se eliminó nada."
    if no:
        return _volver_a(_destino(form), error=msg + " " + " ".join(no[:3]))
    return _volver_a(_destino(form), ok=msg)


@router.post("/egresos/{egreso_id}/eliminar")
def eliminar_uno(request: Request, egreso_id: str):
    e = egresos_col.find_one({"_id": _oid(egreso_id)}) if _oid(egreso_id) else None
    if not e:
        return JSONResponse({"ok": False, "error": "Ese egreso ya no existe."}, status_code=404)
    hechos, no = eliminar([e["_id"]], _usuario(request))
    if not hechos:
        return JSONResponse({"ok": False, "error": no[0] if no else "No se pudo eliminar."}, status_code=409)
    return {"ok": True, "mensaje": f"Egreso N.º {e.get('numero')} eliminado."}


@router.post("/egresos/{egreso_id}/documento")
async def subir_documento(request: Request, egreso_id: str):
    """Sube el documento al Drive de IPIDET con el nombre propuesto y guarda solo el enlace en el egreso.
    El archivo no se guarda en la plataforma (webapp/drive.py)."""
    from webapp import drive
    e = egresos_col.find_one({"_id": _oid(egreso_id)}) if _oid(egreso_id) else None
    if not e:
        return JSONResponse({"ok": False, "error": "Ese egreso ya no existe."}, status_code=404)
    form = await request.form()
    archivo = form.get("archivo")
    if not archivo or not hasattr(archivo, "read"):
        return JSONResponse({"ok": False, "error": "Elige el archivo."}, status_code=400)
    raw = await archivo.read(drive.MAX_BYTES + 1)
    try:
        f = await run_in_threadpool(drive.subir, raw, nombre_documento(e), e.get("fecha_documento") or "", getattr(archivo, "filename", "") or "")
    except ValueError as ex:
        return JSONResponse({"ok": False, "error": str(ex)}, status_code=400)
    except Exception as ex:  # noqa: BLE001 — el Drive no respondió: no se pierde nada, se reintenta
        return JSONResponse({"ok": False, "error": f"El Drive no respondió ({type(ex).__name__}). Vuelve a intentarlo."}, status_code=502)
    finally:
        del raw
    egresos_col.update_one({"_id": e["_id"]}, {"$push": {"archivos": f["url"], "historial": _hist("documento al Drive", _usuario(request), f["nombre"])}})
    return {"ok": True, "url": f["url"], "nombre": f["nombre"], "mensaje": f"Subido al Drive como «{f['nombre']}»."}


@router.post("/egresos/{egreso_id}/anular")
async def anular(request: Request, egreso_id: str):
    form = await request.form()
    motivo = str(form.get("motivo") or "").strip()[:300]
    e = egresos_col.find_one({"_id": _oid(egreso_id)}) if _oid(egreso_id) else None
    if not e:
        raise HTTPException(404)
    if e["estado"] == "pagado" and not auth.puede_req(request, "egresos.anular_pagado"):
        return _volver(f"/egresos/{egreso_id}", error="No tienes permiso para anular egresos pagados. "
                                                     "Pídeselo a un administrador.")
    egresos_col.update_one({"_id": e["_id"]}, {"$set": {"estado": "anulado", "motivo_anulacion": motivo},
                                               "$push": {"historial": _hist("anulado", _usuario(request), motivo)}})
    quitar_de_pago(e, _usuario(request))
    return _volver(f"/egresos/{egreso_id}", ok="Egreso anulado.")


def _destino(form) -> str:
    """Vuelve a la lista con sus filtros (campo «volver»), siempre dentro de /egresos."""
    from webapp import seguridad
    ruta = seguridad.ruta_interna(str(form.get("volver") or ""))
    return ruta if re.fullmatch(r"/egresos(/reembolsos|/[0-9a-f]{24})?(\?[\w=&%.\-+]*)?", ruta) else "/egresos"


def _volver_a(ruta: str, **q) -> RedirectResponse:
    sep = "&" if "?" in ruta else "?"
    return RedirectResponse(ruta + (sep + urlencode(q) if q else ""), status_code=303)


# ── Proveedores ───────────────────────────────────────────────────────────────

@router.get("/egresos/proveedores/lista")
def proveedores(request: Request, buscar: str = ""):
    from webapp.app import templates, _ctx
    q = {}
    if buscar.strip():
        rx = {"$regex": re.escape(buscar.strip()[:80]), "$options": "i"}
        q = {"$or": [{"nombre": rx}, {"ruc": rx}]}
    filas = list(proveedores_col.find(q).sort("nombre", 1).limit(500))
    usos = {x["_id"]: x for x in egresos_col.aggregate([{"$match": {"estado": {"$ne": "anulado"}}},
                                                         {"$group": {"_id": "$proveedor_id", "n": {"$sum": 1}, "total": {"$sum": "$monto"}}}])}
    campos = ("nombre", "ruc", "banco", "cuenta", "cci", "email", "notas")
    filas = [{"_id": str(p["_id"]), **{k: p.get(k) or "" for k in campos},
              "uso": {k: usos.get(str(p["_id"]), {}).get(k, 0) for k in ("n", "total")}} for p in filas]
    return templates.TemplateResponse(request, "egresos_proveedores.html", _ctx(
        request, filas=filas, buscar=buscar, bancos=catalogos.get_catalogo("bancos"),
        bancos_catalogo=catalogos.get_catalogo("bancos")))


def _error_ruc(ruc: str, pid=None) -> str:
    """'' si el RUC (o DNI) sirve; si no, qué tiene. También avisa si ya es de otro proveedor."""
    if not ruc:
        return ""
    if len(ruc) not in (8, 11):
        return f"El RUC tiene 11 dígitos (o 8 si es un DNI); escribiste {len(ruc)}."
    if len(ruc) == 11:
        from webapp.sitio.ordenes import ruc_valido
        if not ruc_valido(ruc):
            return "Ese RUC no es válido: revisa los dígitos (el último no cuadra)."
    q = {"ruc": ruc}
    if pid:
        q["_id"] = {"$ne": pid}
    otro = proveedores_col.find_one(q, {"nombre": 1})
    return f"Ya está registrado como «{otro['nombre']}»." if otro else ""


def _proveedor_limpio(form, pid=None) -> dict:
    t = lambda k, n=200: re.sub(r"\s+", " ", str(form.get(k) or "")).strip()[:n]  # noqa: E731
    errores = {}
    nombre, ruc = t("nombre", 200), re.sub(r"\D", "", t("ruc", 20))
    if not nombre:
        errores["nombre"] = "Escribe el nombre o la razón social."
    error_ruc = _error_ruc(ruc, pid)
    if error_ruc:
        errores["ruc"] = error_ruc
    cuenta, cci = re.sub(r"[^\d-]", "", t("cuenta", 40)), re.sub(r"\D", "", t("cci", 40))
    if cuenta and not 6 <= len(re.sub(r"\D", "", cuenta)) <= 20:
        errores["cuenta"] = "El número de cuenta tiene entre 6 y 20 dígitos."
    if cci and len(cci) != 20:
        errores["cci"] = f"El CCI tiene 20 dígitos (hay {len(cci)})."
    email = t("email", 120)
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        errores["email"] = "Ese correo no parece válido."
    if errores:
        raise ErroresFormulario(errores)
    tipo = "persona" if t("tipo", 10) == "persona" else "empresa"
    return {"nombre": nombre, "ruc": ruc, "tipo": tipo, "banco": t("banco", 60), "cuenta": cuenta, "cci": cci, "email": email,
            "notas": t("notas", 500), "updated_at": _ahora()}


@router.get("/egresos/api/ruc")
def api_ruc(ruc: str = "", id: str = ""):
    """Mientras se escribe el RUC: si es válido y si ya es de otro proveedor."""
    return {"error": _error_ruc(re.sub(r"\D", "", ruc or "")[:11], _oid(id))}


@router.post("/egresos/api/consulta")
def api_consulta_documento(request: Request, datos: dict = Body(...)):
    """RUC o DNI → nombre del proveedor (webapp/consulta_documento.py). Solo propone, no guarda."""
    from webapp import consulta_documento
    d = consulta_documento.desde_el_panel(datos.get("numero"), request.session.get("user_email"))
    return {"ok": d["ok"], "nombre": d.get("razon_social") or d.get("nombre") or "", "alerta": d.get("alerta") or "",
            "error": "" if d.get("sin_token") else d.get("error") or ""}


@router.post("/egresos/proveedores/guardar")
async def guardar_proveedor(request: Request):
    """Crea o actualiza. Los egresos guardan solo `proveedor_id`: al editar aquí, todos muestran los datos nuevos."""
    form = await request.form()
    json_ = _quiere_json(request)
    pid = _oid(str(form.get("id") or ""))
    try:
        datos = _proveedor_limpio(form, pid)
    except ErroresFormulario as e:
        if json_:
            return JSONResponse({"ok": False, "errores": e.errores}, status_code=422)
        return _volver("/egresos/proveedores/lista", error=str(e))
    if pid:
        proveedores_col.update_one({"_id": pid}, {"$set": datos})
    else:
        pid = proveedores_col.insert_one({**datos, "created_at": _ahora()}).inserted_id
    if json_:
        n = egresos_col.count_documents({"proveedor_id": str(pid), "estado": {"$ne": "anulado"}})
        return {"ok": True, "proveedor": {"_id": str(pid), **{k: datos[k] for k in ("nombre", "ruc", "tipo", "banco", "cuenta", "cci", "email", "notas")}},
                "mensaje": "Proveedor guardado." + (f" Sus {n} egreso(s) ya muestran estos datos." if n else "")}
    return _volver("/egresos/proveedores/lista", ok="Proveedor guardado.")


@router.post("/egresos/configuracion")
async def configuracion(request: Request):
    """Qué cargo del consejo aprueba (por defecto «Tesorero»). La persona sale siempre del consejo vigente."""
    if not auth.puede_req(request, "egresos.configuracion"):
        return _volver("/egresos", error="No tienes permiso para cambiar la aprobación de los egresos.")
    form = await request.form()
    cargo = str(form.get("cargo_aprobador") or "").strip()
    if cargo not in catalogos.get_catalogo("cargos_consejo"):
        return _volver(error="Elige un cargo del consejo directivo.")
    activa = form.get("aprobacion_tesorero") == "1"
    db.config.update_one({"_id": _CONFIG}, {"$set": {"cargo_aprobador": cargo, "aprobacion_tesorero": activa},
                                            "$unset": {"aprobadores": ""}}, upsert=True)
    catalogos.invalidar()
    return _volver(ok=(f"Aprueba quien ocupe el cargo de {cargo}." if activa
                       else "Sin aprobación: lo registrado queda por pagar."))


# ── Excel (webapp/egresos_excel.py) ───────────────────────────────────────────

def _excel(wb, nombre: str) -> StreamingResponse:
    import io
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{nombre}.xlsx"'})


@router.get("/egresos/exportar/excel")
def exportar(f: dict = Depends(filtros_lista)):
    """Los mismos egresos que muestra la lista: usa los mismos filtros (`filtros_lista`)."""
    from webapp import egresos_excel
    mes = f["mes"] if re.fullmatch(r"\d{4}-\d{2}", f["mes"]) else ""
    return _excel(egresos_excel.egresos(_ordenados(_filtro(**f), desc=False), _filtros_en_palabras(f)),
                  "egresos" + (f"-{mes}" if mes else ""))


@router.get("/egresos/reembolsos/excel")
def exportar_reembolsos(estado: str = "", mes: str = "", persona: str = "", buscar: str = ""):
    from webapp import egresos_excel
    return _excel(egresos_excel.reembolsos(reembolsos(estado, mes, persona, buscar)), "reembolsos")
