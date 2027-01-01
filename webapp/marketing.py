"""
Marketing (/marketing): de dónde llega la gente nueva, cuántos avanzan hasta asociarse y a quién conviene escribirle hoy.

Solo lee. Une por llave: Público ↔ eventos (zoom_eventos.evento_id), Público ↔ postulaciones (prospecto_id), envío ↔ Brevo
(la etiqueta que se le pone al salir). Escribirle a un grupo se hace en Comunicaciones: aquí solo está el enlace con el filtro.
"""
import logging
from datetime import date, datetime, timedelta, timezone

from config import catalogos
from webapp import db as pdb
from webapp import servicios

log = logging.getLogger(__name__)
RANGOS = {30: "30 días", 90: "3 meses", 365: "12 meses"}
_MES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "set", "oct", "nov", "dic")
_ABIERTAS = ["consulta", "documentos", "evaluacion", "aprobado"]


def _meses(desde: date, hasta: date) -> list[str]:
    salida, a, m = [], desde.year, desde.month
    while (a, m) <= (hasta.year, hasta.month):
        salida.append(f"{a}-{m:02d}")
        a, m = (a + 1, 1) if m == 12 else (a, m + 1)
    return salida


def resumen(dias: int = 90) -> dict:
    dias = dias if dias in RANGOS else 90
    hoy = date.today()
    desde = hoy - timedelta(days=dias)
    inicio = datetime(desde.year, desde.month, desde.day, tzinfo=timezone.utc)
    publico = list(pdb.publico_col.find({"misma_persona_que": {"$exists": False}}, {
        "created_at": 1, "fuente": 1, "es_socio": 1, "estado": 1, "sin_avisos": 1, "email_estado": 1, "email": 1,
        "zoom_eventos.evento_id": 1, "zoom_eventos.asistio": 1, "zoom_eventos.evento_fecha": 1}))

    def cuando(p):
        f = p.get("created_at") or p["_id"].generation_time
        return (f if f.tzinfo else f.replace(tzinfo=timezone.utc)) if isinstance(f, datetime) else p["_id"].generation_time

    nuevos = [p for p in publico if cuando(p) >= inicio]
    meses = _meses(desde if dias > 31 else hoy.replace(day=1) - timedelta(days=62), hoy)
    por_mes = {m: 0 for m in meses}
    for p in publico:
        m = (cuando(p) - timedelta(hours=5)).strftime("%Y-%m")
        if m in por_mes:
            por_mes[m] += 1
    fuentes: dict[str, int] = {}
    for p in nuevos:
        f = p.get("fuente") or ""
        fuentes[f] = fuentes.get(f, 0) + 1

    # El camino de quienes llegaron en el rango. Cada paso es un subconjunto del total, no una tasa entre pasos.
    ids = {str(p["_id"]) for p in nuevos}
    postulaciones = list(pdb.postulantes_col.find({}, {"prospecto_id": 1, "etapa": 1, "member_id": 1}))
    postularon = {x.get("prospecto_id") for x in postulaciones} & ids
    socios = {x.get("prospecto_id") for x in postulaciones if x.get("etapa") == "socio"} & ids
    asistieron = sum(1 for p in nuevos if any(z.get("asistio") for z in p.get("zoom_eventos") or []))
    camino = [("Llegaron a Público", len(nuevos)), ("Asistieron a un evento", asistieron), ("Pidieron asociarse", len(postularon)), ("Ya son asociados", len(socios))]

    # A quién conviene escribirle: el mismo criterio con que Comunicaciones arma la lista.
    abiertas = {x.get("prospecto_id") for x in postulaciones if x.get("etapa") in _ABIERTAS}
    alcanzables = [p for p in publico if not p.get("es_socio") and p.get("email") and not p.get("sin_avisos") and p.get("email_estado") != "rebotado"]
    corte = str(hoy - timedelta(days=180))
    calientes = [p for p in alcanzables if pdb.interes_prospecto(p)["nivel"] == "caliente" and str(p["_id"]) not in abiertas]
    frecuentes = [p for p in alcanzables if sum(1 for z in p.get("zoom_eventos") or [] if z.get("asistio")) >= 2 and str(p["_id"]) not in abiertas]
    dormidos = [p for p in alcanzables if p.get("zoom_eventos") and max((z.get("evento_fecha") or "" for z in p["zoom_eventos"]), default="") < corte]
    oportunidades = [
        ("Asistieron a dos eventos o más y no son asociados", len(frecuentes), "Invítalos a asociarse: ya conocen a IPIDET.", "/comunicaciones?modo=publico&asistencias_min=2"),
        ("Muy interesados", len(calientes), "Asistieron hace poco o preguntaron cómo asociarse.", "/comunicaciones?modo=publico&interes=caliente"),
        ("Hace 6 meses que no vienen a un evento", len(dormidos), "Un próximo evento es buena razón para escribirles.", "/comunicaciones?modo=publico&actividad=sin_180")]

    socios_activos = pdb.members_col.count_documents({"estado": "activo"})
    con_correo = pdb.members_col.count_documents({"estado": "activo", "emails": {"$elemMatch": {"estado": "habilitado"}}})
    eventos = [{"_id": str(e["_id"]), "titulo": e.get("titulo") or "", "fecha": e.get("fecha") or ""}
               for e in pdb.eventos_col.find({"estado": {"$ne": "cancelado"}, "fecha": {"$gte": str(desde), "$lte": str(hoy)}}, {"titulo": 1, "fecha": 1}).sort("fecha", -1)]
    captacion = pdb.nuevos_por_evento()
    for e in eventos:
        c = captacion.get(e["_id"]) or {}
        e.update(inscritos=c.get("inscritos", 0), nuevos=c.get("nuevos", 0))
    redes = [{"nombre": c.get("nombre"), "plataforma": c.get("plataforma"), "seguidores": (c.get("metrica_actual") or {}).get("seguidores"),
              "fecha": (c.get("metrica_actual") or {}).get("fecha"),
              "cambio": ((c.get("metrica_actual") or {}).get("seguidores") or 0) - c["metrica_anterior"]["seguidores"]
              if (c.get("metrica_anterior") or {}).get("seguidores") and (c.get("metrica_actual") or {}).get("seguidores") else None}
             for c in pdb.get_redes_metricas_latest() if c.get("activo", True)]
    return {"dias": dias, "nuevos": len(nuevos), "camino": camino, "oportunidades": [o for o in oportunidades if o[1]],
            "por_mes": [(f"{_MES[int(m[5:]) - 1]} {m[2:4]}", n) for m, n in por_mes.items()],
            "fuentes": sorted(((catalogos.FUENTES_PUBLICO.get(f) or "Sin dato", n) for f, n in fuentes.items()), key=lambda x: -x[1]),
            "alcance": {"socios": con_correo, "socios_sin": socios_activos - con_correo, "publico": len(alcanzables), "seguidores": sum(r["seguidores"] or 0 for r in redes)},
            "eventos": [e for e in eventos if e["inscritos"]][:8], "redes": redes,
            "registros_web": pdb._db.web_registros.count_documents({"fecha": {"$gte": inicio}})}


