"""Control de operaciones del banco repetidas (pedido del usuario, 2027-01-01): una operación = una transferencia.

Al guardar ya se impide lo que con seguridad está mal (dos depósitos o dos pagos con la misma operación, un depósito por más
de lo que entró al banco, conciliar dos veces un registro, cargar dos veces un movimiento). Aquí se revisa todo lo guardado y
se muestra lo que una persona debe mirar. **Solo lee**: no corrige ni decide cuál de los dos está mal.

La misma operación = los mismos últimos 6 dígitos en fechas cercanas (`bancos_bcp.fechas_cercanas`).
"""
import re
from urllib.parse import quote

from config.mongo_client import db
from webapp import bancos_bcp, cruce
from webapp.paralelo import a_la_vez

TOLERANCIA = 0.005


def _dia(f: str) -> str:
    return f"{f[8:10]}/{f[5:7]}/{f[:4]}" if f and len(f) >= 10 else "sin fecha"


def _grupos(filas: list[dict]) -> list[list[dict]]:
    """Las filas con la misma operación en fechas cercanas, solo donde hay más de una."""
    por_op: dict[str, list] = {}
    for f in filas:
        if re.search(r"\d", f["op_n"] or ""):
            por_op.setdefault(f["op_n"], []).append(f)
    out = []
    for lista in por_op.values():
        grupo: list = []
        for f in sorted(lista, key=lambda x: x["fecha"] or ""):
            if grupo and not bancos_bcp.fechas_cercanas(grupo[-1]["fecha"], f["fecha"]):
                out.append(grupo)
                grupo = []
            grupo.append(f)
        out.append(grupo)
    return [g for g in out if len(g) > 1]


def _leer() -> dict:
    return a_la_vez({
        "movs": lambda: list(db.bancos_movimientos.find({}, {"fecha": 1, "monto": 1, "operacion": 1, "descripcion": 1, "claves": 1,
                                                             "cuenta": 1, "estado_id": 1, "conciliacion.estado": 1, "ordenante.operacion": 1})),
        "deps": lambda: list(db.ingresos_depositos.find({"estado": "vigente"})),
        "pagos": lambda: list(db.egresos_pagos.find({"estado": "vigente"})),
        "comps": lambda: list(db.comprobantes.find({}, {"numero": 1, "estado": 1, "anulado_por_nc": 1, "constancias": 1, "fecha_pago": 1,
                                                        "fecha_emision": 1, "monto_total": 1, "monto_acreditado": 1})),
        "ordenes": lambda: list(db.web_ordenes.find({"estado": {"$in": ["en_revision", "observada", "confirmada"]}, "operacion": {"$nin": [None, ""]}},
                                                    {"codigo": 1, "nombre": 1, "operacion": 1, "fecha_pago": 1, "monto": 1, "estado": 1,
                                                     "comprobante_id": 1, "pasarela": 1})),
        "cobros": lambda: list(db.payments.find({"$or": [{k: {"$nin": [None, ""]}} for k in
                                                         ("operacion", "cuotas.operacion", "pagos_parciales.operacion")]},
                                                {"member_id": 1, "periodo": 1, "operacion": 1, "fecha_pago": 1, "comprobante_id": 1,
                                                 "cuotas": 1, "pagos_parciales": 1}))})


