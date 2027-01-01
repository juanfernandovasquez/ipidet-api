"""Ventas con tarjeta, una por una: cuáles ya depositó Niubiz y cuáles faltan (pedido del usuario, 2026-12-26: «un cruce
más rápido, efectivo y preciso… sabiendo lo que ya nos han depositado y quiénes, porque ya trackeamos todo»).

`ventas` junta lo que la plataforma ya sabe, sin guardar nada nuevo:
- **Página web**: todo pedido autorizado por Niubiz (`web_ordenes.pasarela`), con su ID de operación, tarjeta y hora.
- **Cobranzas**: lo pagado con tarjeta fuera de la página web (los medios de las reglas «abono neto»), sin repetir lo que
  ya es un pedido web (por FK). Su llave con Niubiz es el pedido de WordPress o el ID escrito en «N.º de operación».

Estado de cada venta, calculado al mirar:
  conciliada  su clave está en un movimiento del banco
  abonada     el reporte de Niubiz (por su ID) o un aviso por correo dice que ya se depositó; falta conciliar el banco
  por_abonar  Niubiz aún no la deposita (`atrasada` si ya debió llegar y el banco está cargado hasta esa fecha)

`grupo_de` reconoce un abono sin el reporte: Niubiz deposita TODAS las ventas de uno o varios días seguidos. Se compara
el total con el grupo completo, nunca con una combinación escogida. Aun así no es una llave: se propone para un clic, no
se liga solo (decisión del usuario, 2026-12-13). Con el reporte, que trae el ID de cada venta, sí se liga solo.
"""
import re
from datetime import date, datetime, timedelta, timezone

from config.mongo_client import db
from webapp import bancos_lote, bancos_niubiz

INICIO = "2026-11-01"          # solo hacia adelante: lo anterior no se corrige (decisión del usuario)
DIAS_GRACIA = 3                # feriados y fines de semana largos, antes de decir que un depósito está atrasado
OTRAS_REDES = ("amex", "american", "diners")   # las deposita otra entidad, aparte de Niubiz
DIAS_GRACIA_OTRAS = 7          # Expressnet tardó 5 días con una venta de Amex
_LIMA = timezone(timedelta(hours=-5))


def _hoy() -> str:
    return datetime.now(_LIMA).date().isoformat()


def _mas(dia: str, n: int) -> str:
    return (date.fromisoformat(dia) + timedelta(days=n)).isoformat()


def esperado(dia: str) -> str:
    """Día en que suele llegar al banco: el siguiente; lo del sábado y el domingo, el lunes."""
    d = date.fromisoformat(dia) + timedelta(days=1)
    return (d + timedelta(days=1) if d.weekday() == 6 else d).isoformat()


def _momento(pasarela: dict, respaldo: str) -> tuple[str, str]:
    """«261223001346» (hora de Lima) → ('2026-12-23', '00:13')."""
    m = re.fullmatch(r"(\d\d)(\d\d)(\d\d)(\d\d)(\d\d)\d\d", str(pasarela.get("fecha") or ""))
    return (f"20{m[1]}-{m[2]}-{m[3]}", f"{m[4]}:{m[5]}") if m else (respaldo or "", "")


def _medios() -> list[str]:
    from webapp import bancos
    return [x.strip().lower() for r in bancos.get_reglas() if r.get("accion") == "neto"
            for x in (r.get("medio") or "").split(",") if x.strip()] or ["niubiz"]


def redes_de(regla: dict | None) -> tuple:
    """Las marcas que deposita otra entidad según la regla del abono (su medio dice «American Express» o «Diners»); () si es
    la de Niubiz. Así qué entidad deposita qué tarjetas es un dato editable en Bancos → Reglas."""
    medios = [x.strip().lower() for x in ((regla or {}).get("medio") or "").split(",")]
    amex = any(m.startswith(("amex", "american")) for m in medios)
    return (("amex", "american") if amex else ()) + (("diners",) if any(m.startswith("diners") for m in medios) else ())


