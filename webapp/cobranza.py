"""Cobranza: quién debe qué, a quién conviene escribir y qué resultado dio (decisión del usuario, 2026-12-22:
«repotenciar las cobranzas, cobrar todo lo que nos deben»).

Una sola fuente para Comunicaciones (segmentos y variables de deuda), Cobranzas y la ficha del socio:

- **Cartera** (`cartera`): por socio, cada período con saldo (`variables_correo.saldo_de_pago`), qué parte ya es
  exigible (cuota completa o cuotas de fraccionamiento vencidas) y qué parte aún no vence.
- **Nunca se le escribe a quien no corresponde**: deuda a cargo de su empresa (se le cobra a ella), pago informado en
  la página web que el equipo aún no verifica, fraccionamiento al día (sus cuotas tienen su propio recordatorio en
  Fraccionamientos) y quien recibió un correo de cobranza hace pocos días. Cada exclusión se cuenta y se muestra.
- **Resultados** (`resultados`): de cada envío de cobranza, cuántos pagaron después y cuánto se recuperó, comparando
  con la deuda que tenían al enviarse (`comunicaciones.deuda_al_enviar`).

Nada de esto envía correos: el envío siempre lo aprueba una persona en Comunicaciones (R12 de cobranzas).
"""
from datetime import date, datetime, timezone

from config import catalogos
from webapp import db as pdb

# Segmentos de cobranza (lógica, no datos): clave → (nombre, plantilla sugerida)
SEGMENTOS = {
    "todos":      ("Todos los que deben", "cobranza_varios_periodos"),
    "solo_actual": ("Deben solo la cuota del período de trabajo", "recordatorio"),
    "actual":     ("Deben la cuota del período de trabajo (con o sin años anteriores)", "recordatorio"),
    "anteriores": ("Deben cuotas de años anteriores", "cobranza_perdida_condicion"),
    "varios":     ("Deben dos años o más", "cobranza_varios_periodos"),
}
DIAS_SIN_CONTACTO = 7   # por defecto: no repetir un correo de cobranza a quien lo recibió hace menos de 7 días


def _hoy() -> str:
    return date.today().isoformat()


def cartera(member_ids: list[str] | None = None) -> dict[str, dict]:
    """{member_id: {lineas, total, exigible, por_vencer, periodos, a_cargo_empresa, en_revision, solo_fracc_al_dia}}.
    Tres consultas para toda la lista (pagos, facturas a cargo de empresas, pagos web por verificar)."""
    from webapp import fraccionamiento, variables_correo
    from webapp.sitio import ordenes
    q: dict = {"estado": {"$in": list(catalogos.ESTADOS_CON_DEUDA)}}
    if member_ids is not None:
        q["member_id"] = {"$in": list(dict.fromkeys(m for m in member_ids if m))}
    a_cargo = pdb.pagos_a_cargo_de_empresa()
    revision = ordenes.pagos_por_verificar()
    hoy = _hoy()
    cache: dict = {}
    out: dict[str, dict] = {}
    for p in pdb.payments_col.find(q, {"member_id": 1, "periodo": 1, "estado": 1, "producto_id": 1, "cuotas": 1,
                                       "monto_objetivo": 1, "monto_total": 1, "pagos_parciales": 1, "descuento": 1,
                                       "acuerdo": 1, "en_acuerdo": 1}):
        mid, pid, per = p["member_id"], str(p["_id"]), str(p.get("periodo") or "")
        c = out.setdefault(mid, {"lineas": [], "total": 0.0, "exigible": 0.0, "por_vencer": 0.0, "periodos": [],
                                 "a_cargo_empresa": [], "en_revision": [], "solo_fracc_al_dia": False})
        if pdb.a_cargo_de_empresa(p, a_cargo):
            c["a_cargo_empresa"].append(per)
            continue
        saldo = variables_correo.saldo_de_pago(p, cache)
        if saldo <= 0:
            continue
        if pid in revision:
            c["en_revision"].append(per)
        linea = {"payment_id": pid, "periodo": per, "estado": p.get("estado"), "saldo": saldo,
                 "concepto": f"Cuota anual {per}", "vencidas": [], "proximas": []}
        if p.get("estado") == "fraccionamiento" and p.get("cuotas"):
            anios = fraccionamiento.anios_del_acuerdo(p)
            linea["concepto"] = (f"Fraccionamiento ({fraccionamiento.descripcion_plan(p)})" if len(anios) > 1
                                 else f"Fraccionamiento de la cuota anual {per}")
            n_total = len(p["cuotas"])
            for q_ in sorted(p["cuotas"], key=lambda x: x.get("numero") or 0):
                if q_.get("estado") == "pagado":
                    continue
                item = {"numero": q_.get("numero"), "de": n_total, "monto": float(q_.get("monto") or 0),
                        "fecha_venc": q_.get("fecha_venc") or ""}
                (linea["vencidas"] if item["fecha_venc"] and item["fecha_venc"] < hoy else linea["proximas"]).append(item)
            exigible = round(sum(x["monto"] for x in linea["vencidas"]), 2)
        else:
            exigible = saldo
        linea["exigible"] = exigible
        c["lineas"].append(linea)
        c["total"] = round(c["total"] + saldo, 2)
        c["exigible"] = round(c["exigible"] + exigible, 2)
        c["por_vencer"] = round(c["por_vencer"] + saldo - exigible, 2)
    for c in out.values():
        c["lineas"].sort(key=lambda x: x["periodo"])
        c["periodos"] = [x["periodo"] for x in c["lineas"]]
        c["solo_fracc_al_dia"] = bool(c["lineas"]) and c["exigible"] <= 0
    return out


