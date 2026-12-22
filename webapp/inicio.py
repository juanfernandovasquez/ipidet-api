"""Inicio del panel: resumen para la dirección y el equipo (caja, cobranza, gasto, crecimiento y pendientes).

Todo sale de la base (R10) y se calcula en pocas consultas: Atlas tarda ~0,2 s por consulta, así que se guarda
2 minutos en memoria. La plantilla muestra cada bloque solo con el permiso de su sección (`ve`): aquí se calcula
todo una vez para todos.
"""
from __future__ import annotations

import math
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from config import catalogos
from webapp import db as pdb

_cache: dict = {}
_candado = threading.Lock()
_FRESCO_SEG = 120
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "setiembre", "octubre",
          "noviembre", "diciembre"]
_FUERA_DE_COBRO = ("exonerado", "no_aplica", "retirar")


def _hoy() -> date:
    return datetime.now(timezone(timedelta(hours=-5))).date()


def _meses_atras(hoy: date, n: int) -> list[str]:
    """Los últimos `n` meses «AAAA-MM», del más antiguo al actual."""
    y, m = hoy.year, hoy.month
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


def _seguro(fn, defecto):
    """Un bloque que falla no tumba el Inicio: queda vacío y el error va al registro."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        print(f"[inicio] {getattr(fn, '__name__', 'bloque')} falló: {e}")
        return defecto


def calcular(fresco: bool = False) -> dict:
    """Datos del Inicio. Si los guardados tienen más de 2 minutos, se devuelven igual y se recalculan en segundo
    plano: así nadie espera los ~20 conteos (solo la primera visita tras reiniciar el servidor)."""
    if not fresco and "datos" in _cache:
        if _cache["t"] < time.monotonic() - _FRESCO_SEG and _candado.acquire(blocking=False):
            def _refrescar():
                try:
                    _calcular()
                finally:
                    _candado.release()
            threading.Thread(target=_refrescar, daemon=True).start()
        return _cache["datos"]
    return _calcular()


def _calcular() -> dict:
    hoy = _hoy()
    meses = _meses_atras(hoy, 6)
    datos = {"hoy": hoy.isoformat(), "fecha_larga": _fecha_larga(hoy)}
    datos["cobranza"] = _seguro(_cobranza, {})
    datos["dinero"] = _seguro(lambda: _dinero(hoy, meses), {})
    datos["banco"] = _seguro(lambda: _banco(hoy), {})
    gasto_mes = (datos["dinero"].get("gasto_promedio") or 0)
    if datos["banco"].get("saldo") is not None and gasto_mes:
        datos["banco"]["cobertura"] = round(datos["banco"]["saldo"] / gasto_mes, 1)
    datos["fracc"] = _seguro(lambda: pdb.get_fraccionamientos_agrupados(per_page=1)[2], {})
    datos["credito"] = _seguro(_credito, {})
    datos["admision"] = _seguro(_admision, {})
    datos["eventos"] = _seguro(lambda: _eventos(hoy), {})
    datos["socios"] = _seguro(lambda: _socios(hoy), {})
    datos["fechas"] = _seguro(lambda: _fechas(hoy), [])
    datos["agente"] = _seguro(_agente, {})
    datos["pendientes_op"] = _seguro(_pendientes_operacion, {})
    _cache.update(t=time.monotonic(), datos=datos)
    return datos


def _fecha_larga(d: date) -> str:
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    return f"{dias[d.weekday()].capitalize()} {d.day} de {_MESES[d.month - 1]} de {d.year}"


# ── Cobranza del período de trabajo ───────────────────────────────────────────

def _cobranza() -> dict:
    periodo = catalogos.get_periodo_actual()
    anterior = str(int(periodo) - 1) if periodo.isdigit() else ""
    por_estado: dict = defaultdict(int)
    por_estado_ant: dict = defaultdict(int)
    esperado = cobrado = 0.0
    con_fecha = con_comprobante = pagados = 0
    cache: dict = {}
    campos = {"periodo": 1, "estado": 1, "producto_id": 1, "descuento": 1, "monto_total": 1, "member_id": 1,
              "cuotas.monto": 1, "cuotas.estado": 1, "pagos_parciales.monto": 1, "fecha_pago": 1,
              "comprobante_emitido": 1, "comprobante_id": 1}
    for p in pdb.payments_col.find({"periodo": {"$in": [periodo, anterior]}}, campos):
        est = p.get("estado") or ""
        if p.get("periodo") == anterior:
            por_estado_ant[est] += 1
            continue
        por_estado[est] += 1
        if est in _FUERA_DE_COBRO:
            continue
        monto = pdb.monto_a_cobrar(p, cache)
        esperado += monto
        if est == "pagado":
            cobrado += monto
            pagados += 1
            con_fecha += bool(p.get("fecha_pago"))
            con_comprobante += bool(p.get("comprobante_emitido") or p.get("comprobante_id"))
        elif est == "fraccionamiento":
            cobrado += sum(pdb._sf(c.get("monto")) for c in p.get("cuotas") or [] if c.get("estado") == "pagado")
        elif est == "parcial":
            cobrado += sum(pdb._sf(c.get("monto")) for c in p.get("pagos_parciales") or [])
    cobrables = sum(n for e, n in por_estado.items() if e not in _FUERA_DE_COBRO)
    cobrables_ant = sum(n for e, n in por_estado_ant.items() if e not in _FUERA_DE_COBRO)
    avance = round(pagados * 100 / cobrables) if cobrables else 0
    avance_ant = round(por_estado_ant.get("pagado", 0) * 100 / cobrables_ant) if cobrables_ant else None
    faltan = None
    if avance_ant is not None and cobrables:
        faltan = max(0, math.ceil(avance_ant / 100 * cobrables) - pagados)
    segmentos = []
    for clave, color in (("pagado", "#33703b"), ("fraccionamiento", "#c79a3e"), ("parcial", "#6d9dd6"),
                         ("debe", "#c8503f")):
        n = por_estado.get(clave, 0)
        if n:
            segmentos.append({"clave": clave, "n": n, "color": color,
                              "pct": round(n * 100 / cobrables, 2) if cobrables else 0})
    return {
        "periodo": periodo, "anterior": anterior, "por_estado": dict(por_estado),
        "cobrables": cobrables, "pagados": pagados, "avance": avance, "avance_ant": avance_ant, "faltan": faltan,
        "esperado": round(esperado, 2), "cobrado": round(cobrado, 2), "por_cobrar": round(max(0.0, esperado - cobrado), 2),
        "pct_monto": round(cobrado * 100 / esperado) if esperado else 0,
        "con_deuda": cobrables - pagados,
        "fuera": sum(por_estado.get(e, 0) for e in _FUERA_DE_COBRO),
        "segmentos": segmentos,
        "con_fecha": con_fecha, "con_comprobante": con_comprobante, "sin_comprobante": pagados - con_comprobante,
    }


# ── Ingresos, egresos y gasto por categoría ───────────────────────────────────

def _dinero(hoy: date, meses: list[str]) -> dict:
    from webapp import egresos as eg
    desde = meses[0]
    ingresos: dict = defaultdict(float)
    cache: dict = {}
    campos = {"estado": 1, "fecha_pago": 1, "producto_id": 1, "descuento": 1, "monto_total": 1, "periodo": 1,
              "member_id": 1, "cuotas.monto": 1, "cuotas.estado": 1, "cuotas.fecha_pago": 1,
              "pagos_parciales.monto": 1, "pagos_parciales.fecha_pago": 1}
    q = {"$or": [{"fecha_pago": {"$gte": desde}}, {"cuotas.fecha_pago": {"$gte": desde}},
                 {"pagos_parciales.fecha_pago": {"$gte": desde}}]}
    for p in pdb.payments_col.find(q, campos):
        if p.get("estado") == "pagado" and (p.get("fecha_pago") or "")[:7] >= desde:
            ingresos[p["fecha_pago"][:7]] += pdb.monto_a_cobrar(p, cache)
        elif p.get("estado") != "pagado":
            for c in p.get("cuotas") or []:
                if c.get("estado") == "pagado" and (c.get("fecha_pago") or "")[:7] >= desde:
                    ingresos[c["fecha_pago"][:7]] += pdb._sf(c.get("monto"))
        for c in p.get("pagos_parciales") or []:
            if (c.get("fecha_pago") or "")[:7] >= desde:
                ingresos[c["fecha_pago"][:7]] += pdb._sf(c.get("monto"))

    anio = str(hoy.year)
    egresos: dict = defaultdict(float)
    categorias: dict = defaultdict(float)
    total_anio = 0.0
    for e in eg.egresos_col.find({"estado": {"$ne": "anulado"}},
                                 {"monto": 1, "fecha_pago": 1, "fecha_documento": 1, "categoria": 1}):
        f = (e.get("fecha_pago") or e.get("fecha_documento") or "")[:7]
        monto = pdb._sf(e.get("monto"))
        if f >= desde:
            egresos[f] += monto
        if f.startswith(anio):
            categorias[e.get("categoria") or "Sin categoría"] += monto
            total_anio += monto

    hoy_mes = hoy.strftime("%Y-%m")
    tope = max([ingresos.get(m, 0) for m in meses] + [egresos.get(m, 0) for m in meses] + [1])
    paso = _paso_eje(tope)
    maximo = paso * math.ceil(tope / paso)
    filas = []
    for m in meses:
        i, e = round(ingresos.get(m, 0)), round(egresos.get(m, 0))
        nombre = _MESES[int(m[5:]) - 1].capitalize() + (f" (al {hoy.day})" if m == hoy_mes else "")
        filas.append({"mes": m, "nombre": nombre, "corto": _MESES[int(m[5:]) - 1][:3].capitalize(),
                      "ing": i, "eg": e, "h_ing": round(i * 100 / maximo, 1), "h_eg": round(e * 100 / maximo, 1)})
    eje = [{"v": v, "pct": round(v * 100 / maximo, 1),
            "t": "0" if v == 0 else (f"{v // 1000:,}k" if v >= 1000 else str(v))}
           for v in range(0, int(maximo) + 1, int(paso))]
    # Gasto promedio de los meses cerrados (sin el actual, que va a medias).
    cerrados = [egresos.get(m, 0) for m in meses[:-1] if egresos.get(m, 0)]
    gasto_promedio = round(sum(cerrados) / len(cerrados)) if cerrados else 0

    top = sorted(categorias.items(), key=lambda x: -x[1])
    principales, resto = top[:6], sum(v for _, v in top[6:])
    if resto:
        principales.append(("Otros", resto))
    mayor = principales[0][1] if principales else 1
    cats = [{"nombre": n, "monto": round(v), "pct": round(v * 100 / total_anio) if total_anio else 0,
             "w": round(v * 100 / mayor, 1)} for n, v in principales]
    return {"meses": filas, "eje": eje, "gasto_promedio": gasto_promedio, "anio": anio,
            "gasto_anio": round(total_anio), "categorias": cats,
            "categoria_mayor": cats[0] if cats else None}


def _paso_eje(tope: float) -> int:
    for paso in (500, 1000, 2000, 2500, 5000, 10000, 20000, 25000, 50000, 100000):
        if tope / paso <= 5:
            return paso
    return 250000


# ── Banco ─────────────────────────────────────────────────────────────────────

def _banco(hoy: date) -> dict:
    from webapp import bancos as bc
    estados = list(bc.estados_col.find({}, {"periodo": 1, "previo": 1, "resumen": 1, "hasta": 1, "cuenta": 1})
                   .sort([("periodo", -1), ("hasta", -1)]).limit(2))
    if not estados:
        return {}
    ult = estados[0]
    saldo = round(pdb._sf((ult.get("resumen") or {}).get("saldo_final")), 2)
    out = {"saldo": saldo, "periodo": ult.get("periodo") or "", "previo": bool(ult.get("previo")),
           "hasta": ult.get("hasta") or "", "id": str(ult["_id"])}
    if len(estados) > 1:
        ant = estados[1]
        out["saldo_ant"] = round(pdb._sf((ant.get("resumen") or {}).get("saldo_final")), 2)
        out["variacion"] = round(saldo - out["saldo_ant"], 2)
        p = ant.get("periodo") or ""
        out["mes_ant"] = _MESES[int(p[5:7]) - 1] if len(p) >= 7 and p[5:7].isdigit() else ""
    out["sin_conciliar"] = bc.movimientos_col.count_documents({"conciliacion.estado": {"$ne": "conciliado"},
                                                               "no_en_estado": {"$ne": True}})
    return out


# ── Crédito a empresas ─────────────────────────────────────────────────────────

def _credito() -> dict:
    s = pdb.get_comprobante_stats()
    return {k: s.get(k, 0) for k in ("credito_pendiente", "credito_vencido", "credito_cobrado",
                                     "credito_n_pendientes", "credito_n_vencidos")}


# ── Admisión ──────────────────────────────────────────────────────────────────

def _admision() -> dict:
    from webapp import convocatorias
    por_etapa = {d["_id"]: d["n"] for d in pdb.postulantes_col.aggregate([
        {"$match": {"etapa": {"$in": list(catalogos.ETAPAS_POSTULANTE_ABIERTAS)}}},
        {"$group": {"_id": "$etapa", "n": {"$sum": 1}}}])}
    contactos = pdb.publico_col.count_documents({"es_socio": {"$ne": True}, "estado": {"$ne": "inactivo"}})
    abiertas = sum(por_etapa.values())
    con_docs = sum(por_etapa.get(e, 0) for e in ("documentos", "evaluacion", "aprobado"))
    en_eval = sum(por_etapa.get(e, 0) for e in ("evaluacion", "aprobado"))

    def _pct(a, b):
        return round(a * 100 / b, 1) if b else 0
    pasos = [
        {"nombre": "Contactos que no son socios", "n": contactos, "w": 100, "nota": ""},
        {"nombre": "Postulan", "n": abiertas, "w": _pct(abiertas, contactos),
         "nota": f"{_pct(abiertas, contactos)}% de los contactos"},
        {"nombre": "Enviaron documentos", "n": con_docs, "w": _pct(con_docs, contactos),
         "nota": f"{round(_pct(con_docs, abiertas))}% de quienes postulan · {por_etapa.get('consulta', 0)} siguen en consulta"},
        {"nombre": "En evaluación o aprobados", "n": en_eval, "w": _pct(en_eval, contactos),
         "nota": f"{round(_pct(en_eval, con_docs))}% de quienes enviaron documentos"},
    ]
    conv = convocatorias.actual(solo_publicadas=False)
    return {"pasos": pasos, "por_etapa": por_etapa, "en_eval": en_eval,
            "aprobados": por_etapa.get("aprobado", 0), "convocatoria": (conv or {}).get("nombre", "")}


# ── Eventos del año ───────────────────────────────────────────────────────────

def _eventos(hoy: date) -> dict:
    anio = str(hoy.year)
    st = pdb.estadisticas_eventos(anio=anio)
    por_mes = st.get("por_periodo") or {}
    valores = [int(por_mes.get(f"{anio}-{m:02d}", 0) or 0) for m in range(1, 13)]
    tope = max(valores + [1])
    barras = [{"letra": _MESES[i][0].upper(), "n": n, "h": round(n * 100 / tope),
               "t": f"{_MESES[i]}: {n} evento(s)"} for i, n in enumerate(valores)]
    tipos = sorted((st.get("por_tipo") or {}).items(), key=lambda x: -x[1])
    tipo_principal = tipos[0] if tipos and tipos[0][0] not in ("Sin tipo", "") else None
    proximos = pdb.eventos_col.count_documents({"fecha": {"$gte": hoy.isoformat()}, "estado": {"$ne": "cancelado"}})
    return {"anio": anio, "total": st.get("total", 0), "inscritos": st.get("inscritos", 0),
            "asistentes": st.get("asistentes", 0), "tasa": st.get("tasa"), "nuevos": st.get("nuevos", 0),
            "socios_asistentes": st.get("socios_asistentes", 0), "barras": barras,
            "tipo_principal": tipo_principal, "proximos": proximos}


# ── Socios ────────────────────────────────────────────────────────────────────

def _socios(hoy: date) -> dict:
    activos = list(pdb.members_col.find({"estado": "activo"}, {"ubicacion": 1, "fecha_ingreso": 1}))
    sedes: dict = defaultdict(int)
    for m in activos:
        sedes[pdb.sede_de(m.get("ubicacion")) or "Sin ubicación"] += 1
    total = len(activos)
    nombres = {"Lima": "Lima", "Provincia": "Otras regiones del Perú", "Extranjero": "Extranjero",
               "Sin ubicación": "Sin ubicación en la ficha"}
    regiones = [{"nombre": nombres[k], "n": sedes[k], "pct": round(sedes[k] * 100 / total) if total else 0}
                for k in ("Lima", "Provincia", "Extranjero", "Sin ubicación") if sedes.get(k)]
    anios = [str(hoy.year - i) for i in range(3, -1, -1)]
    altas = {a: 0 for a in anios}
    for d in pdb.members_col.aggregate([
            {"$match": {"fecha_ingreso": {"$type": "date"}}},
            {"$group": {"_id": {"$year": "$fecha_ingreso"}, "n": {"$sum": 1}}}]):
        if str(d["_id"]) in altas:
            altas[str(d["_id"])] = d["n"]
    return {"activos": total, "total": pdb.members_col.count_documents({}), "regiones": regiones,
            "altas": [{"anio": a, "n": altas[a]} for a in anios]}


# ── Próximas fechas ───────────────────────────────────────────────────────────

def _fechas(hoy: date) -> list[dict]:
    from webapp import convocatorias
    hoy_s = hoy.isoformat()
    salida = []
    conv = convocatorias.actual(solo_publicadas=False)
    for h in (conv or {}).get("hitos") or []:
        fin = h.get("hasta") or h.get("desde") or ""
        if fin >= hoy_s:
            cuando = h.get("desde") if (h.get("desde") or "") >= hoy_s else fin
            salida.append({"fecha": cuando, "texto": f"{h.get('nombre') or h.get('tipo', '').capitalize()} · {conv.get('nombre', '')}",
                           "url": "/postulantes/convocatorias", "seccion": "postulantes"})
    for ev in pdb.eventos_col.find({"fecha": {"$gte": hoy_s}, "estado": {"$ne": "cancelado"}},
                                   {"titulo": 1, "fecha": 1}).sort("fecha", 1).limit(4):
        salida.append({"fecha": ev.get("fecha", ""), "texto": ev.get("titulo", ""), "url": f"/eventos/{ev['_id']}", "seccion": "eventos"})
    salida.sort(key=lambda x: x["fecha"])
    for s in salida:
        f = s["fecha"]
        s["dia"], s["mes"] = (f[8:10], _MESES[int(f[5:7]) - 1][:3]) if len(f) >= 10 else ("", "")
    return salida[:5]


# ── Agente de correos ─────────────────────────────────────────────────────────

def _agente() -> dict:
    from webapp import agente_db
    filas = list(agente_db.correos_col.aggregate([{"$group": {
        "_id": "$estado", "n": {"$sum": 1}, "costo": {"$sum": {"$ifNull": ["$uso.costo_usd", 0]}}}}]))
    por = {f["_id"]: f["n"] for f in filas}
    return {"leidos": sum(por.values()), "filtrados": por.get("ignorado", 0),
            "respondidos": sum(por.get(e, 0) for e in ("enviado", "enviado_auto", "respondido_gmail")),
            "automaticos": por.get("enviado_auto", 0),
            "faqs": pdb.faqs_col.count_documents({"active": True}),
            "costo": round(sum(pdb._sf(f.get("costo")) for f in filas), 2)}


# ── Pendientes del equipo ─────────────────────────────────────────────────────

def _pendientes_operacion() -> dict:
    from webapp import egresos as eg
    from webapp.sitio import ordenes
    return {
        "egresos_por_pagar": eg.egresos_col.count_documents({"estado": {"$in": eg.pagables()}}),
        "pagos_web": ordenes.ordenes_col.count_documents({"activa": True, "estado": "en_revision"}),
        "pendientes_alta": pdb.pendientes_col.count_documents({"prioridad": "alta", "estado": {"$ne": "resuelto"}}),
    }