def ventas(cache: dict) -> list[dict]:
    """Todas las ventas con tarjeta desde INICIO, de la más reciente a la más antigua. `cache` lleva su lote."""
    if "ventas_tarjeta" in cache:
        return cache["ventas_tarjeta"]
    from webapp import bancos
    lote = cache.setdefault("lote", bancos_lote.Lote())
    ops = [o for o in lote.todos("bancos_niubiz_ops") if o.get("es_venta")]
    por_id = {o["id_operacion"]: o for o in ops if o.get("id_operacion")}
    por_wc = {f"WC#{o['wc']['pedido']}": o for o in ops if (o.get("wc") or {}).get("pedido")}
    filas, de_la_web, del_ingreso = [], set(), set()

    def agregar(r, fecha, origen, op, **extra):
        if r and fecha >= INICIO:
            filas.append({"registro": r, "claves": r["claves"], "monto": abs(r["monto"]), "fecha": fecha, "hora": "",
                          "quien": r.get("dueno") or r["etiqueta"], "concepto": r["etiqueta"].split(" — ", 1)[-1],
                          "member_id": r.get("member_id") or "", "url": r.get("url") or "", "origen": origen, "op": op,
                          "id_niubiz": (op or {}).get("id_operacion", ""), "marca": bancos_niubiz.MARCAS.get((op or {}).get("marca"), ""),
                          "ult4": (op or {}).get("tarjeta_ult4", ""), "ligable": r["valido"], "motivo": r.get("motivo") or "", **extra})

    for o in lote.todos("web_ordenes"):
        pas = o.get("pasarela") or {}
        if pas.get("estado") != "autorizada" or pas.get("ambiente") not in (None, "produccion"):
            continue
        r = bancos.registro("orden", str(o["_id"]), cache=cache)
        de_la_web |= set(r["claves"])
        if o.get("tipo") == "ingreso" and o.get("comprobante_id"):   # al darlo de alta, su cuota anual pasa a Cobranzas: es la misma venta
            del_ingreso.add(str(o["comprobante_id"]))
        fecha, hora = _momento(pas, o.get("fecha_pago"))
        agregar(r, fecha, "web", por_id.get(pas.get("transaccion")), hora=hora, id_niubiz=pas.get("transaccion") or "",
                marca=(pas.get("marca") or "").capitalize(), ult4=re.sub(r"\D", "", pas.get("tarjeta") or "")[-4:],
                quien=o.get("nombre") or o.get("email") or "", concepto=o.get("descripcion") or "",
                url=f"/members/{o['member_id']}" if o.get("member_id") else "/sitio/pagos")

    medios = _medios()
    for p in lote.todos("payments"):
        partes = [("cuota", c) for c in p.get("cuotas") or []] + [("parcial", c) for c in p.get("pagos_parciales") or []]
        for tipo, f in partes or [("pago", p)]:
            medio = (f.get("medio_pago") or "").lower()
            if (not (f.get("fecha_pago") or "") >= INICIO or not any(m in medio for m in medios)
                    or (tipo != "parcial" and f.get("estado") != "pagado")):
                continue
            numero = f.get("numero") if tipo != "pago" else None
            if bancos.clave_vinculo(tipo, str(p["_id"]), numero) in de_la_web or str(f.get("comprobante_id") or "") in del_ingreso:
                continue
            anotado = str(f.get("operacion") or "").strip()
            op = por_wc.get(f.get("pagado_por")) or por_id.get(anotado)
            es_id = re.fullmatch(r"\d{15}", anotado)   # el ID de Niubiz tiene 15 dígitos; una operación del BCP, 6 o 7
            agregar(bancos.registro(tipo, str(p["_id"]), numero, cache), f["fecha_pago"], "cobranzas", op,
                    **({"id_niubiz": anotado} if es_id and not op else {}))

    movs = {m["_id"]: m for m in cache["lote"].todos("bancos_movimientos")
            if m.get("claves") and (m.get("fecha") or "") >= INICIO and (m.get("monto") or 0) > 0}
    por_clave = {k: m for m in movs.values() for k in m["claves"]}
    hasta = max((e.get("hasta") or "" for e in db.bancos_estados.find({}, {"hasta": 1})), default="")
    for v in filas:
        mov = next((por_clave[k] for k in v["claves"] if k in por_clave), None)
        v["movimiento"] = {"id": str(mov["_id"]), "fecha": mov["fecha"], "estado_id": str(mov["estado_id"])} if mov else None
        v["estado"] = "conciliada" if mov else "abonada" if v["op"] else "por_abonar"
        v["abono"] = mov["fecha"] if mov else (v["op"] or {}).get("fecha_deposito", "")
        v["esperado"] = esperado(v["fecha"])
        v["atrasada"] = v["estado"] == "por_abonar" and _mas(v["esperado"], DIAS_GRACIA_OTRAS if v["marca"].lower().startswith(OTRAS_REDES) else DIAS_GRACIA) <= min(_hoy(), hasta)
    filas.sort(key=lambda v: (v["fecha"], v["hora"]), reverse=True)
    cache["ventas_tarjeta"] = filas
    return filas