def en_segmento(c: dict, segmento: str, periodo_actual: str) -> bool:
    """Si la deuda exigible del socio cae en el segmento."""
    exigibles = [x for x in c.get("lineas") or [] if x.get("exigible", 0) > 0]
    if not exigibles:
        return False
    pers = {x["periodo"] for x in exigibles}
    if segmento == "solo_actual":
        return pers == {periodo_actual}
    if segmento == "actual":
        return periodo_actual in pers
    if segmento == "anteriores":
        return any(p < periodo_actual for p in pers)
    if segmento == "varios":
        return len(pers) >= 2
    return True   # «todos»


def ultimo_contacto(member_ids: list[str] | None = None) -> dict[str, datetime]:
    """Fecha del último correo de cobranza enviado a cada socio (Comunicaciones, campañas y programados)."""
    match: dict = {"cobranza": True}
    pipeline = [{"$match": match}, {"$unwind": "$member_ids_enviados"}]
    if member_ids is not None:
        pipeline.append({"$match": {"member_ids_enviados": {"$in": list(member_ids)}}})
    pipeline.append({"$group": {"_id": "$member_ids_enviados", "fecha": {"$max": "$fecha"}}})
    out = {x["_id"]: x["fecha"] for x in pdb.comunicaciones_col.aggregate(pipeline)}
    # Los recordatorios de cuotas que se aprueban en Fraccionamientos también cuentan (no escribir dos veces)
    q: dict = {"recordatorios.0": {"$exists": True}}
    if member_ids is not None:
        q["member_id"] = {"$in": list(member_ids)}
    for p in pdb.payments_col.find(q, {"member_id": 1, "recordatorios.fecha": 1}):
        for r in p.get("recordatorios") or []:
            try:
                f = datetime.fromisoformat(r["fecha"]).replace(tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue
            ant = out.get(p["member_id"])
            if ant is None or (ant.replace(tzinfo=timezone.utc) if ant.tzinfo is None else ant) < f:
                out[p["member_id"]] = f
    return out


def _dias_desde(fecha) -> int | None:
    if not fecha:
        return None
    if fecha.tzinfo is None:
        fecha = fecha.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - fecha).days


def destinatarios(segmento: str = "todos", dias_sin_contacto: int | None = DIAS_SIN_CONTACTO, monto_min: float = 0,
                  base: list[dict] | None = None) -> dict:
    """Socios a los que conviene escribir en este segmento y, aparte, los que se dejan fuera y por qué.
    `base` = destinatarios ya filtrados por ubicación, título, etc. (`db.get_comunicacion_destinatarios`)."""
    from webapp import variables_correo
    per = catalogos.get_periodo_actual()
    base = base if base is not None else pdb.get_comunicacion_destinatarios(periodo=per)
    ids = [d["member_id"] for d in base]
    car = cartera(ids)
    contacto = ultimo_contacto(ids)
    excluidos = {"empresa": [], "revision": [], "fracc_al_dia": [], "contactado": [], "monto": []}
    salida = []
    for d in base:
        c = car.get(d["member_id"])
        if not c or (not c["lineas"] and not c["a_cargo_empresa"]):
            continue                      # no debe nada
        if not c["lineas"]:
            excluidos["empresa"].append(d)  # todo lo que debe lo paga su empresa
            continue
        if c["solo_fracc_al_dia"]:
            excluidos["fracc_al_dia"].append(d)
            continue
        if not en_segmento(c, segmento, per):
            continue
        if c["en_revision"]:
            excluidos["revision"].append(d)
            continue
        if monto_min and c["exigible"] < monto_min:
            excluidos["monto"].append(d)
            continue
        dias = _dias_desde(contacto.get(d["member_id"]))
        if dias_sin_contacto and dias is not None and dias < dias_sin_contacto:
            excluidos["contactado"].append({**d, "dias": dias})
            continue
        salida.append({**d, "deuda_total": c["total"], "deuda_exigible": c["exigible"],
                       "periodos_adeudados": variables_correo._lista(c["periodos"]),
                       "ultimo_contacto": contacto[d["member_id"]].isoformat() if d["member_id"] in contacto else "",
                       "dias_contacto": dias})
    salida.sort(key=lambda x: (-x["deuda_exigible"], x["nombre"]))
    return {"destinatarios": salida, "excluidos": {k: len(v) for k, v in excluidos.items()},
            "excluidos_detalle": {k: [{"member_id": x["member_id"], "nombre": x["nombre"], **({"dias": x["dias"]} if "dias" in x else {})}
                                      for x in v][:50] for k, v in excluidos.items()}}