# ── Cómo le fue a cada envío (Brevo) ──

def _tasas(r: dict) -> dict | None:
    entregados = int(r.get("delivered") or 0)
    if not entregados:
        return None
    return {"entregados": entregados, "abrieron": int(r.get("uniqueOpens") or 0), "clic": int(r.get("uniqueClicks") or 0),
            "pct_abrieron": round(100 * int(r.get("uniqueOpens") or 0) / entregados), "pct_clic": round(100 * int(r.get("uniqueClicks") or 0) / entregados, 1),
            "no_llegaron": sum(int(r.get(k) or 0) for k in ("hardBounces", "softBounces", "blocked", "invalid"))}


def lectura_de(etiqueta: str) -> dict | None:
    """Cuántos abrieron un envío, por la etiqueta con que salió. None si no la tiene o Brevo no responde."""
    if not etiqueta:
        return None
    try:
        return _tasas(servicios._brevo("/smtp/statistics/aggregatedReport", tag=etiqueta, days=90))
    except Exception as e:   # noqa: BLE001 — el envío se muestra igual
        log.info("lectura de %s: %s", etiqueta, e)
        return None


def correos() -> dict:
    """Lo que Brevo dice de los últimos 30 días y de los envíos recientes con etiqueta (se carga aparte: depende de internet)."""
    try:
        total = _tasas(servicios._brevo("/smtp/statistics/aggregatedReport", days=30))
    except Exception as e:   # noqa: BLE001
        log.info("resultados de Brevo: %s", e)
        return {"error": True, "total": None, "envios": []}
    envios = [e for e in pdb.envios_recientes(20) if e.get("etiqueta")][:5]
    for e in envios:
        e["lectura"] = lectura_de(e["etiqueta"])
    return {"error": False, "total": total, "envios": envios}