# ── Reconocer un abono por el grupo completo de ventas ───────────────────────

def _costos(cache: dict) -> tuple[float, float] | None:
    """(menor, mayor) parte de una venta que se ha quedado Niubiz, según sus propios reportes."""
    if "costos_niubiz" not in cache:
        t = [-(o["comision"] + o["igv"]) / o["importe"] for o in cache["lote"].todos("bancos_niubiz_ops")
             if o.get("es_venta") and o.get("importe")]
        cache["costos_niubiz"] = (min(t), max(t)) if t else None
    return cache["costos_niubiz"]


def grupo_de(fecha: str, cache: dict, total: float | None = None, abono: float | None = None) -> list[dict]:
    """Las ventas que forman el depósito de `fecha`: todas las que faltaban depositar de los últimos 1, 2, 3… días, si
    suman exactamente `total` (lo que dice el aviso) o, sin aviso, si `abono` queda dentro de la comisión habitual.
    Las de Amex y Diners no entran: las deposita otra entidad.
    [] si ningún grupo completo cuadra, o si sin aviso cuadra más de uno."""
    pend = [v for v in ventas(cache) if v["estado"] == "por_abonar" and v["fecha"] < fecha
            and not v["marca"].lower().startswith(OTRAS_REDES)]
    costos = _costos(cache) if total is None else None
    if not pend or total is None and not costos:
        return []

    def cuadra(g):
        s = round(sum(v["monto"] for v in g), 2)
        if total is not None:
            return abs(s - total) < 0.005
        return s * (1 - costos[1]) - 0.7 * len(g) <= abono <= s * (1 - costos[0])   # 0,7: costo fijo por venta, con IGV

    grupos = ([v for v in pend if v["fecha"] >= dia] for dia in sorted({v["fecha"] for v in pend}, reverse=True))
    hallados = [g for g in grupos if cuadra(g)]   # cada grupo contiene al anterior: con `total` solo puede cuadrar uno
    return hallados[0] if len(hallados) == 1 else []


def grupo_de_otra_red(fecha: str, abono: float, regla: dict, cache: dict) -> list[dict]:
    """Las ventas de American Express (o Diners) que forman un depósito de Expressnet: todas las de uno o varios días seguidos
    cuyo total, menos la comisión de la regla, es el abono. Son pocas y no traen aviso: [] si cuadra más de una posibilidad."""
    pend = [v for v in ventas(cache) if v["estado"] == "por_abonar" and _mas(fecha, -30) <= v["fecha"] <= fecha
            and v["marca"].lower().startswith(redes_de(regla))]
    dias = sorted({v["fecha"] for v in pend})
    grupos = [[v for v in pend if a <= v["fecha"] <= b] for i, a in enumerate(dias) for b in dias[i:]]
    tope = float(regla.get("comision_max") or 6) / 100
    hallados = [g for g in grupos if 0 < 1 - abono / sum(v["monto"] for v in g) <= tope]
    return hallados[0] if len(hallados) == 1 else []


def para_venta_sin_llave(venta: dict, detalle: list, cache: dict) -> dict | None:
    """Una venta del reporte de Niubiz cuyo ID nadie anotó: el único cobro con tarjeta de ese día y monto que no tiene
    ID, si también es la única venta así del depósito. Solo para proponerlo; lo confirma una persona."""
    def igual(x, monto):
        return x["fecha"] == venta["fecha"] and abs(x[monto] - venta["importe"]) < 0.005
    if sum(1 for d in detalle if igual(d, "importe") and not any(
            v["id_niubiz"] == d.get("id_operacion") for v in ventas(cache))) != 1:
        return None
    c = [v for v in ventas(cache) if v["estado"] == "por_abonar" and not v["id_niubiz"] and v["ligable"] and igual(v, "monto")]
    return c[0]["registro"] if len(c) == 1 else None


