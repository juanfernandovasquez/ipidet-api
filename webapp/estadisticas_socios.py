"""Estadísticas del padrón para Socios → Gráficos (pedido del usuario, 2026-12-14: «estadísticas interesantes y
gráficas; una de ellas, el año de ingreso de cada uno»).

Todo sale del padrón (`members`), de los pagos (`payments`) y del CV/directorio de la web, en pocas consultas
(Atlas tarda ~0,2 s por consulta: nunca una por socio). Solo lectura.
"""
import re
import statistics
from collections import Counter
from datetime import date, datetime

from config import catalogos
from webapp import db as pdb

_TRAMOS_ANTIGUEDAD = ((0, 2, "Menos de 2 años"), (2, 5, "2 a 4 años"), (5, 10, "5 a 9 años"),
                      (10, 20, "10 a 19 años"), (20, 200, "20 años o más"))
_TRAMOS_EDAD = ((0, 30, "Menos de 30"), (30, 40, "30 a 39"), (40, 50, "40 a 49"), (50, 60, "50 a 59"), (60, 200, "60 o más"))
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "setiembre", "octubre",
          "noviembre", "diciembre")


def _fecha(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def _anios(desde: date, hoy: date) -> int:
    return hoy.year - desde.year - ((hoy.month, hoy.day) < (desde.month, desde.day))


def _tramo(valor: float, tramos) -> str:
    return next(t for a, b, t in tramos if a <= valor < b)


def _profesion(titulo: str) -> str:
    """Agrupa «Contador» y «Contadora», «Abogado» y «Abogada»: es la misma profesión."""
    t = " ".join((titulo or "").split()).strip()
    if not t:
        return ""
    t = re.sub(r"(?i)\b(contador|abogad|economist|administrador|ingenier)(a|o|e|es|as|os)?\b",
               lambda m: {"contador": "Contador(a)", "abogad": "Abogado(a)", "economist": "Economista",
                          "administrador": "Administrador(a)", "ingenier": "Ingeniero(a)"}[m.group(1).lower()], t)
    return t[:1].upper() + t[1:]


def _centros(socios: list[dict]) -> list[tuple[str, int]]:
    """Centros de trabajo más frecuentes. Une la misma firma escrita distinto cuando coincide con una empresa
    registrada en /empresas (por su nombre o razón social); si no, por el núcleo del nombre."""
    variantes = []
    for c in pdb.companies_col.find({}, {"nombre": 1, "razon_social": 1}):
        v = set(pdb._nucleos(c.get("nombre") or "")) | set(pdb._nucleos(c.get("razon_social") or ""))
        if v:
            variantes.append((c.get("nombre") or "", v))
    grupos: dict[str, Counter] = {}
    for m in socios:
        texto = (m.get("centro_trabajo") or "").strip()
        nucleos = pdb._nucleos(texto)
        if not nucleos:
            continue
        clave = next((nombre for nombre, v in variantes if any(pdb._coinciden(nucleos[0], x) for x in v)), None)
        clave = clave or " ".join(sorted(nucleos[0]))
        grupos.setdefault(clave, Counter())[texto] += 1
    filas = []
    for clave, escrituras in grupos.items():
        total = sum(escrituras.values())
        nombre = clave if any(clave == n for n, _ in variantes) else escrituras.most_common(1)[0][0]
        filas.append((nombre, total))
    return sorted(filas, key=lambda f: (-f[1], f[0]))[:12]


_cache: dict = {}


def calcular(fresco: bool = False) -> dict:
    """Con caché de 2 minutos: la página se abre rápido y los datos siguen al día."""
    import time
    if not fresco and _cache.get("t", 0) > time.monotonic() - 120:
        return _cache["datos"]
    datos = _calcular()
    _cache.update(t=time.monotonic(), datos=datos)
    return datos


def _calcular() -> dict:
    hoy = date.today()
    socios = list(pdb.members_col.find({"estado": "activo"}, {
        "member_id": 1, "nombres": 1, "apellidos": 1, "fecha_ingreso": 1, "fecha_nacimiento": 1, "titulo": 1,
        "ubicacion": 1, "centro_trabajo": 1, "tipo_socio": 1, "dni": 1, "celular": 1, "celular_malo": 1, "emails": 1, "foto_at": 1,
        "linkedin": 1, "directorio": 1}))
    total = len(socios)
    from webapp.sitio import admision
    minimo = admision.reglas()["antiguedad_minima"]

    # Año de ingreso (todos los años del rango, también los que no tuvieron ingresos)
    ingresos = {m["member_id"]: _fecha(m.get("fecha_ingreso")) for m in socios}
    con_fecha = [f for f in ingresos.values() if f and f <= hoy]
    por_anio = Counter(f.year for f in con_fecha)
    anios = list(range(min(por_anio), hoy.year + 1)) if por_anio else []
    por_anio_lista = [{"anio": a, "n": por_anio.get(a, 0)} for a in anios]
    acumulado, suma = [], 0
    for fila in por_anio_lista:
        suma += fila["n"]
        acumulado.append(suma)
    antiguedades = [_anios(f, hoy) for f in con_fecha]
    pico = max(por_anio_lista, key=lambda f: f["n"]) if por_anio_lista else None

    # Edad
    nacimientos = [_fecha(m.get("fecha_nacimiento")) for m in socios]
    edades = [_anios(f, hoy) for f in nacimientos if f and 18 <= _anios(f, hoy) <= 100]
    cumple = []
    for m, f in zip(socios, nacimientos):
        if f and f.month == hoy.month:
            cumple.append({"dia": f.day, "member_id": m["member_id"], "hoy": f.day == hoy.day,
                           "nombre": f"{(m.get('nombres') or '').title()} {(m.get('apellidos') or '').title()}".strip()})
    cumple.sort(key=lambda c: c["dia"])

    # Cuotas: período de trabajo y el anterior
    actual = catalogos.get_periodo_actual()
    anterior = str(int(actual) - 1) if actual.isdigit() else ""
    ids = [m["member_id"] for m in socios]
    estados = {p: Counter() for p in (anterior, actual) if p}
    for p in pdb.payments_col.find({"member_id": {"$in": ids}, "periodo": {"$in": list(estados)}}, {"periodo": 1, "estado": 1}):
        estados[p["periodo"]][p.get("estado") or "sin"] += 1
    cuotas = []
    for periodo, c in estados.items():
        n = sum(c.values())
        al_dia = c.get("pagado", 0) + c.get("exonerado", 0) + c.get("no_aplica", 0)
        cuotas.append({"periodo": periodo, "total": n, "al_dia_pct": round(100 * al_dia / n) if n else None,
                       "partes": [{"estado": k, "etiqueta": catalogos.ESTADOS_PAGO.get(k, (k, "gray"))[0],
                                   "color": catalogos.ESTADOS_PAGO.get(k, (k, "gray"))[1], "n": v}
                                  for k, v in sorted(c.items(), key=lambda kv: list(catalogos.ESTADOS_PAGO).index(kv[0])
                                                     if kv[0] in catalogos.ESTADOS_PAGO else 99)],
                       "sin_registro": total - n})

    # Dónde ejercen
    ubic = Counter((m.get("ubicacion") or "Sin dato").strip() for m in socios)
    lima = ubic.get("Lima", 0)

    def con(campo):
        return sum(1 for m in socios if m.get(campo))

    correo_ok = sum(1 for m in socios if any(e.get("estado") == "habilitado" for e in m.get("emails") or []))
    from config.mongo_client import db
    cv_socios = db.cv.count_documents({"member_id": {"$in": ids}, "formacion.0": {"$exists": True}})
    calidad = [
        ("Correo válido", correo_ok, "/members?email_est=sin_valido"),
        ("Celular que funciona", sum(1 for m in socios if m.get("celular") and not m.get("celular_malo")), "/members?tiene_celular=sin_valido"),
        ("Fecha de ingreso", sum(1 for f in ingresos.values() if f), ""),
        ("Fecha de nacimiento", sum(1 for f in nacimientos if f), ""),
        ("Profesión", con("titulo"), ""),
        ("Centro de trabajo", con("centro_trabajo"), ""),
        ("DNI", con("dni"), "/members?tiene_dni=no"),
        ("Foto de perfil", con("foto_at"), ""),
    ]
    return {
        "hoy": hoy.isoformat(), "mes": _MESES[hoy.month - 1], "total": total, "periodo": actual,
        "nuevos_anio": por_anio.get(hoy.year, 0), "nuevos_anterior": por_anio.get(hoy.year - 1, 0),
        "antiguedad_media": round(statistics.mean(antiguedades), 1) if antiguedades else None,
        "antiguedad_mediana": statistics.median(antiguedades) if antiguedades else None,
        "veteranos": sum(1 for a in antiguedades if a >= 20),
        "fundadores": min(con_fecha).year if con_fecha else None,
        "pueden_avalar": sum(1 for a in antiguedades if a >= minimo), "minimo_aval": minimo,
        "en_directorio": sum(1 for m in socios if (m.get("directorio") or {}).get("visible")),
        "por_anio": por_anio_lista, "acumulado": acumulado, "sin_fecha_ingreso": total - len(con_fecha), "pico": pico,
        "antiguedad": [{"tramo": t, "n": sum(1 for a in antiguedades if _tramo(a, _TRAMOS_ANTIGUEDAD) == t)} for _, _, t in _TRAMOS_ANTIGUEDAD],
        "edad_media": round(statistics.mean(edades)) if edades else None, "con_edad": len(edades),
        "edad": [{"tramo": t, "n": sum(1 for e in edades if _tramo(e, _TRAMOS_EDAD) == t)} for _, _, t in _TRAMOS_EDAD],
        "profesiones": Counter(_profesion(m.get("titulo")) or "Sin dato" for m in socios).most_common(8),
        "ubicaciones": ubic.most_common(8), "lima": lima, "fuera_de_lima": total - lima - ubic.get("Sin dato", 0),
        "centros": _centros(socios), "cuotas": cuotas, "cumpleanos": cumple,
        "calidad": [{"campo": c, "n": n, "pct": round(100 * n / total) if total else 0, "enlace": e} for c, n, e in calidad],
        "con_cv": cv_socios,
    }
