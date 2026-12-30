"""Inscripciones y pagos de la web: colección `web_ordenes`.

Una orden es una inscripción a un evento (gratuita o de pago) o un pago de cuota que informa un socio.
  por_pagar → en_revision → confirmada            (observada vuelve a en_revision al corregir)
  anulada en cualquier momento antes de cobrar; una inscripción confirmada la puede anular el equipo.

`confirmar()` es el único camino que da un cobro por recibido (hoy el equipo; mañana también una pasarela).
Cobranzas se toca solo con las funciones de webapp.db (R3), por FK directa (R8). Aquí NUNCA se emite a SUNAT:
solo se prepara un borrador (pre_registrado).
"""
import logging
import re
import threading
from datetime import date, timedelta

from bson import Binary, ObjectId
from pymongo.errors import DuplicateKeyError

from config import catalogos
from config.mongo_client import db
from webapp import db as pdb
from webapp import tributos
from webapp import variables_correo
from webapp.sitio import config, eventos, pagos

logger = logging.getLogger(__name__)

ordenes_col = db.web_ordenes
archivos_col = db.web_archivos

ESTADOS: dict[str, tuple[str, str]] = {
    "por_pagar":   ("Por pagar", "amber"),
    "en_revision": ("Pago por verificar", "blue"),
    "observada":   ("Pago observado", "orange"),
    "confirmando": ("Confirmando", "purple"),
    "confirmada":  ("Confirmada", "green"),
    "anulada":     ("Anulada", "gray"),
}
SIN_COBRAR = ("por_pagar", "en_revision", "observada")
MAX_ARCHIVO = 4_000_000
# Desde este monto la boleta exige identificar al comprador (norma de SUNAT, no dato del negocio).
_FIRMAS = ((b"%PDF-", "application/pdf", "pdf"), (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
           (b"\xff\xd8\xff", "image/jpeg", "jpg"))
_candado = threading.Lock()   # cupos: una sola instancia en Render


class Invalido(ValueError):
    """Error que se le puede mostrar a quien hizo la acción."""


def asegurar_indices() -> None:
    for claves, opciones in (
        ([("clave", 1)], {"unique": True, "partialFilterExpression": {"activa": True}}),
        ([("cuenta_id", 1)], {}), ([("member_id", 1)], {}), ([("email", 1)], {}),
        ([("evento_id", 1), ("activa", 1)], {}), ([("estado", 1), ("created_at", -1)], {}),
        ([("comprobante_id", 1)], {}), ([("items.clave", 1)], {}),
    ):
        try:
            ordenes_col.create_index(claves, **opciones)
        except Exception as e:  # noqa: BLE001
            print(f"[sitio] Aviso: no se pudo crear el índice web_ordenes.{claves}: {e}")


def _hist(accion: str, usuario: str = "", detalle: str = "") -> dict:
    return {"fecha": config.ahora(), "accion": accion, "usuario": usuario or "web", "detalle": detalle}


def por_id(orden_id: str) -> dict | None:
    if not config.id_valido(orden_id):
        return None
    o = ordenes_col.find_one({"_id": ObjectId(orden_id)})
    if o:
        o["_id"] = str(o["_id"])
    return o


def _postulaciones_de(persona: dict) -> list[str]:
    """Sus postulaciones, entre con el correo que entre (por su ficha de Público, FK)."""
    ficha = pdb.ficha_publico_de(persona["email"], {"_id": 1})
    return [str(x["_id"]) for x in pdb.postulantes_col.find({"prospecto_id": str(ficha["_id"])}, {"_id": 1})] if ficha else []


def _filtro_de(persona: dict) -> list[dict]:
    cond: list[dict] = [{"cuenta_id": persona["id"]}, {"email": persona["email"]}]
    if persona.get("member_id"):
        cond.append({"member_id": persona["member_id"]})
    else:
        suyas = _postulaciones_de(persona)
        if suyas:
            cond.append({"postulante_id": {"$in": suyas}})
    return cond


def de_persona(persona: dict) -> list[dict]:
    filas = list(ordenes_col.find({"$or": _filtro_de(persona)}).sort("created_at", -1).limit(200))
    for o in filas:
        o["_id"] = str(o["_id"])
    return filas


def es_de(orden: dict | None, persona: dict | None) -> bool:
    if not orden or not persona or not persona.get("registrada"):
        return False
    if orden.get("cuenta_id") == persona["id"] or orden.get("email") == persona["email"]             or (persona.get("member_id") and orden.get("member_id") == persona["member_id"]):
        return True
    if orden.get("tipo") == "ingreso" and orden.get("postulante_id"):   # la empezó con otro de sus correos
        return orden["postulante_id"] in _postulaciones_de(persona)
    if orden.get("tipo") == "empresa":   # cualquier usuario de la misma empresa
        from webapp.sitio import empresas
        acc = empresas.acceso(persona["email"])
        return bool(acc and (orden.get("empresa") or {}).get("id") in {s["id"] for s in acc["sociedades"]})
    return False


# ── Crear ─────────────────────────────────────────────────────────────────────

def _insertar(doc: dict, usuario: str) -> tuple[dict, bool]:
    ahora = config.ahora()
    doc = {"activa": True, "moneda": "PEN", "metodo": None, "operacion": "", "fecha_pago": "",
           "voucher_id": None, "facturacion": {}, "observacion": "", "comprobante_id": None,
           "pasarela": None, **doc, "historial": [_hist("creada", usuario)],
           "created_at": ahora, "updated_at": ahora}
    try:
        _id = ordenes_col.insert_one(doc).inserted_id
    except DuplicateKeyError:
        existe = ordenes_col.find_one({"clave": doc["clave"], "activa": True})
        if not existe:
            raise Invalido("No se pudo registrar. Inténtalo de nuevo.")
        existe["_id"] = str(existe["_id"])
        return existe, False
    doc["_id"] = str(_id)
    return doc, True


def inscribir(evento_id: str, persona: dict, usuario: str = "", del_equipo: bool = False) -> tuple[dict, bool]:
    """(orden, si se creó). El precio sale del evento, nunca del navegador."""
    with _candado:
        ev = eventos.por_id(evento_id)
        if not ev:
            raise Invalido("No encontramos ese evento.")
        mid = persona.get("member_id")
        clave = f"evento:{evento_id}:{mid or persona['email']}"
        existe = ordenes_col.find_one({"activa": True, "$or": [
            {"clave": clave}, {"tipo": "evento", "evento_id": evento_id, "email": persona["email"]}]})
        if existe:
            existe["_id"] = str(existe["_id"])
            return existe, False
        ya_inscrito = bool(mid) and any(i.get("member_id") == mid for i in ev.get("inscritos") or [])
        if ya_inscrito and not del_equipo:
            raise Invalido("Ya estás inscrito en este evento.")
        if del_equipo:
            if ev.get("estado") == "cancelado":
                raise Invalido("El evento está cancelado.")
            cupo = ev.get("cupo_max")
            if cupo and not ya_inscrito and eventos.ocupados(ev) >= int(cupo):
                raise Invalido("El evento está lleno.")
        else:
            if not eventos.publicable(ev):
                raise Invalido("Este evento no está abierto en la web.")
            if eventos.estado_inscripcion(ev) != "abierta":
                raise Invalido("Las inscripciones a este evento no están abiertas.")
        if ev.get("cobro") not in eventos.COBROS:
            raise Invalido("Falta definir si el evento es gratuito o de pago.")
        monto = eventos.precio(ev, bool(mid))
        # Foto del IGV al inscribirse: si el evento cambia después, esta venta no.
        afect = eventos.afectacion(ev) if monto else ""
        tasa = catalogos.get_facturacion()["tasa_igv"] if afect == tributos.GRAVADO else None
        orden, creada = _insertar({
            "tipo_afectacion": afect, "tasa_igv": tasa,
            "tipo": "evento", "clave": clave, "evento_id": evento_id,
            "evento_fecha": ev.get("fecha", ""), "descripcion": ev.get("titulo", "Evento"),
            "cuenta_id": persona.get("id") or "", "email": persona["email"],
            "nombre": persona.get("nombre_completo") or persona["email"], "member_id": mid,
            "monto": monto, "estado": "por_pagar" if monto else "confirmando",
            **({"gestor": persona["gestor"]} if persona.get("gestor") else {}),    # lo hizo su asistente
        }, usuario)
    if creada and not monto:
        _inscripcion_confirmada(orden)
        ordenes_col.update_one({"_id": ObjectId(orden["_id"])},
                               {"$set": {"estado": "confirmada", "confirmada_at": config.ahora()}})
        orden["estado"] = "confirmada"
    return orden, creada


def cuotas_por_pagar(member_id: str) -> list[dict]:
    """Lo que el socio debe, por período y, si fracciona, por cuota."""
    return cuotas_pendientes([member_id]).get(member_id, [])


def cuotas_pendientes(member_ids: list[str]) -> dict[str, list[dict]]:
    """{member_id: [lo que debe]} de varios socios con una sola consulta (la usan el socio y su empresa)."""
    cache: dict = {}
    res: dict[str, list[dict]] = {}
    a_cargo = pdb.pagos_a_cargo_de_empresa()
    for p in pdb.payments_col.find({"member_id": {"$in": list(member_ids)},
                                    "estado": {"$in": list(catalogos.ESTADOS_CON_DEUDA)}}).sort("periodo", -1):
        if pdb.a_cargo_de_empresa(p, a_cargo):
            continue   # su empresa tiene la factura al crédito: se le cobra a ella, no al socio
        filas = res.setdefault(p["member_id"], [])
        base = {"payment_id": str(p["_id"]), "periodo": p.get("periodo", ""), "estado": p.get("estado")}
        if p.get("estado") == "fraccionamiento":
            from webapp import fraccionamiento
            n_total = len(p.get("cuotas") or [])
            plan = fraccionamiento.descripcion_plan(p)
            for c in sorted(p.get("cuotas") or [], key=lambda c: c.get("numero", 0)):
                if c.get("estado") != "pagado" and c.get("monto"):
                    filas.append({**base, "cuota_numero": c.get("numero"), "monto": round(float(c["monto"]), 2),
                                  "vence": c.get("fecha_venc") or "",
                                  "descripcion": f"Cuota {c.get('numero')} de {n_total} del fraccionamiento ({plan})"})
            # Un año que se paga dentro de un acuerdo de varios años no tiene cuotas propias: se cobra en el acuerdo
        else:
            saldo = variables_correo.saldo_de_pago(p, cache)
            filas.append({**base, "cuota_numero": None, "monto": saldo, "vence": "",
                          "descripcion": f"Cuota anual {base['periodo']}"
                                         + (" (saldo)" if p.get("estado") == "parcial" else "")})
    return res


def claves_en_curso() -> set[str]:
    """Cuotas que ya están en una orden activa (del socio o de su empresa): no se pagan dos veces."""
    claves = set()
    for o in ordenes_col.find({"activa": True, "estado": {"$in": list(SIN_COBRAR) + ["confirmando"]},
                               "tipo": {"$in": ["cuota", "empresa"]}}, {"clave": 1, "items.clave": 1}):
        if (o.get("clave") or "").startswith("cuota:"):
            claves.add(o["clave"])
        claves.update(i.get("clave") for i in o.get("items") or [])
    return claves


def pagos_por_verificar() -> dict[str, dict]:
    """{payment_id: {orden_id, fecha_pago, operacion, empresa}} de las cuotas con un pago informado en la página web
    que el equipo todavía no verifica (orden «en_revision»). Cobranzas lo muestra en el pago: reemplaza al antiguo
    estado manual «En revisión». No cambia el pago: eso lo hace solo `confirmar` (R3)."""
    out: dict[str, dict] = {}
    for o in ordenes_col.find({"activa": True, "estado": "en_revision", "tipo": {"$in": ["cuota", "empresa"]}},
                              {"payment_id": 1, "items.payment_id": 1, "fecha_pago": 1, "operacion": 1,
                               "empresa": 1, "facturacion": 1}):
        info = {"orden_id": str(o["_id"]), "fecha_pago": o.get("fecha_pago") or "", "operacion": o.get("operacion") or "",
                "empresa": ((o.get("facturacion") or {}).get("razon_social") or "") if o.get("items") else ""}
        for pid in [o.get("payment_id")] + [i.get("payment_id") for i in o.get("items") or []]:
            if pid:
                out[str(pid)] = info
    return out


def cerrar_cuotas_ya_pagadas(member_id: str, por_pagar: list[dict] | None = None) -> int:
    """Cierra las solicitudes de cuota abiertas en la web cuya cuota ya figura pagada en Cobranzas (la registró el
    equipo por otro lado). Sin esto, Mi cuenta seguiría mostrándola «Por pagar». También cierra las que aún no se
    pagan si el monto de la cuota cambió (por ejemplo, se corrigió su ubicación y pasó de la cuota de provincia a la
    de Lima): se vuelve a generar con el monto de hoy. Las que tienen un pago informado (en revisión u observada con
    pago) no se tocan: esas las revisa el equipo. `por_pagar`: lo que debe, si ya se leyó."""
    por_pagar = cuotas_por_pagar(member_id) if por_pagar is None else por_pagar
    pendientes = {(f["payment_id"], int(f["cuota_numero"] or 0)): f["monto"] for f in por_pagar}
    n = 0
    for o in ordenes_col.find({"tipo": "cuota", "member_id": member_id, "activa": True, "estado": {"$in": ["por_pagar", "observada"]}},
                              {"payment_id": 1, "cuota_numero": 1, "estado": 1, "monto": 1}):
        clave = (o.get("payment_id"), int(o.get("cuota_numero") or 0))
        if clave in pendientes:
            if o["estado"] != "por_pagar" or abs(float(o.get("monto") or 0) - float(pendientes[clave] or 0)) < 0.01:
                continue
            motivo, nota = "El monto de la cuota cambió: vuelve a elegirla para pagar el monto actual.", "cerrada: cambió el monto"
        else:
            motivo, nota = "Esta cuota ya figura pagada en IPIDET.", "cerrada: la cuota ya figuraba pagada"
        r = ordenes_col.update_one({"_id": o["_id"], "estado": o["estado"]}, {
            "$set": {"estado": "anulada", "activa": False, "observacion": motivo, "updated_at": config.ahora()},
            "$push": {"historial": _hist(nota, "sistema")}})
        n += r.modified_count
    return n


def pagar_cuota(payment_id: str, cuota_numero, persona: dict) -> tuple[dict, bool]:
    if not persona.get("member_id"):
        raise Invalido("Las cuotas solo las pagan desde aquí los socios activos.")
    por_pagar = cuotas_por_pagar(persona["member_id"])
    cerrar_cuotas_ya_pagadas(persona["member_id"], por_pagar)   # una solicitud abierta con otro monto no se reutiliza
    fila = next((f for f in por_pagar
                 if f["payment_id"] == payment_id and str(f["cuota_numero"] or "") == str(cuota_numero or "")), None)
    if not fila:
        raise Invalido("Esa cuota ya no figura como pendiente.")
    if fila["monto"] <= 0:
        raise Invalido("El monto de esa cuota todavía no está cargado. Escríbenos y te lo confirmamos.")
    clave = f"cuota:{payment_id}:{fila['cuota_numero'] or 0}"
    if ordenes_col.find_one({"activa": True, "items.clave": clave}, {"_id": 1}):
        raise Invalido("Tu empresa ya está pagando esta cuota. Si no es así, escríbenos.")
    return _insertar({
        "tipo": "cuota", "clave": f"cuota:{payment_id}:{fila['cuota_numero'] or 0}",
        "payment_id": payment_id, "cuota_numero": fila["cuota_numero"], "periodo": fila["periodo"],
        "descripcion": fila["descripcion"], "cuenta_id": persona["id"], "email": persona["email"],
        "nombre": persona["nombre_completo"], "member_id": persona["member_id"],
        "monto": fila["monto"], "estado": "por_pagar",
        **({"gestor": persona["gestor"]} if persona.get("gestor") else {}),        # lo hizo su asistente
    }, (persona.get("gestor") or {}).get("email") or persona["email"])


def postulacion_aprobada(persona: dict) -> dict | None:
    """La postulación «Aprobado» de quien tiene esta cuenta (por su ficha de Público), o None."""
    if not persona or persona.get("socio"):
        return None
    ficha = pdb.ficha_publico_de(persona["email"], {"_id": 1})
    if not ficha:
        return None
    return pdb.postulantes_col.find_one({"prospecto_id": str(ficha["_id"]), "etapa": "aprobado"})


def detalle_ingreso(postulacion: dict) -> dict:
    """Lo que paga un admitido: la cuota de ingreso de su categoría (ordinario S/ 780, filial S/ 50) y la cuota anual
    de su categoría en el período de su convocatoria. La categoría sale de la sede de la postulación (lima → ordinario,
    provincia → filial). Todo sale de Productos (R10). {items, total, faltan: [qué falta cargar], categoria}"""
    from webapp import convocatorias
    faltan, items = [], []
    categoria = "filial" if postulacion.get("sede") == "provincia" else "ordinario"
    tipo_ing = pdb.INGRESO_POR_CATEGORIA[categoria]
    ing = pdb.productos_col.find_one({"tipo": tipo_ing, "activo": True}, sort=[("created_at", -1)])
    if ing and ing.get("precio"):
        items.append({"concepto": "ingreso", "producto_id": str(ing["_id"]), "descripcion": ing["nombre"],
                      "monto": float(ing["precio"]), "tipo_producto": tipo_ing})
    else:
        faltan.append(f"el producto «Cuota de ingreso{' filial' if categoria == 'filial' else ''}» con su precio")
    conv = convocatorias.por_id(postulacion.get("convocatoria_id") or "")
    periodo = (conv or {}).get("periodo_cuota") or catalogos.get_periodo_actual()
    tipo = "cuota_provincia" if postulacion.get("sede") == "provincia" else "cuota_anual"
    anual = pdb.productos_col.find_one({"tipo": tipo, "periodo": periodo, "activo": True})
    if anual and anual.get("precio"):
        items.append({"concepto": "anual", "producto_id": str(anual["_id"]), "descripcion": anual["nombre"],
                      "monto": float(anual["precio"]), "periodo": periodo, "tipo_producto": tipo})
    else:
        faltan.append(f"la cuota anual {'de provincias' if tipo == 'cuota_provincia' else 'de Lima'} {periodo}")
    # Lo que ya pagó (en Comprobantes o en la web) sale de una sola fuente: nunca se cobra dos veces
    ya = pdb.pagos_de_ingreso([postulacion])[str(postulacion["_id"])] if postulacion.get("_id") else {}
    for i in items:
        i["pago"] = ya.get(i["concepto"])
    por_pagar = [i for i in items if not i["pago"]]
    return {"items": items, "total": round(sum(i["monto"] for i in items), 2), "faltan": faltan, "periodo": periodo,
            "categoria": categoria, "completo": bool(ya.get("ingreso") and ya.get("anual")), "por_pagar": por_pagar, "total_por_pagar": round(sum(i["monto"] for i in por_pagar), 2),
            "web_por_verificar": ya.get("web_por_verificar") or ""}


def pagar_ingreso(persona: dict, solo: str = "") -> tuple[dict, bool]:
    """Solo quien fue admitido (postulación «Aprobado») paga su ingreso desde la web. Los socios nunca lo ven.
    Paga todo junto o, con `solo="ingreso"`, primero la cuota de ingreso y la anual después (decisión del usuario,
    2026-12-29). No toca Cobranzas: todavía no es socio. Al confirmarse queda en su postulación y se aplica en el alta."""
    pos = postulacion_aprobada(persona)
    if not pos:
        raise Invalido("El pago de ingreso es solo para postulantes admitidos.")
    d = detalle_ingreso(pos)
    if not d["faltan"] and not d["por_pagar"]:
        raise Invalido("Tu pago de ingreso ya está registrado.")
    pagar = [{k: v for k, v in i.items() if k != "pago"} for i in d["por_pagar"]
             if solo != "ingreso" or i["concepto"] == "ingreso"]
    if solo == "ingreso" and d["por_pagar"] and not pagar:
        raise Invalido("Tu cuota de ingreso ya está registrada.")
    total = round(sum(i["monto"] for i in pagar), 2)
    ya = ordenes_col.find_one({"clave": f"ingreso:{pos['_id']}", "activa": True})
    distinta = ya and ([i.get("concepto") for i in ya.get("items") or []] != [i["concepto"] for i in pagar]
                       or abs(float(ya.get("monto") or 0) - total) > 0.009)
    if distinta and ya.get("estado") == "por_pagar" and (ya.get("pasarela") or {}).get("estado") != "autorizando":
        anular(str(ya["_id"]), "sistema", "Cambió lo que va a pagar de su ingreso: se genera de nuevo.")
        ya = None
    if ya:
        ya["_id"] = str(ya["_id"])
        return ya, False
    if d["faltan"] or len(d["items"]) < 2:
        raise Invalido("Todavía no tenemos cargados los montos de ingreso. Escríbenos y te los confirmamos.")
    return _insertar({
        "tipo": "ingreso", "clave": f"ingreso:{pos['_id']}", "postulante_id": str(pos["_id"]),
        "items": pagar, "periodo": d["periodo"],
        "descripcion": "Ingreso a IPIDET: " + " + ".join(i["descripcion"] for i in pagar),
        "cuenta_id": persona["id"], "email": persona["email"], "nombre": persona["nombre_completo"],
        "member_id": None, "monto": total, "estado": "por_pagar",
    }, persona["email"])


def cerrar_ingreso_pagado(postulante_ids, usuario: str) -> None:
    """Su pago de ingreso se registró en Comprobantes: la solicitud de la página web que aún no pagaba se anula, para que
    no lo pague otra vez. Si falta algo por pagar, la web le genera otra solo por eso."""
    for o in ordenes_col.find({"clave": {"$in": [f"ingreso:{x}" for x in postulante_ids]}, "activa": True, "estado": "por_pagar"}):
        try:
            anular(str(o["_id"]), usuario, "Su pago de ingreso se registró en Comprobantes.")
        except Invalido:
            logger.warning("No se anuló la solicitud de ingreso %s", o["_id"])


def pagar_empresa(persona: dict, claves: list[str], sociedad_id: str) -> tuple[dict, bool]:
    """Una orden con las cuotas que la empresa eligió de sus socios. El monto lo pone el servidor."""
    import uuid
    from webapp.sitio import empresas
    if not persona.get("registrada"):
        raise Invalido("Completa tu cuenta antes de pagar.")
    acc = empresas.acceso(persona["email"])
    if not acc:
        raise Invalido("Tu correo no administra ninguna empresa.")
    sociedad = next((x for x in acc["sociedades"] if x["id"] == sociedad_id), None)
    if not sociedad:
        raise Invalido("Elige a nombre de qué sociedad va la factura.")
    claves = list(dict.fromkeys(str(x) for x in claves or []))[:300]
    if not claves:
        raise Invalido("Elige al menos una cuota.")
    pendientes = {p["clave"]: {**p, "member_id": f["member_id"], "socio": f["nombre"]}
                  for f in empresas.socios(acc) for p in f["pendientes"]}
    faltan = [k for k in claves if k not in pendientes]
    if faltan:
        raise Invalido("Alguna cuota ya no está pendiente. Vuelve a cargar la página.")
    items = [pendientes[k] for k in claves]
    if any(i["en_curso"] for i in items):
        raise Invalido("Alguna de esas cuotas ya está en otra solicitud de pago.")
    if any(i["monto"] <= 0 for i in items):
        raise Invalido("Alguna cuota todavía no tiene monto. Escríbenos y te lo confirmamos.")
    total = round(sum(i["monto"] for i in items), 2)
    socios = len({i["member_id"] for i in items})
    return _insertar({
        "tipo": "empresa", "clave": f"empresa:{uuid.uuid4().hex}",
        "items": [{"clave": i["clave"], "payment_id": i["payment_id"], "cuota_numero": i["cuota_numero"],
                   "member_id": i["member_id"], "socio": i["socio"], "periodo": i["periodo"], "monto": i["monto"],
                   "descripcion": i["descripcion"]} for i in items],
        "empresa": {**sociedad, "grupo": acc["grupo"]},
        "descripcion": f"Cuotas de {socios} socio{'s' if socios != 1 else ''} · {sociedad['razon_social']}",
        "cuenta_id": persona["id"], "email": persona["email"], "nombre": persona["nombre_completo"],
        "member_id": None, "monto": total, "estado": "por_pagar",
    }, persona["email"])


# ── Informar el pago ──────────────────────────────────────────────────────────

def ruc_valido(ruc: str) -> bool:
    """11 dígitos, prefijo de SUNAT y dígito verificador (una sola regla: db.ruc_valido)."""
    return pdb.ruc_valido(ruc)


def _facturacion(datos: dict, monto: float) -> dict:
    from webapp.web_publica import dato_persona
    if datos.get("comp_tipo") == "factura":
        f = {"tipo": "factura", "ruc": re.sub(r"\D", "", str(datos.get("ruc") or "")),
             "razon_social": dato_persona(datos.get("razon_social"), 160),
             "direccion": ""}
        if not ruc_valido(f["ruc"]):
            raise Invalido("Revisa el RUC: debe tener 11 dígitos y ser uno válido de SUNAT.")
        if not f["razon_social"]:
            raise Invalido("Para la factura falta la razón social.")
        from webapp import consulta_documento
        f["direccion"] = consulta_documento.direccion_de_ruc(f["ruc"])   # no se le pide a quien paga
        return f
    f = {"tipo": "boleta", "dni": re.sub(r"\D", "", str(datos.get("dni") or "")),
         "nombre": dato_persona(datos.get("comp_nombre"), 120)}
    if not f["nombre"]:
        raise Invalido("Falta el nombre para la boleta.")
    # El DNI es obligatorio en toda boleta pagada en la página web, aunque SUNAT lo exija solo desde S/ 700
    # (decisión del usuario, 2026-12-23): así el comprobante siempre identifica a quien pagó.
    if len(f["dni"]) != 8:
        raise Invalido("Escribe el DNI (8 dígitos) para la boleta.")
    return f


def _fecha_pago(valor: str) -> str:
    try:
        f = date.fromisoformat(str(valor or ""))
    except ValueError:
        raise Invalido("Revisa la fecha del pago.")
    hoy = date.fromisoformat(config.hoy())
    if f > hoy or f < hoy - timedelta(days=366):
        raise Invalido("La fecha del pago no puede ser futura ni de hace más de un año.")
    return f.isoformat()


def informar_pago(orden: dict, datos: dict, archivo: bytes, usuario: str) -> dict:
    from webapp.web_publica import dato_persona
    if orden.get("estado") not in SIN_COBRAR:
        raise Invalido("Esta solicitud ya no admite cambios.")
    from webapp import fraccionamiento
    metodo = next((m for m in pagos.disponibles("eventos" if orden["tipo"] == "evento" else "cuotas")
                   if m.get("id") == datos.get("metodo_id") and fraccionamiento.medio_permitido_web(orden, m)), None)
    if not metodo:
        raise Invalido("Elige un medio de pago.")
    cambios = {
        "fecha_pago": _fecha_pago(datos.get("fecha_pago")),
        "operacion": dato_persona(datos.get("operacion"), 40),
        "facturacion": _facturacion(datos, orden["monto"]),
        # Copia del medio tal como lo vio la persona, aunque luego se edite.
        "metodo": {k: metodo.get(k) for k in ("id", "tipo", "nombre", "banco", "numero", "cci", "titular", "qr_id")},
        "estado": "en_revision", "observacion": "", "updated_at": config.ahora(),
    }
    # Las dos cosas, siempre (decisión del usuario, 2026-12-29): con la operación el abono se reconoce en el banco
    if not re.search(r"\d", cambios["operacion"]):
        raise Invalido("Escribe el número de operación que figura en tu constancia.")
    tipo_archivo = None
    if archivo:
        if len(archivo) > MAX_ARCHIVO:
            raise Invalido("La constancia pesa más de 4 MB.")
        tipo_archivo = next(((mime, ext) for firma, mime, ext in _FIRMAS if archivo.startswith(firma)), None)
        if not tipo_archivo:
            raise Invalido("La constancia debe ser una imagen JPG o PNG, o un PDF.")
        if tipo_archivo[1] != "pdf":   # una foto de celular pesa megas: se guarda legible y liviana, sin sus metadatos
            from webapp.sitio import imagenes
            try:
                archivo, tipo_archivo = imagenes.procesar(archivo, lado=1800, calidad=80)[0], ("image/jpeg", "jpg")
            except Exception:  # noqa: BLE001  (archivo dañado o que no es una imagen)
                raise Invalido("No pudimos abrir la imagen de tu constancia. Prueba con otra captura o con el PDF.")
    elif not orden.get("voucher_id"):
        raise Invalido("Adjunta la constancia de tu pago (JPG, PNG o PDF).")
    if tipo_archivo:
        cambios["voucher_id"] = str(archivos_col.insert_one({
            "orden_id": orden["_id"], "datos": Binary(archivo), "tipo": tipo_archivo[0],
            "ext": tipo_archivo[1], "created_at": config.ahora()}).inserted_id)
    r = ordenes_col.update_one(
        {"_id": ObjectId(orden["_id"]), "estado": {"$in": list(SIN_COBRAR)}},
        {"$set": cambios, "$push": {"historial": _hist("pago informado", usuario, cambios["operacion"])}})
    if not r.matched_count:
        if tipo_archivo:
            archivos_col.delete_one({"_id": ObjectId(cambios["voucher_id"])})
        raise Invalido("Esta solicitud cambió mientras la enviabas. Vuelve a cargar la página.")
    if tipo_archivo and orden.get("voucher_id"):
        archivos_col.delete_one({"_id": ObjectId(orden["voucher_id"])})
    return {**orden, **cambios}


def voucher(orden: dict) -> dict | None:
    vid = orden.get("voucher_id")
    if not ObjectId.is_valid(vid or ""):
        return None
    return archivos_col.find_one({"_id": ObjectId(vid), "orden_id": orden["_id"]})


# ── Confirmar ─────────────────────────────────────────────────────────────────

def confirmar(orden_id: str, usuario: str, monto=None, fecha_pago: str = "", medio: str = "") -> dict:
    orden = por_id(orden_id)
    if not orden or orden.get("estado") not in SIN_COBRAR:
        raise Invalido("Esa orden no está pendiente de confirmar.")
    try:
        recibido = round(float(monto if monto not in (None, "") else orden["monto"]), 2)
    except (TypeError, ValueError):
        raise Invalido("El monto recibido no es válido.")
    if not 0 < recibido < 1_000_000:
        raise Invalido("El monto recibido no es válido.")
    fecha = _fecha_pago(fecha_pago or orden.get("fecha_pago") or config.hoy())
    # El medio sale del catálogo según la forma de pago (tarjeta, transferencia, Yape…), no del nombre de la cuenta
    metodo = orden.get("metodo") or {}
    medio = (medio or pagos.medio_de_catalogo(metodo.get("tipo")) or metodo.get("nombre") or "").strip()[:80]
    tomada = ordenes_col.find_one_and_update(
        {"_id": ObjectId(orden_id), "estado": orden["estado"]},
        {"$set": {"estado": "confirmando", "updated_at": config.ahora()}})
    if not tomada:
        raise Invalido("Otra persona está atendiendo esta orden.")
    try:
        cambios: dict = {}
        if orden["tipo"] == "evento":
            if recibido + 0.009 < orden["monto"]:
                raise Invalido(f"El evento cuesta {config.soles(orden['monto'])}: con menos no se confirma la inscripción.")
            _inscripcion_confirmada(orden)
        elif orden["tipo"] == "ingreso":
            # No toca Cobranzas (aún no es socio): queda en su postulación y se aplica al darle de alta.
            if abs(recibido - orden["monto"]) > 0.009:
                raise Invalido(f"El ingreso es por {config.soles(orden['monto'])}: confírmalo completo o pide que corrija el pago.")
            # Puede pagar en dos partes: cada concepto entra una sola vez, con su propia fecha, medio y solicitud.
            conceptos = [{**i, "orden_id": orden["_id"], "fecha_pago": fecha, "medio": medio} for i in orden["items"]]
            pos = {"_id": ObjectId(orden["postulante_id"]), "etapa": "aprobado"}
            hist = _hist("pago de ingreso confirmado", usuario, config.soles(recibido))
            r = pdb.postulantes_col.update_one(
                {**pos, "pago_ingreso": {"$exists": False}},
                {"$set": {"pago_ingreso": {"orden_id": orden["_id"], "monto": recibido, "fecha_pago": fecha, "medio": medio,
                                           "periodo": orden.get("periodo"), "items": conceptos,
                                           "confirmado_por": usuario, "fecha": config.ahora()},
                          "updated_at": config.ahora()}, "$push": {"historial": hist}})
            if not r.matched_count:
                r = pdb.postulantes_col.update_one(
                    {**pos, "pago_ingreso": {"$exists": True},
                     "pago_ingreso.items.concepto": {"$nin": [i["concepto"] for i in conceptos]}},
                    {"$push": {"pago_ingreso.items": {"$each": conceptos}, "historial": hist},
                     "$inc": {"pago_ingreso.monto": recibido}, "$set": {"updated_at": config.ahora()}})
            if not r.matched_count:
                raise Invalido("La postulación ya no está «Aprobado» o ya tiene pagado ese concepto: revísala antes de confirmar.")
            cambios["activa"] = False
        elif orden["tipo"] == "empresa":
            if abs(recibido - orden["monto"]) > 0.009:
                raise Invalido(f"El pago de la empresa es por {config.soles(orden['monto'])}: confírmalo completo. "
                               "Si pagaron solo algunas cuotas, anula esta solicitud y que elijan de nuevo.")
            emp = orden.get("empresa") or {}
            # Primero se revisan todas; recién entonces se aplican (no queda a medias si una ya no es deuda).
            for it in orden["items"]:
                _aplicar_cuota({**it, "nombre": emp.get("razon_social", "")}, it["monto"], fecha, medio, solo_validar=True)
            cambios["pago_aplicado"] = [
                {**_aplicar_cuota({**it, "nombre": emp.get("razon_social", "")}, it["monto"], fecha, medio,
                                  empresa=emp.get("nombre") or None, empresa_id=emp.get("id") or None),
                 "payment_id": it["payment_id"], "member_id": it["member_id"]}
                for it in orden["items"]]
            cambios["activa"] = False
        else:
            cambios["pago_aplicado"] = _aplicar_cuota(orden, recibido, fecha, medio)
            cambios["activa"] = False  # puede volver a pagar el saldo en otra orden
        cambios.update(estado="confirmada", monto_pagado=recibido, fecha_pago=fecha, medio_pago=medio,
                       observacion="", confirmada_at=config.ahora(), confirmada_por=usuario,
                       updated_at=config.ahora())
        ordenes_col.update_one({"_id": ObjectId(orden_id)}, {
            "$set": cambios, "$push": {"historial": _hist("pago confirmado", usuario, config.soles(recibido))}})
    except Invalido:
        ordenes_col.update_one({"_id": ObjectId(orden_id)}, {"$set": {"estado": orden["estado"]}})
        raise
    catalogos.invalidar()
    if recibido > 0:
        cambios["comprobante_id"] = borrador_automatico(orden_id)
    return {**orden, **cambios}


def borrador_automatico(orden_id: str) -> str:
    """Todo pago confirmado de la página web deja su borrador en Comprobantes, listo para revisar y emitir por la
    plataforma (decisión del usuario, 2026-12-23). Nunca emite. Si no se puede (por ejemplo, ese pago ya tiene
    comprobante), el pago queda confirmado igual y Pagos web lo muestra «Sin comprobante»."""
    try:
        return str(preparar_comprobante(orden_id, "web (automático)") or "")
    except Exception as e:  # noqa: BLE001 — un borrador que no se arma no deshace un pago confirmado
        logger.warning("Pago web %s: no se preparó el borrador: %s", orden_id, e)
        return ""


def _aplicar_cuota(orden: dict, recibido: float, fecha: str, medio: str, solo_validar: bool = False,
                   empresa: str | None = None, empresa_id: str | None = None) -> dict:
    """Registra en Cobranzas lo pagado de una cuota (R3). `solo_validar`: revisa sin escribir nada."""
    pid, n = orden["payment_id"], orden.get("cuota_numero")
    pago = pdb.payments_col.find_one({"_id": ObjectId(pid), "member_id": orden["member_id"]})
    if not pago or pago.get("estado") not in catalogos.ESTADOS_CON_DEUDA:
        raise Invalido("En Cobranzas esa cuota ya no figura como deuda: revisa antes de confirmar.")
    if n:
        cuota = next((c for c in pago.get("cuotas") or [] if c.get("numero") == n), None)
        if pago.get("estado") != "fraccionamiento" or not cuota or cuota.get("estado") == "pagado":
            raise Invalido("Esa cuota del fraccionamiento ya no está pendiente.")
        if abs(recibido - float(cuota.get("monto") or 0)) > 0.009:
            raise Invalido("El monto no coincide con la cuota: corrige la cuota en Fraccionamientos y vuelve a confirmar.")
        if solo_validar:
            return {}
        pdb.update_cuota(pid, n, estado="pagado", fecha_pago=fecha, medio_pago=medio or None)
        return {"tipo_pago": "cuota", "numero": n}
    if pago.get("estado") == "fraccionamiento":
        raise Invalido("Ese período pasó a fraccionamiento: anula esta orden para que se pague por cuota.")
    saldo = variables_correo.saldo_de_pago(pago)
    if saldo <= 0:
        raise Invalido("No se puede calcular el saldo: revisa el producto del pago en Cobranzas.")
    if recibido > saldo + 0.009:
        raise Invalido(f"El saldo es {config.soles(saldo)}: no se puede registrar más que eso.")
    if solo_validar:
        return {}
    previos = pago.get("pagos_parciales") or []
    if not previos and recibido >= saldo - 0.009:
        pdb.update_payment(pid, estado="pagado", fecha_pago=fecha, medio=medio or None, pagado_por=orden.get("nombre"),
                           empresa=empresa, empresa_id=empresa_id)
        return {"tipo_pago": "principal"}
    # Pago a cuenta, o el que cierra un parcial: el estado lo pone _sync_estado_from_parciales (R3).
    ya = sum(p.get("monto") or 0 for p in previos)
    if not pago.get("monto_total"):
        pdb.set_monto_total(pid, round(saldo + (ya if pago.get("estado") == "parcial" else 0), 2))
    nuevo = pdb.add_pago_parcial(pid, monto=recibido, fecha_pago=fecha, medio=medio or None)
    return {"tipo_pago": "parcial", "numero": nuevo["numero"]}


def _inscripcion_confirmada(orden: dict) -> None:
    """El socio entra a los inscritos del evento y toda persona a Público, como los asistentes de Zoom."""
    eid, email = orden["evento_id"], orden["email"]
    if orden.get("member_id"):
        pdb.eventos_col.update_one(
            {"_id": ObjectId(eid), "inscritos.member_id": {"$ne": orden["member_id"]}},
            {"$push": {"inscritos": {"member_id": orden["member_id"], "nombre": orden.get("nombre", ""),
                                     "email": email, "fecha_ins": config.hoy(), "asistio": None,
                                     "orden_id": orden["_id"]}}})
    from webapp.web_publica import _ficha_publico
    pid = _ficha_publico(email, {"nombre": orden.get("nombre", "")}, "web-evento", orden.get("descripcion", ""))
    pdb.publico_col.update_one(
        {"_id": ObjectId(pid), "zoom_eventos.evento_id": {"$ne": eid}},
        {"$push": {"zoom_eventos": {"evento_id": eid, "evento_titulo": orden.get("descripcion", ""),
                                    "evento_fecha": orden.get("evento_fecha", ""), "asistio": None,
                                    "origen": "web"}}})


# ── Observar, anular, asistencia ──────────────────────────────────────────────

def observar(orden_id: str, motivo: str, usuario: str) -> dict:
    orden, motivo = por_id(orden_id), (motivo or "").strip()[:300]
    if not orden or orden.get("estado") not in SIN_COBRAR:
        raise Invalido("Esa orden no está pendiente.")
    if not motivo:
        raise Invalido("Escribe qué debe corregir la persona.")
    r = ordenes_col.update_one(
        {"_id": ObjectId(orden_id), "estado": {"$in": list(SIN_COBRAR)}},
        {"$set": {"estado": "observada", "observacion": motivo, "updated_at": config.ahora()},
         "$push": {"historial": _hist("observada", usuario, motivo)}})
    if not r.matched_count:
        raise Invalido("La orden cambió: vuelve a cargar la página.")
    return {**orden, "estado": "observada", "observacion": motivo}


def anular(orden_id: str, usuario: str, motivo: str = "", por_persona: bool = False) -> dict:
    orden, motivo = por_id(orden_id), (motivo or "").strip()[:300]
    if not orden:
        raise Invalido("No encontramos esa solicitud.")
    estado = orden.get("estado")
    if estado == "confirmada":
        if orden["tipo"] == "cuota":
            raise Invalido("Un pago de cuota confirmado se corrige en Cobranzas.")
        if por_persona and orden.get("monto"):
            raise Invalido("Para cancelar una inscripción pagada, escríbenos.")
        if por_persona and orden.get("evento_fecha", "") < config.hoy():
            raise Invalido("El evento ya pasó.")
        if not por_persona and orden.get("monto") and not motivo:
            raise Invalido("Es una inscripción pagada: escribe el motivo (devolución, nota de crédito…).")
    elif estado not in SIN_COBRAR:
        raise Invalido("Esa solicitud no se puede anular.")
    elif por_persona and estado == "en_revision":
        raise Invalido("Tu pago está en verificación. Escríbenos para anularlo.")
    r = ordenes_col.update_one(
        {"_id": ObjectId(orden_id), "estado": estado},
        {"$set": {"estado": "anulada", "activa": False, "observacion": motivo, "updated_at": config.ahora()},
         "$push": {"historial": _hist("anulada", usuario, motivo)}})
    if not r.matched_count:
        raise Invalido("La solicitud cambió: vuelve a cargar la página.")
    if estado == "confirmada":
        eid = orden["evento_id"]
        pdb.eventos_col.update_one({"_id": ObjectId(eid)}, {"$pull": {"inscritos": {"orden_id": orden_id}}})
        pdb.publico_col.update_one({"email": orden["email"]},
                                   {"$pull": {"zoom_eventos": {"evento_id": eid, "origen": "web"}}})
    return {**orden, "estado": "anulada", "observacion": motivo}


def marcar_asistencia(orden_id: str, asistio: bool | None) -> None:
    o = por_id(orden_id)
    if not o or o.get("tipo") != "evento" or o.get("estado") != "confirmada":
        raise Invalido("Solo se marca asistencia de una inscripción confirmada.")
    ordenes_col.update_one({"_id": ObjectId(orden_id)}, {"$set": {"asistio": asistio}})
    pdb.publico_col.update_one({"email": o["email"], "zoom_eventos.evento_id": o["evento_id"]},
                               {"$set": {"zoom_eventos.$.asistio": asistio}})
    if o.get("member_id"):
        pdb.marcar_asistencia(o["evento_id"], o["member_id"], asistio)


# ── Facturación: solo borradores ──────────────────────────────────────────────

def comprobante_de(orden: dict) -> dict | None:
    cid = orden.get("comprobante_id")
    if not ObjectId.is_valid(cid or ""):
        return None
    c = pdb.comprobantes_col.find_one({"_id": ObjectId(cid), "estado": {"$ne": "anulado"}},
                                      {"xml_raw": 0, "sunat_xml": 0})
    if c:
        c["_id"] = str(c["_id"])
    return c


def preparar_comprobante(orden_id: str, usuario: str) -> str:
    """Deja un borrador en Comprobantes. No numera, no sincroniza pagos y no emite."""
    o = por_id(orden_id)
    if not o or o.get("estado") != "confirmada" or not o.get("monto"):
        raise Invalido("Solo se prepara el comprobante de un pago confirmado.")
    actual = comprobante_de(o)
    if actual:
        return actual["_id"]
    f = o.get("facturacion") or {}
    socio = pdb.members_col.find_one({"member_id": o["member_id"]}, {"dni": 1}) if o.get("member_id") else None
    factura = f.get("tipo") == "factura"
    monto = o.get("monto_pagado") or o["monto"]
    item = {"member_id": o.get("member_id") or "", "producto_nombre": o["descripcion"], "monto": monto,
            "orden_id": o["_id"]}
    ap = o.get("pago_aplicado") or {}
    if o["tipo"] in ("cuota", "empresa"):
        aplicados = ap if isinstance(ap, list) else [{**ap, "payment_id": o.get("payment_id")}]
        lineas = [{"payment_id": a.get("payment_id"), "tipo_pago": a.get("tipo_pago", "principal"),
                   "cuota_numero": a.get("numero") if a.get("tipo_pago") == "cuota" else None}
                  for a in aplicados if isinstance(a, dict)]
        ya = pdb.pagos_ya_facturados(lineas)
        if ya:
            raise Invalido("Ese pago ya tiene comprobante en Comprobantes ("
                           + ", ".join(x.get("numero") or "borrador" for x in ya) + "): no se prepara otro.")
    if o["tipo"] == "empresa":
        return _comprobante_empresa(o, usuario)
    if o["tipo"] == "ingreso":
        return _comprobante_ingreso(o, usuario)
    if o["tipo"] == "evento":
        item["evento_id"] = o["evento_id"]   # nunca se cruza con cuotas
        afect = o.get("tipo_afectacion") or eventos.afectacion(eventos.por_id(o["evento_id"]) or {})
        item["tipo_afectacion"] = afect     # "" = el borrador queda «IGV por definir» y no se puede emitir
        if o.get("tasa_igv"):
            item["tasa_igv"] = o["tasa_igv"]
    else:
        item.update(payment_id=o["payment_id"], tipo_pago=ap.get("tipo_pago", "principal"))
        if ap.get("tipo_pago") == "cuota":
            item["cuota_numero"] = ap.get("numero")
    cid = pdb.create_comprobante(
        numero="", tipo="factura" if factura else "boleta", fecha_emision="", monto_total=monto,
        producto_nombre=o["descripcion"], concepto=o["descripcion"],
        empresa=f.get("razon_social", "") if factura else "",
        socios=[o["member_id"]] if o.get("member_id") else [],
        items=[item], ruc=f.get("ruc", "") if factura else "", estado="pre_registrado",
        destinatario_id="" if factura else (o.get("member_id") or ""),
        destinatario_nombre="" if factura else (f.get("nombre") or o.get("nombre", "")),
        destinatario_dni="" if factura else (f.get("dni") or (socio or {}).get("dni") or ""),
        medio_pago=o.get("medio_pago", ""), fecha_pago=o.get("fecha_pago", ""),
        origen_emision="plataforma",   # lo pagado en la página web se emite por la plataforma, nunca por SOL
        direccion=f.get("direccion", "") if factura else "")
    if ap.get("tipo_pago") == "parcial":
        # Sin este vínculo, al completar el borrador el cruce registraría otra vez el mismo parcial.
        pdb.update_pago_parcial(o["payment_id"], ap["numero"], comprobante_id=cid)
    ordenes_col.update_one({"_id": ObjectId(orden_id)}, {
        "$set": {"comprobante_id": cid, "updated_at": config.ahora()},
        "$push": {"historial": _hist("borrador de comprobante", usuario)}})
    return cid


def _comprobante_ingreso(o: dict, usuario: str) -> str:
    """Borrador con una línea por concepto (cuota de ingreso, que nunca salda pagos, y cuota anual), con su
    `postulante_id`. La anual recibe su payment_id al darle de alta (antes no existe el pago) y ahí cruza con Cobranzas."""
    f = o.get("facturacion") or {}
    factura = f.get("tipo") == "factura"
    items = []
    pos = pdb.postulantes_col.find_one({"_id": ObjectId(o["postulante_id"])}) or {}
    ya = pdb.pagos_de_ingreso([pos])[str(pos["_id"])] if pos else {}
    for it in o["items"]:
        if (ya.get(it["concepto"]) or {}).get("comprobante_id"):
            raise Invalido("Ese pago de ingreso ya tiene comprobante: revisa si pagó dos veces.")
        prod = pdb.productos_col.find_one({"_id": ObjectId(it["producto_id"])}, {"tipo_afectacion": 1}) \
            if ObjectId.is_valid(it.get("producto_id") or "") else None
        linea = {"member_id": "", "producto_nombre": it["descripcion"], "monto": it["monto"], "orden_id": o["_id"],
                 "producto_id": it.get("producto_id", ""), "tipo_producto": it["tipo_producto"],
                 "postulante_id": o["postulante_id"]}
        if (prod or {}).get("tipo_afectacion"):
            linea["tipo_afectacion"] = prod["tipo_afectacion"]
        items.append(linea)
    monto = round(sum(i["monto"] for i in items), 2)
    cid = pdb.create_comprobante(
        numero="", tipo="factura" if factura else "boleta", fecha_emision="", monto_total=monto,
        producto_nombre="Ingreso de nuevo asociado", concepto=o["descripcion"],
        empresa=f.get("razon_social", "") if factura else "", socios=[], items=items,
        ruc=f.get("ruc", "") if factura else "", estado="pre_registrado", destinatario_id="",
        destinatario_nombre="" if factura else (f.get("nombre") or o.get("nombre", "")),
        destinatario_dni="" if factura else f.get("dni", ""),
        medio_pago=o.get("medio_pago", ""), fecha_pago=o.get("fecha_pago", ""),
        origen_emision="plataforma",   # lo pagado en la página web se emite por la plataforma, nunca por SOL
        direccion=f.get("direccion", "") if factura else "")
    ordenes_col.update_one({"_id": ObjectId(o["_id"])}, {
        "$set": {"comprobante_id": cid, "updated_at": config.ahora()},
        "$push": {"historial": _hist("borrador de comprobante", usuario)}})
    return cid


def _comprobante_empresa(o: dict, usuario: str) -> str:
    """Un borrador con una línea por cuota pagada, vinculada a su pago (R8). Factura a la sociedad elegida."""
    f = o.get("facturacion") or {}
    emp = o.get("empresa") or {}
    aplicados = {a.get("payment_id"): a for a in o.get("pago_aplicado") or [] if isinstance(a, dict)}
    items = []
    for it in o["items"]:
        ap = aplicados.get(it["payment_id"], {})
        linea = {"member_id": it["member_id"], "producto_nombre": f"{it['descripcion']} · {it['socio']}",
                 "monto": it["monto"], "orden_id": o["_id"], "payment_id": it["payment_id"],
                 "tipo_pago": ap.get("tipo_pago", "principal")}
        if ap.get("tipo_pago") == "cuota":
            linea["cuota_numero"] = ap.get("numero")
        items.append(linea)
    monto = round(sum(i["monto"] for i in items), 2)
    factura = f.get("tipo", "factura") == "factura"
    cid = pdb.create_comprobante(
        numero="", tipo="factura" if factura else "boleta", fecha_emision="", monto_total=monto,
        producto_nombre="Cuotas de asociados", concepto=o["descripcion"],
        empresa=(f.get("razon_social") or emp.get("razon_social", "")) if factura else "",
        socios=sorted({i["member_id"] for i in items}), items=items,
        ruc=(f.get("ruc") or emp.get("ruc", "")) if factura else "", estado="pre_registrado",
        destinatario_id="", destinatario_nombre="" if factura else f.get("nombre", ""),
        destinatario_dni="" if factura else f.get("dni", ""),
        medio_pago=o.get("medio_pago", ""), fecha_pago=o.get("fecha_pago", ""),
        origen_emision="plataforma",   # lo pagado en la página web se emite por la plataforma, nunca por SOL
        direccion=f.get("direccion", "") if factura else "")
    for it in o["items"]:
        ap = aplicados.get(it["payment_id"], {})
        if ap.get("tipo_pago") == "parcial":
            pdb.update_pago_parcial(it["payment_id"], ap["numero"], comprobante_id=cid)
    ordenes_col.update_one({"_id": ObjectId(o["_id"])}, {
        "$set": {"comprobante_id": cid, "updated_at": config.ahora()},
        "$push": {"historial": _hist("borrador de comprobante", usuario)}})
    return cid