# ── Pantalla «Abonos de Niubiz» ──────────────────────────────────────────────

def cuenta(filas_depositos: list[dict], lote: bancos_lote.Lote | None = None) -> dict:
    """Lo que falta que Niubiz deposite, los abonos por conciliar (con sus ventas y listos para un clic) y todas las
    ventas. Pone en cada depósito de la lista quiénes lo forman (`quienes`) y si el reporte contradice lo ligado."""
    from webapp import bancos
    cache: dict = {"lote": lote or bancos_lote.Lote().precargar(*bancos_lote.DE_TARJETAS)}
    todas = ventas(cache)
    por_registro = {v["registro"]["clave"]: v for v in todas}
    por_conciliar, con_banco = [], set()
    for m in db.bancos_movimientos.find({"monto": {"$gt": 0}, "fecha": {"$gte": INICIO},
                                         "conciliacion.estado": {"$ne": "conciliado"}}).sort("fecha", 1):
        if (bancos._regla_de(m) or {}).get("accion") != "neto":
            continue
        aviso = bancos._aviso_de(m, bancos._regla_de(m), cache)
        if aviso:
            con_banco.add(aviso["clave"])
        s = next(iter(bancos.sugerencias(m, cache)), None)
        por_conciliar.append({
            "movimiento_id": str(m["_id"]), "estado_id": str(m["estado_id"]), "fecha": m["fecha"], "abonado": m["monto"],
            "aviso": aviso, "sugerencia": s, "categoria": (s or {}).get("categoria", ""),
            "para_ligar": [{"tipo": v["tipo"], "id": v["id"], "numero": v.get("numero")} for v in (s or {}).get("vinculos", [])],
            "ventas": [por_registro.get(v["clave"]) or {"quien": v["etiqueta"], "monto": abs(v["monto"]), "fecha": v.get("fecha"),
                                                        "concepto": "", "url": v.get("url")} for v in (s or {}).get("vinculos", [])]})
    # Avisos de Niubiz cuyo abono aún no está en los movimientos cargados
    for a in filas_depositos:
        if a["fecha"] >= INICIO and not a.get("movimiento") and a["clave"] not in con_banco:
            g = [] if a.get("detalle") else grupo_de(a["fecha"], cache, total=a["ventas"])
            ids = {d.get("id_operacion") for d in a.get("detalle") or []}
            por_conciliar.append({"movimiento_id": "", "fecha": a["fecha"], "abonado": a["abonado"], "aviso": a, "sugerencia": None,
                                  "ventas": g or [v for v in todas if v["id_niubiz"] and v["id_niubiz"] in ids]})
    for d in por_conciliar:
        for v in d["ventas"]:
            if v.get("estado") == "por_abonar":
                v.update(estado="abonada", abono=d["fecha"], atrasada=False)
    por_mov: dict = {}
    for v in todas:
        if v["movimiento"]:
            por_mov.setdefault(v["movimiento"]["id"], []).append(v)
    por_id = {v["id_niubiz"]: v for v in todas if v["id_niubiz"]}
    for f in filas_depositos:
        ligadas = por_mov.get(f.get("movimiento_id") or "", [])
        f["quienes"] = ligadas
        for d in f.get("detalle") or []:
            d["venta"] = por_id.get(d.get("id_operacion"))
        # El reporte llegó después de conciliar: sus ID deben ser los de las ventas ligadas a ese abono
        f["no_coinciden"] = [d["venta"] for d in f.get("detalle") or [] if f.get("movimiento") and d["venta"] and d["venta"] not in ligadas]
    pend = [v for v in todas if v["estado"] == "por_abonar"]
    costos = _costos(cache)
    total = round(sum(v["monto"] for v in pend), 2)
    return {"ventas_tarjeta": todas, "por_conciliar": por_conciliar, "inicio": INICIO,
            "resumen": {"n": len(pend), "total": total, "atrasadas": sum(1 for v in pend if v["atrasada"]),
                        "neto": round(total * (1 - sum(costos) / 2), 0) if costos else None,
                        "n_conciliadas": sum(1 for v in todas if v["estado"] == "conciliada"),
                        "conciliado": round(sum(v["monto"] for v in todas if v["estado"] == "conciliada"), 2)}}