def resumen() -> dict:
    """Tablero de cobranza: cuánto se debe, cuánto ya es exigible, por segmento y lo que queda fuera."""
    per = catalogos.get_periodo_actual()
    activos = {m["member_id"]: m for m in pdb.members_col.find(
        {"estado": "activo"}, {"member_id": 1, "emails": 1, "excluir_comunicaciones": 1})}
    car = cartera(list(activos))
    seg = {k: {"socios": 0, "monto": 0.0, "nombre": v[0], "plantilla": v[1]} for k, v in SEGMENTOS.items()}
    tot = {"socios": 0, "total": 0.0, "exigible": 0.0, "por_vencer": 0.0, "empresa": 0, "revision": 0,
           "fracc_al_dia": 0, "sin_correo": 0, "excluido_permanente": 0}
    por_periodo: dict[str, dict] = {}
    for mid, c in car.items():
        if c["a_cargo_empresa"] and not c["lineas"]:
            tot["empresa"] += 1
            continue
        if not c["lineas"]:
            continue
        tot["socios"] += 1
        tot["total"] = round(tot["total"] + c["total"], 2)
        tot["exigible"] = round(tot["exigible"] + c["exigible"], 2)
        tot["por_vencer"] = round(tot["por_vencer"] + c["por_vencer"], 2)
        for x in c["lineas"]:
            pp = por_periodo.setdefault(x["periodo"], {"socios": 0, "monto": 0.0})
            pp["socios"] += 1
            pp["monto"] = round(pp["monto"] + x["saldo"], 2)
        if c["solo_fracc_al_dia"]:
            tot["fracc_al_dia"] += 1
            continue
        if c["en_revision"]:
            tot["revision"] += 1
        m = activos.get(mid, {})
        if not any(e.get("estado") == "habilitado" for e in m.get("emails") or []):
            tot["sin_correo"] += 1
        if m.get("excluir_comunicaciones"):
            tot["excluido_permanente"] += 1
        for k in seg:
            if en_segmento(c, k, per):
                seg[k]["socios"] += 1
                seg[k]["monto"] = round(seg[k]["monto"] + c["exigible"], 2)
    return {"periodo": per, "totales": tot, "segmentos": seg,
            "por_periodo": dict(sorted(por_periodo.items())), "resultados": resultados(5)}


def resultados(limite: int = 5) -> list[dict]:
    """Los últimos envíos de cobranza y lo que pasó después: cuántos de los avisados ya no deben lo que debían al
    recibir el correo y cuánto se recuperó. Sin foto de la deuda (envíos antiguos), solo se cuenta quién ya no debe
    el período del filtro."""
    envios = list(pdb.comunicaciones_col.find(
        {"cobranza": True}, {"fecha": 1, "asunto": 1, "member_ids_enviados": 1, "deuda_al_enviar": 1, "filtros": 1,
                             "total_enviados": 1, "usuario": 1}).sort("fecha", -1).limit(limite))
    ids = list({m for e in envios for m in e.get("member_ids_enviados") or []})
    car = cartera(ids) if ids else {}
    out = []
    for e in envios:
        mids = e.get("member_ids_enviados") or []
        antes = e.get("deuda_al_enviar") or {}
        pagaron, recuperado = 0, 0.0
        if antes:
            for mid, monto in antes.items():
                ahora = (car.get(mid) or {}).get("total", 0.0)
                if monto > 0 and ahora < monto - 0.005:
                    recuperado += monto - ahora
                    if ahora <= 0.005:
                        pagaron += 1
        else:
            per = ((e.get("filtros") or {}).get("periodo") or "").strip()
            pagaron = sum(1 for mid in mids if per and per not in ((car.get(mid) or {}).get("periodos") or []))
        out.append({"id": str(e["_id"]), "fecha": e["fecha"].isoformat() if e.get("fecha") else "",
                    "asunto": e.get("asunto", ""), "enviados": e.get("total_enviados") or len(mids),
                    "pagaron": pagaron, "recuperado": round(recuperado, 2), "con_foto": bool(antes)})
    return out


def foto_de_deuda(member_ids: list[str]) -> dict[str, float]:
    """Deuda de cada socio al momento de enviarle un correo de cobranza (para medir después lo recuperado)."""
    car = cartera(member_ids)
    return {mid: (car.get(mid) or {}).get("total", 0.0) for mid in dict.fromkeys(member_ids) if mid}


def es_de_cobranza(asunto: str, cuerpo: str, plantilla: str = "", filtros: dict | None = None) -> bool:
    """Un envío es de cobranza si habla de una deuda (usa sus variables), sale de una plantilla de cobranza o del
    modo Cobranza de Comunicaciones."""
    from webapp import variables_correo
    if (filtros or {}).get("modo") == "cobranza":
        return True
    if variables_correo.usadas(asunto, cuerpo) & set(variables_correo.VARS_DE_DEUDA):
        return True
    p = pdb.plantillas_col.find_one({"key": plantilla}, {"origen": 1}) if plantilla else None
    return bool(p and p.get("origen") == "plantillas_cobranza" and "gracias" not in plantilla)