def revisar() -> dict:
    """{"hallazgos": [{titulo, detalle, fecha, enlace, donde}], "revisado": {movimientos, depositos, pagos, constancias}}"""
    d = _leer()
    norm, hallazgos = bancos_bcp.normal_operacion, []
    abonos: dict[str, list] = {}
    cargos: dict[str, list] = {}
    for m in d["movs"]:
        for op in cruce.operaciones_de(m):
            (abonos if m["monto"] > 0 else cargos).setdefault(op, []).append(m)

    def del_banco(indice, op_n, fecha):
        """El movimiento de esa operación por esas fechas, solo si es uno."""
        cerca = [m for m in indice.get(op_n, []) if bancos_bcp.fechas_cercanas(m["fecha"], fecha)]
        return cerca[0] if len(cerca) == 1 else None

    def agregar(titulo, detalle, fecha, enlace, donde):
        hallazgos.append({"titulo": titulo, "detalle": detalle, "fecha": fecha or "", "enlace": enlace, "donde": donde})

    # 1. El mismo movimiento dos veces en el banco
    filas = [{"op_n": norm(m.get("operacion")), "fecha": m["fecha"], "m": m} for m in d["movs"]]
    for g in _grupos([f for f in filas if len(f["op_n"]) >= 5]):   # un número corto se repite entre operaciones distintas
        for i, f in enumerate(g):
            igual = next((x for x in g[:i] if x["m"]["cuenta"] == f["m"]["cuenta"] and abs(x["m"]["monto"] - f["m"]["monto"]) < TOLERANCIA
                          and abs(cruce._distancia(x["fecha"], f["fecha"]) or 0) <= 5), None)
            if igual:
                agregar(f"La operación {f['m']['operacion']} está dos veces en el banco",
                        f"{_dia(igual['fecha'])} y {_dia(f['fecha'])}, S/ {abs(f['m']['monto']):,.2f}: {f['m'].get('descripcion') or ''}",
                        f["fecha"], f"/bancos/{f['m']['estado_id']}", "Bancos")

    # 2. Dos depósitos (o dos pagos de egresos) con la misma operación, y cada uno frente a su movimiento del banco
    numero = {str(c["_id"]): c for c in d["comps"]}

    def nombres(dep):
        return ", ".join(dict.fromkeys((numero.get(p["comprobante_id"]) or p).get("numero") or "?" for p in dep.get("partes") or []))

    for docs, tipo, indice, que, donde, url in (
            (d["deps"], "deposito", abonos, "depósito", "Comprobantes", "/comprobantes?search="),
            (d["pagos"], "pago_egreso", cargos, "pago", "Egresos", "/egresos?vista=todos&buscar=")):
        for g in _grupos([{"op_n": x.get("operacion_n"), "fecha": x.get("fecha"), "x": x} for x in docs]):
            x = g[-1]["x"]
            agregar(f"La operación {x['operacion']} está en {len(g)} {que}s", " y ".join(f"N.º {f['x']['numero']} del {_dia(f['fecha'])}" for f in g),
                    x["fecha"], url + quote(str(x["operacion"])), donde)
        for x in docs:
            m = del_banco(indice, x.get("operacion_n"), x.get("fecha"))
            if not m or f"{tipo}:{x['_id']}" in (m.get("claves") or []):
                continue
            total = float(x.get("abono") or 0) if tipo == "deposito" else float(x.get("total") or 0) + float(x.get("comision") or 0)
            quien = nombres(x) if tipo == "deposito" else x.get("beneficiario") or ""
            if (m.get("conciliacion") or {}).get("estado") == "conciliado":
                agregar(f"La operación {x['operacion']} ya está ligada a otra cosa en Bancos",
                        f"El {que} N.º {x['numero']} ({quien}) usa esa operación, pero el movimiento del {_dia(m['fecha'])} se concilió con otro registro.",
                        m["fecha"], f"/bancos/{m['estado_id']}", "Bancos")
            elif total - abs(m["monto"]) >= TOLERANCIA:
                agregar(f"La operación {x['operacion']} suma más que el banco",
                        f"El {que} N.º {x['numero']} ({quien}) suma S/ {total:,.2f} y el banco muestra S/ {abs(m['monto']):,.2f}.",
                        m["fecha"], url + quote(str(x["operacion"])), donde)

    # 3. Una operación anotada en varios comprobantes, pagos web o cobros: está bien si un solo depósito los pagó todos
    vigentes = [c for c in d["comps"] if c.get("estado") != "anulado" and not c.get("anulado_por_nc")]
    constancias = [{"op_n": k["operacion_n"], "op": k["operacion"], "fecha": k.get("fecha") or c.get("fecha_pago") or c.get("fecha_emision") or "",
                    "monto": float(k.get("monto") or 0), "texto": c.get("numero") or "un borrador", "id": str(c["_id"]),
                    "enlace": "/comprobantes?search=" + quote(str(k["operacion"])), "donde": "Comprobantes"}
                   for c in vigentes for k in c.get("constancias") or [] if k.get("operacion_n")]
    web = [{"op_n": norm(o["operacion"]), "op": o["operacion"], "fecha": o.get("fecha_pago") or "", "monto": float(o.get("monto") or 0),
            "texto": f"{o.get('codigo') or 'pago web'} de {o.get('nombre') or 'sin nombre'}", "id": str(o.get("comprobante_id") or ""),
            "enlace": "/sitio/pagos?vista=todos", "donde": "Pagos web", "por_ver": o["estado"] != "confirmada"}
           for o in d["ordenes"] if not (o.get("pasarela") or {}).get("transaccion")]
    cobros = []
    for p in d["cobros"]:
        partes = [p] if p.get("operacion") else []
        partes += [x for k in ("cuotas", "pagos_parciales") for x in p.get(k) or [] if x.get("operacion")]
        cobros += [{"op_n": norm(x["operacion"]), "op": x["operacion"], "fecha": x.get("fecha_pago") or "", "monto": float(x.get("monto") or 0),
                    "texto": f"{p.get('member_id')} ({p.get('periodo')})", "id": "", "enlace": f"/billing?search={quote(str(p.get('member_id') or ''))}",
                    "donde": "Cobranzas"} for x in partes if not x.get("comprobante_id")]   # con comprobante, manda su depósito
    for grupo in (constancias, web, cobros):
        for g in _grupos(grupo):
            m = del_banco(abonos, g[0]["op_n"], g[-1]["fecha"])
            suma = round(sum(f["monto"] for f in g), 2)
            if m and all(f["monto"] for f in g) and suma - m["monto"] < TOLERANCIA:
                continue   # un solo abono los cubre a todos
            agregar(f"La operación {g[-1]['op']} está anotada en {len(g)} registros", ", ".join(f["texto"] for f in g)
                    + (f". Suman S/ {suma:,.2f} y el banco muestra S/ {m['monto']:,.2f}." if m and suma
                       else ". Está bien si un solo depósito los pagó; si no, es la misma constancia usada dos veces."),
                    g[-1]["fecha"], g[-1]["enlace"], g[-1]["donde"])
    for f in constancias + [o for o in web if o["por_ver"]]:
        for x in d["deps"]:
            if (x.get("operacion_n") == f["op_n"] and bancos_bcp.fechas_cercanas(x["fecha"], f["fecha"])
                    and not any(p["comprobante_id"] == f["id"] for p in x.get("partes") or [])):
                agregar(f"La operación {f['op']} ya pagó otro comprobante", f"La anota {f['texto']}, pero es el depósito N.º {x['numero']} de {nombres(x)}.",
                        f["fecha"], f["enlace"], f["donde"])

    # 4. Un comprobante depositado por más de lo que vale
    suma: dict[str, float] = {}
    for x in d["deps"]:
        for p in x.get("partes") or []:
            suma[p["comprobante_id"]] = suma.get(p["comprobante_id"], 0.0) + float(p["monto"])
    for cid, total in suma.items():
        c = numero.get(cid)
        vale = float((c or {}).get("monto_total") or 0) - float((c or {}).get("monto_acreditado") or 0)
        if c and total - vale >= TOLERANCIA:
            agregar(f"{c.get('numero')} tiene depósitos por más de lo que vale", f"Depositado S/ {total:,.2f}; vale S/ {vale:,.2f}.",
                    c.get("fecha_pago") or c.get("fecha_emision"), f"/comprobantes?search={quote(str(c.get('numero') or ''))}", "Comprobantes")
    return {"hallazgos": sorted(hallazgos, key=lambda h: h["fecha"], reverse=True),
            "revisado": {"movimientos": len(d["movs"]), "depositos": len(d["deps"]), "pagos": len(d["pagos"]), "constancias": len(constancias)}}
