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
from webapp.paralelo import a_la_vez

_cache: dict = {}
_candado = threading.Lock()
_FRESCO_SEG = 120
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "setiembre", "octubre",
          "noviembre", "diciembre"]
_FUERA_DE_COBRO = ("exonerado", "no_aplica", "retirar")


def _hoy() -> date:
    return datetime.now(timezone(timedelta(hours=-5))).date()


def _seguro(fn, defecto, nombre="bloque"):
    """Un bloque que falla no tumba el Inicio: queda vacío y el error va al registro."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        print(f"[inicio] {nombre} falló: {e}")
        return defecto


def calcular(fresco: bool = False, anio: str = "") -> dict:
    """Datos del Inicio en el año elegido (sin elegir, el período de trabajo). Si los guardados tienen más de 2 minutos, se
    devuelven igual y se recalculan en segundo plano: así nadie espera los ~20 conteos (solo la primera visita tras reiniciar el servidor)."""
    anio = catalogos.periodo_valido(anio)
    guardado = _cache.get(anio)
    if not fresco and guardado:
        if guardado["t"] < time.monotonic() - _FRESCO_SEG and _candado.acquire(blocking=False):
            def _refrescar():
                try:
                    _calcular(anio)
                finally:
                    _candado.release()
            threading.Thread(target=_refrescar, daemon=True).start()
        return guardado["datos"]
    return _calcular(anio)


def _calcular(anio: str) -> dict:
    """Caja, cobranza, dinero, fraccionamientos, admisión, eventos e incorporaciones son del año elegido. Público, el total
    de socios, el crédito a empresas y las próximas fechas son siempre los de hoy."""
    hoy, en_curso = _hoy(), anio == catalogos.get_periodo_actual()
    datos = {"hoy": hoy.isoformat(), "fecha_larga": _fecha_larga(hoy), "anio": anio, "en_curso": en_curso,
             "anios": sorted({*catalogos.get_periodos_cobranza(), anio})}
    bloques = {
        "cobranza": (lambda: _cobranza(anio), {}), "dinero": (lambda: _dinero("" if en_curso else anio), {}),
        "banco": (lambda: _banco("" if en_curso else anio), {}),
        "fracc": (lambda: pdb.get_fraccionamientos_agrupados(periodo="" if en_curso else anio, per_page=1)[2], {}),
        "credito": (_credito, {}), "publico": (_publico, {}), "convocatoria": (lambda: _convocatoria(hoy, "" if en_curso else anio), {}),
        "eventos": (lambda: _eventos(hoy, anio), {}), "socios": (lambda: _socios(hoy, anio), {}), "fechas": (lambda: _fechas(hoy), [])}
    datos |= a_la_vez({k: (lambda k=k, fn=fn, defecto=defecto: _seguro(fn, defecto, k)) for k, (fn, defecto) in bloques.items()})
    gasto_mes = (datos["dinero"].get("gasto_promedio") or 0)
    if en_curso and datos["banco"].get("saldo") is not None and gasto_mes:
        datos["banco"]["cobertura"] = round(datos["banco"]["saldo"] / gasto_mes, 1)
    _cache[anio] = {"t": time.monotonic(), "datos": datos}
    return datos


def _fecha_larga(d: date) -> str:
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    return f"{dias[d.weekday()].capitalize()} {d.day} de {_MESES[d.month - 1]} de {d.year}"


# ── Cobranza del año elegido ──────────────────────────────────────────────────

def _cobranza(periodo: str) -> dict:
    anterior = str(int(periodo) - 1) if periodo.isdigit() else ""
    por_estado: dict = defaultdict(int)
    por_estado_ant: dict = defaultdict(int)
    esperado = cobrado = 0.0
    con_fecha = con_comprobante = pagados = 0
    cache: dict = {}
    con_cobro: set = set()
    campos = {"periodo": 1, "estado": 1, "producto_id": 1, "descuento": 1, "monto_total": 1, "member_id": 1,
              "cuotas.monto": 1, "cuotas.estado": 1, "pagos_parciales.monto": 1, "fecha_pago": 1,
              "comprobante_emitido": 1, "comprobante_id": 1}
    for p in pdb.payments_col.find({"periodo": {"$in": [periodo, anterior]}}, campos):
        est = p.get("estado") or ""
        if p.get("periodo") == anterior:
            por_estado_ant[est] += 1
            continue
        por_estado[est] += 1
        con_cobro.add(p.get("member_id"))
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
    # Socios activos a los que aún no se les crea la cuota de ese año: sin esto, 8 de 8 pagados parecía «100 % al día».
    sin_cobro = sum(1 for m in pdb.members_col.find({"estado": "activo"}, {"member_id": 1, "cuota_desde": 1})
                    if m["member_id"] not in con_cobro and not pdb.primera_cuota_posterior(m, periodo))
    if sin_cobro > cobrables:      # casi nadie tiene su cuota creada: compararse con el año anterior no dice nada
        faltan = avance_ant = None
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
        "con_deuda": cobrables - pagados, "sin_cobro": sin_cobro,
        "fuera": sum(por_estado.get(e, 0) for e in _FUERA_DE_COBRO),
        "segmentos": segmentos,
        "con_fecha": con_fecha, "con_comprobante": con_comprobante, "sin_comprobante": pagados - con_comprobante,
    }


# ── Ingresos y egresos: de los estados de cuenta cargados en Bancos ──────────

def _dinero(anio: str = "") -> dict:
    """Abonos y cargos por mes según los estados de cuenta (y movimientos descargados) que se suben a Bancos, y en
    qué se fue lo que salió según la conciliación de cada cargo: egresos ligados (su categoría), gastos del banco
    (la categoría de la conciliación) o «Por conciliar». Los totales salen solo del banco. Sin `anio`, los 12 últimos meses."""
    from webapp import bancos as bc
    from webapp import egresos as eg
    movs = list(bc.movimientos_col.find({"no_en_estado": {"$ne": True}, **({"fecha": {"$regex": f"^{anio}-"}} if anio else {})},
                                        {"fecha": 1, "monto": 1, "conciliacion": 1, "previo": 1}))
    if not movs:
        return {}
    abonos: dict = defaultdict(float)
    cargos: dict = defaultdict(float)
    previo: dict = defaultdict(bool)
    hasta: dict = defaultdict(str)
    for m in movs:
        mes, monto = (m.get("fecha") or "")[:7], pdb._sf(m.get("monto"))
        if len(mes) != 7:
            continue
        if monto > 0:
            abonos[mes] += monto
        else:
            cargos[mes] += -monto
        previo[mes] = previo[mes] or bool(m.get("previo"))
        hasta[mes] = max(hasta[mes], m.get("fecha") or "")
    meses = sorted(set(abonos) | set(cargos))[-12:]

    # En qué se fue: cada cargo repartido según lo que tiene ligado.
    cargos_mov = [m for m in movs if pdb._sf(m.get("monto")) < 0 and (m.get("fecha") or "")[:7] in meses]
    ids_egreso, ids_pago = set(), set()
    for m in cargos_mov:
        for v in (m.get("conciliacion") or {}).get("vinculos") or []:
            if v.get("tipo") == "egreso":
                ids_egreso.add(v.get("id"))
            elif v.get("tipo") == "pago_egreso":
                ids_pago.add(v.get("id"))
    oids = [o for o in (eg._oid(x) for x in ids_egreso) if o]
    egresos = {str(e["_id"]): e for e in eg.egresos_col.find({"_id": {"$in": oids}},
                                                              {"categoria": 1, "monto": 1, "retencion": 1})}
    por_pago: dict = defaultdict(list)
    for e in eg.egresos_col.find({"pago_id": {"$in": list(ids_pago)}, "estado": {"$ne": "anulado"}},
                                 {"categoria": 1, "monto": 1, "retencion": 1, "pago_id": 1}):
        por_pago[e["pago_id"]].append(e)
    categorias: dict = defaultdict(float)
    for m in cargos_mov:
        total = -pdb._sf(m.get("monto"))
        conc = m.get("conciliacion") or {}
        if conc.get("estado") != "conciliado":
            categorias["Por conciliar"] += total
            continue
        asignado = 0.0
        for v in conc.get("vinculos") or []:
            monto_v = abs(pdb._sf(v.get("monto")))
            if v.get("tipo") == "egreso":
                lista = [egresos[v["id"]]] if v.get("id") in egresos else []
            elif v.get("tipo") == "pago_egreso":
                lista = por_pago.get(v.get("id"), [])
            else:
                lista = []
            base = sum(eg.a_pagar(e) for e in lista)
            if lista and base:
                for e in lista:
                    categorias[e.get("categoria") or "Sin categoría"] += monto_v * eg.a_pagar(e) / base
            else:
                categorias["Otros"] += monto_v
            asignado += monto_v
        if total - asignado > 0.005:
            categorias[conc.get("categoria") or "Otros"] += total - asignado

    tope = max([abonos.get(m, 0) for m in meses] + [cargos.get(m, 0) for m in meses] + [1])
    paso = _paso_eje(tope)
    maximo = paso * math.ceil(tope / paso)
    filas = []
    for m in meses:
        i, e = round(abonos.get(m, 0)), round(cargos.get(m, 0))
        nombre = _MESES[int(m[5:]) - 1].capitalize() + (f" {m[:4]}" if m[:4] != meses[-1][:4] else "")
        if previo[m] and hasta[m]:
            nombre += f" (al {int(hasta[m][8:10])})"
        filas.append({"mes": m, "nombre": nombre, "corto": _MESES[int(m[5:]) - 1][:3].capitalize(),
                      "ing": i, "eg": e, "h_ing": round(i * 100 / maximo, 1), "h_eg": round(e * 100 / maximo, 1)})
    eje = [{"v": v, "pct": round(v * 100 / maximo, 1),
            "t": "0" if v == 0 else (f"{v // 1000:,}k" if v >= 1000 else str(v))}
           for v in range(0, int(maximo) + 1, int(paso))]
    # Gasto promedio: meses con estado de cuenta completo (un mes con solo movimientos descargados va a medias).
    completos = [cargos[m] for m in meses if not previo[m] and cargos.get(m)] or [cargos[m] for m in meses if cargos.get(m)]
    gasto_promedio = round(sum(completos) / len(completos)) if completos else 0

    total_cargos = sum(categorias.values())
    top = sorted(categorias.items(), key=lambda x: -x[1])
    principales, resto = top[:6], sum(v for _, v in top[6:])
    if resto:
        principales.append(("Otros", resto))
    mayor = principales[0][1] if principales else 1
    cats = [{"nombre": n, "monto": round(v), "pct": round(v * 100 / total_cargos) if total_cargos else 0,
             "w": round(v * 100 / mayor, 1), "pendiente": n == "Por conciliar"} for n, v in principales]
    ini, fin = meses[0], meses[-1]
    rango = (f"{_MESES[int(ini[5:]) - 1]} a {_MESES[int(fin[5:]) - 1]} de {fin[:4]}" if ini != fin
             else f"{_MESES[int(fin[5:]) - 1]} de {fin[:4]}")
    return {"meses": filas, "eje": eje, "gasto_promedio": gasto_promedio, "rango": rango,
            "abonos": round(sum(abonos[m] for m in meses)), "cargos": round(sum(cargos[m] for m in meses)),
            "categorias": cats, "total_cargos": round(total_cargos)}


def _paso_eje(tope: float) -> int:
    for paso in (500, 1000, 2000, 2500, 5000, 10000, 20000, 25000, 50000, 100000):
        if tope / paso <= 5:
            return paso
    return 250000


# ── Banco ─────────────────────────────────────────────────────────────────────

def _banco(anio: str = "") -> dict:
    """La caja de hoy o, con `anio`, la del último mes cargado de ese año."""
    from webapp import bancos as bc
    estados = list(bc.estados_col.find({"periodo": {"$regex": f"^{anio}"}} if anio else {}, {"periodo": 1, "previo": 1, "resumen": 1, "hasta": 1, "cuenta": 1})
                   .sort([("periodo", -1), ("hasta", -1)]).limit(2))
    if not estados:
        return {}
    ult = estados[0]
    saldo = round(pdb._sf((ult.get("resumen") or {}).get("saldo_final")), 2)
    out = {"saldo": saldo, "periodo": ult.get("periodo") or "", "previo": bool(ult.get("previo")),
           "hasta": ult.get("hasta") or "", "id": str(ult["_id"]), "cierre": bool(anio)}
    if len(estados) > 1:
        ant = estados[1]
        out["saldo_ant"] = round(pdb._sf((ant.get("resumen") or {}).get("saldo_final")), 2)
        out["variacion"] = round(saldo - out["saldo_ant"], 2)
        p = ant.get("periodo") or ""
        out["mes_ant"] = _MESES[int(p[5:7]) - 1] if len(p) >= 7 and p[5:7].isdigit() else ""
    # Del año que se mira; sin año, desde enero del año anterior al último mes: lo más antiguo se ve en Bancos, en su año
    ult_anio = (ult.get("periodo") or "0000")[:4]
    desde = ult_anio if anio else str(int(ult_anio) - 1) if ult.get("periodo", "")[5:7] <= "03" else ult_anio
    out["sin_conciliar"] = bc.movimientos_col.count_documents({"fecha": {"$gte": f"{desde}-01-01", "$lte": f"{ult_anio}-12-31"}, "conciliacion.estado": {"$ne": "conciliado"},
                                                               "no_en_estado": {"$ne": True}})
    return out


# ── Crédito a empresas ─────────────────────────────────────────────────────────

def _credito() -> dict:
    s = pdb.get_comprobante_stats()
    return {k: s.get(k, 0) for k in ("credito_pendiente", "credito_vencido", "credito_cobrado",
                                     "credito_n_pendientes", "credito_n_vencidos")}


# ── Público interesado (no socios) ────────────────────────────────────────────

_CANALES = {"excel": "Formularios de inscripción y listas de eventos", "zoom": "Inscritos a webinars (Zoom)",
            "correo": "Escribieron al IPIDET", "portal": "Página web", "evento": "Eventos",
            "referido": "Referidos", "manual": "Registrados a mano"}


def _publico() -> dict:
    base = {"es_socio": {"$ne": True}, "estado": {"$ne": "inactivo"}}
    r = list(pdb.publico_col.aggregate([{"$match": base}, {"$facet": {
        "total": [{"$count": "n"}],
        "canales": [{"$group": {"_id": "$fuente", "n": {"$sum": 1}}}, {"$sort": {"n": -1}}],
        "contactables": [{"$match": {"sin_avisos": {"$ne": True}, "email_estado": {"$ne": "rebotado"},
                                     "email": {"$nin": [None, ""]}}}, {"$count": "n"}],
        "formularios": [{"$unwind": "$tags"}, {"$match": {"tags": {"$regex": "^Formulario", "$options": "i"}}},
                        {"$group": {"_id": "$tags", "n": {"$sum": 1}}}, {"$sort": {"n": -1}}],
    }}]))[0]

    def n(k):
        return r[k][0]["n"] if r[k] else 0
    total = n("total")
    canales = [{"nombre": _CANALES.get(c["_id"] or "", (c["_id"] or "Sin dato").capitalize()), "n": c["n"],
                "pct": round(c["n"] * 100 / total) if total else 0} for c in r["canales"]]
    return {"total": total, "canales": canales, "contactables": n("contactables"),
            "formularios": [{"nombre": f["_id"], "n": f["n"]} for f in r["formularios"][:4]],
            "n_formularios": len(r["formularios"])}


# ── Última convocatoria de admisión ───────────────────────────────────────────

def _convocatoria(hoy: date, anio: str = "") -> dict:
    from webapp import convocatorias
    conv = (convocatorias.actual(solo_publicadas=False) if not anio else
            max((c for c in convocatorias.listar() if str(c.get("anio")) == anio and c.get("hitos")), key=convocatorias._fin, default=None))
    if not conv:
        return {}
    cid, hoy_s = str(conv["_id"]), hoy.isoformat()
    abiertas = catalogos.ETAPAS_POSTULANTE_ABIERTAS
    c: dict = defaultdict(int)
    for d in pdb.postulantes_col.find({"convocatoria_id": cid},
                                      {"etapa": 1, "requisitos.entrevista.hecho": 1, "entrevista_fecha": 1}):
        etapa, fecha = d.get("etapa") or "", d.get("entrevista_fecha") or ""
        entrevistado = bool(((d.get("requisitos") or {}).get("entrevista") or {}).get("hecho"))
        c["postulaciones"] += 1
        c[etapa] += 1
        c["entrevistados"] += entrevistado
        if not entrevistado and fecha and etapa in abiertas:
            c["programadas" if fecha >= hoy_s else "por_confirmar"] += 1
    con_docs = c["documentos"] + c["evaluacion"] + c["aprobado"] + c["socio"]
    expediente = c["evaluacion"] + c["aprobado"] + c["socio"]
    admitidos = c["aprobado"] + c["socio"]
    total = c["postulaciones"] or 1

    def paso(nombre, n, nota=""):
        return {"nombre": nombre, "n": n, "w": round(n * 100 / total, 1), "nota": nota}
    notas_ent = [f"{c['programadas']} más programada(s)" if c["programadas"] else "",
                 f"{c['por_confirmar']} por confirmar si se realizó" if c["por_confirmar"] else ""]
    pasos = [paso("Consultaron o postularon", c["postulaciones"]),
             paso("Enviaron documentos", con_docs),
             paso("Expediente completo", expediente),
             paso("Entrevistados", c["entrevistados"], " · ".join(x for x in notas_ent if x)),
             paso("Admitidos", admitidos, f"{c['socio']} ya dados de alta" if c["socio"] else "")]
    proximo = None
    for h in sorted(conv.get("hitos") or [], key=lambda h: h.get("desde") or ""):
        if (h.get("hasta") or h.get("desde") or "") >= hoy_s:
            proximo = {"nombre": h.get("nombre") or h.get("tipo", ""), "desde": h.get("desde") or "",
                       "hasta": h.get("hasta") or ""}
            break
    sin_conv = pdb.postulantes_col.count_documents({"convocatoria_id": {"$in": ["", None]}, "etapa": {"$in": list(abiertas)}})
    return {"id": cid, "nombre": conv.get("nombre", ""), "pasos": pasos, "entrevistados": c["entrevistados"],
            "programadas": c["programadas"], "admitidos": admitidos, "en_proceso": c["evaluacion"] + c["aprobado"],
            "anio_ingreso": str(conv.get("fecha_ingreso") or conv.get("anio") or "")[:4],
            "en_evaluacion": c["evaluacion"], "proximo": proximo, "sin_convocatoria": sin_conv}


# ── Eventos del año ───────────────────────────────────────────────────────────

def _eventos(hoy: date, anio: str) -> dict:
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

def _socios(hoy: date, anio: str) -> dict:
    from webapp import bajas
    activos = list(pdb.members_col.find({"estado": "activo"}, {"ubicacion": 1, "fecha_ingreso": 1}))
    sedes: dict = defaultdict(int)
    for m in activos:
        sedes[pdb.sede_de(m.get("ubicacion")) or "Sin ubicación"] += 1
    total = len(activos)
    nombres = {"Lima": "Lima", "Provincia": "Otras regiones del Perú", "Extranjero": "Extranjero",
               "Sin ubicación": "Sin ubicación en la ficha"}
    regiones = [{"nombre": nombres[k], "n": sedes[k], "pct": round(sedes[k] * 100 / total) if total else 0}
                for k in ("Lima", "Provincia", "Extranjero", "Sin ubicación") if sedes.get(k)]
    anios = [str(int(anio) - i) for i in range(3, -1, -1)]
    altas = {a: 0 for a in anios}
    for d in pdb.members_col.aggregate([
            {"$match": {"fecha_ingreso": {"$type": "date"}}},
            {"$group": {"_id": {"$year": "$fecha_ingreso"}, "n": {"$sum": 1}}}]):
        if str(d["_id"]) in altas:
            altas[str(d["_id"])] = d["n"]
    return {"activos": total, "total": pdb.members_col.count_documents({"estado": "activo"}), "regiones": regiones,
            "altas": [{"anio": a, "n": altas[a]} for a in anios], "bajas": bajas.por_anio().get(anio, 0)}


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
