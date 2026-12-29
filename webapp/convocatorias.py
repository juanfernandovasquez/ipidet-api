"""Convocatorias de admisión: el cronograma que siguen siempre las postulaciones.

Cada año IPIDET abre una convocatoria con las mismas fases (decisión del usuario, 2026-11-29; ver el documento
«Cronograma postulantes IPIDET 2026»): recepción de postulaciones hasta una fecha límite, entrevistas ante el
Comité Calificador, Asamblea General que decide, comunicación de resultados y pago de cuotas, y ceremonia de
incorporación.

- Los TIPOS de fase son lógica (TIPOS_HITO): la plataforma sabe qué revisar en cada una. Sus nombres y fechas
  son datos de cada convocatoria y se editan en /postulantes/convocatorias (R10). La del año siguiente se crea
  copiando la anterior, con las fechas un año después.
- Cada postulación guarda `convocatoria_id` (al abrirse: la que está recibiendo postulaciones o, fuera de plazo, la
  siguiente que exista) y, si corresponde, la fecha y hora de su entrevista.
- `alertas()` cruza las fechas con las etapas: lo que el equipo debe resolver en cada momento.
- La convocatoria `publicada` se muestra en la página web (Admisión) y el agente de correos la usa como fuente
  autorizada para responder fechas de admisión.
- Nunca toca pagos ni crea cobros: el pago de cuotas de quien es admitido sigue en Cobranzas.
"""
import re
from datetime import date, datetime, timedelta, timezone

from bson import ObjectId
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from config import catalogos
from config.mongo_client import db

router = APIRouter()
convocatorias_col = db.convocatorias

#   clave: (nombre por defecto, etapas de la postulación que corresponden a esta fase)
TIPOS_HITO: dict[str, tuple[str, tuple[str, ...]]] = {
    "recepcion":   ("Recepción de postulaciones", ("consulta", "documentos")),
    "entrevistas": ("Entrevistas ante el Comité Calificador", ("evaluacion",)),
    "asamblea":    ("Asamblea General: decisión de admisión", ("evaluacion",)),
    "resultados":  ("Comunicación de resultados y pago de cuotas", ("aprobado",)),
    "ceremonia":   ("Ceremonia de incorporación", ("aprobado",)),
    "otro":        ("Otra fecha", ()),
}
_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
          "noviembre", "diciembre")


def _hoy() -> str:
    from webapp.agente_contexto import hoy_lima
    return hoy_lima().strftime("%Y-%m-%d")


def fecha_iso(v) -> str:
    """«AAAA-MM-DD», o vacío. ValueError si no es una fecha."""
    return _fecha(v)


def _fecha(v) -> str:
    v = str(v or "").strip()[:10]
    if not v:
        return ""
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise ValueError(f"Fecha no válida: {v}")


def fecha_larga(iso: str, dia: bool = True) -> str:
    """«viernes 27 de noviembre de 2026»"""
    if not iso:
        return ""
    d = date.fromisoformat(iso)
    return (f"{_DIAS[d.weekday()]} " if dia else "") + f"{d.day} de {_MESES[d.month - 1]} de {d.year}"


def rango_texto(h: dict) -> str:
    """Como en el documento: «Del lunes 5 al viernes 27 de noviembre de 2026» o «Jueves 17 de diciembre de 2026»."""
    a, b = h.get("desde"), h.get("hasta") or h.get("desde")
    if not a:
        return ""
    if a == b:
        t = fecha_larga(a)
        return t[:1].upper() + t[1:]
    da, db_ = date.fromisoformat(a), date.fromisoformat(b)
    if (da.year, da.month) == (db_.year, db_.month):
        return f"Del {_DIAS[da.weekday()]} {da.day} al {fecha_larga(b)}"
    return f"Del {fecha_larga(a)} al {fecha_larga(b)}"


# ── Datos ──────────────────────────────────────────────────────────────────────

def _limpio(d: dict | None) -> dict | None:
    if d:
        d["_id"] = str(d["_id"])
    return d


def listar() -> list[dict]:
    return [_limpio(c) for c in convocatorias_col.find().sort([("anio", -1), ("created_at", -1)])]


def por_id(cid: str) -> dict | None:
    if not ObjectId.is_valid(cid or ""):
        return None
    return _limpio(convocatorias_col.find_one({"_id": ObjectId(cid)}))


def hito(conv: dict, tipo: str) -> dict | None:
    return next((h for h in conv.get("hitos") or [] if h.get("tipo") == tipo), None)


_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", re.I)


def correos_envio(c: dict | None) -> list[str]:
    """A dónde se envía la documentación: los correos de la convocatoria o, si no hay, el de la organización."""
    lista = list((c or {}).get("correos_envio") or ([c["correo_envio"]] if (c or {}).get("correo_envio") else []))
    return lista or [e for e in [catalogos.get_organizacion().get("email", "")] if e]


def validar(datos: dict) -> dict:
    nombre = re.sub(r"\s+", " ", str(datos.get("nombre") or "")).strip()[:120]
    anio = re.sub(r"\D", "", str(datos.get("anio") or ""))[:4]
    if not nombre or len(anio) != 4:
        raise ValueError("Escribe el nombre y el año de la convocatoria.")
    hitos = []
    for h in datos.get("hitos") or []:
        tipo = h.get("tipo") if h.get("tipo") in TIPOS_HITO else "otro"
        desde, hasta = _fecha(h.get("desde")), _fecha(h.get("hasta"))
        if not desde and not hasta:
            continue
        desde = desde or hasta
        if hasta and hasta < desde:
            raise ValueError(f"En «{h.get('nombre') or TIPOS_HITO[tipo][0]}» la fecha final es anterior a la inicial.")
        hitos.append({"tipo": tipo, "nombre": re.sub(r"\s+", " ", str(h.get("nombre") or "")).strip()[:160] or TIPOS_HITO[tipo][0],
                      "desde": desde, "hasta": hasta if hasta and hasta != desde else "",
                      "nota": re.sub(r"\s+", " ", str(h.get("nota") or "")).strip()[:200]})
    hitos.sort(key=lambda h: h["desde"])
    tipos = [h["tipo"] for h in hitos if h["tipo"] != "otro"]
    if "recepcion" not in tipos:
        raise ValueError("Falta la recepción de postulaciones: su última fecha es la fecha límite.")
    repetidos = {t for t in tipos if tipos.count(t) > 1}
    if repetidos:
        raise ValueError("Cada fase va una sola vez: " + ", ".join(TIPOS_HITO[t][0] for t in repetidos) + ".")
    periodo_cuota = re.sub(r"\D", "", str(datos.get("periodo_cuota") or ""))[:4]
    if periodo_cuota and len(periodo_cuota) != 4:
        raise ValueError("El período de la cuota anual de los admitidos es un año (por ejemplo 2027).")
    return {"nombre": nombre, "anio": anio, "hitos": hitos, "periodo_cuota": periodo_cuota,
            "fecha_ingreso": _fecha(datos.get("fecha_ingreso")), "publicada": bool(datos.get("publicada")),
            "correos_envio": _correos(datos),
            "nota_web": str(datos.get("nota_web") or "").strip()[:600]}


def _correos(datos: dict) -> list[str]:
    lista = datos.get("correos_envio")
    if lista is None:
        lista = [datos.get("correo_envio") or ""]
    salida = []
    for e in lista:
        e = str(e or "").strip().lower()[:120]
        if not e:
            continue
        if not _EMAIL.fullmatch(e):
            raise ValueError(f"Revisa el correo «{e}».")
        if e not in salida:
            salida.append(e)
    return salida[:3]


def guardar(datos: dict, cid: str = "", usuario: str = "") -> str:
    c = validar(datos)
    ahora = datetime.now(timezone.utc)
    if c["publicada"]:
        # Una sola publicada por año: la web y el agente no pueden ver dos cronogramas del mismo año.
        q = {"anio": c["anio"], "publicada": True}
        if ObjectId.is_valid(cid or ""):
            q["_id"] = {"$ne": ObjectId(cid)}
        if convocatorias_col.find_one(q, {"_id": 1}):
            raise ValueError(f"Ya hay otra convocatoria {c['anio']} publicada. Despublícala primero.")
    if cid:
        if not por_id(cid):
            raise ValueError("Esa convocatoria ya no existe.")
        convocatorias_col.update_one({"_id": ObjectId(cid)}, {"$set": {**c, "updated_at": ahora, "updated_by": usuario}})
        return cid
    return str(convocatorias_col.insert_one({**c, "created_at": ahora, "updated_at": ahora, "updated_by": usuario}).inserted_id)


def _mas_un_anio(iso: str) -> str:
    if not iso:
        return ""
    d = date.fromisoformat(iso)
    try:
        return d.replace(year=d.year + 1).isoformat()
    except ValueError:   # 29 de febrero
        return d.replace(year=d.year + 1, day=28).isoformat()


def copiar_siguiente(cid: str, usuario: str = "") -> str:
    """La del año siguiente: mismas fases, fechas un año después, sin publicar (el equipo ajusta los días)."""
    c = por_id(cid)
    if not c:
        raise ValueError("Esa convocatoria ya no existe.")
    anio = str(int(c["anio"]) + 1)
    if convocatorias_col.find_one({"anio": anio}, {"_id": 1}):
        raise ValueError(f"Ya existe una convocatoria {anio}.")
    datos = {"nombre": c["nombre"].replace(c["anio"], anio) if c["anio"] in c["nombre"] else f"Convocatoria {anio}",
             "anio": anio, "publicada": False, "correos_envio": correos_envio(c), "nota_web": c.get("nota_web", ""),
             "periodo_cuota": str(int(c["periodo_cuota"]) + 1) if (c.get("periodo_cuota") or "").isdigit() else "",
             "fecha_ingreso": _mas_un_anio(c.get("fecha_ingreso", "")),
             "hitos": [{**h, "desde": _mas_un_anio(h["desde"]), "hasta": _mas_un_anio(h.get("hasta", ""))} for h in c["hitos"]]}
    return guardar(datos, usuario=usuario)


# ── En qué momento estamos ─────────────────────────────────────────────────────

def _inicio(c: dict) -> str:
    return min((h["desde"] for h in c.get("hitos") or []), default="")


def _fin(c: dict) -> str:
    return max(((h.get("hasta") or h["desde"]) for h in c.get("hitos") or []), default="")


def actual(hoy: str | None = None, solo_publicadas: bool = False, lista: list | None = None) -> dict | None:
    """La que está en curso; si no hay, la próxima; si tampoco, la última que terminó."""
    hoy = hoy or _hoy()
    todas = [c for c in (listar() if lista is None else lista) if c.get("hitos") and (c.get("publicada") or not solo_publicadas)]
    en_curso = [c for c in todas if _inicio(c) <= hoy <= _fin(c)]
    if en_curso:
        return min(en_curso, key=_inicio)
    proximas = [c for c in todas if _inicio(c) > hoy]
    if proximas:
        return min(proximas, key=_inicio)
    return max(todas, key=_fin) if todas else None


def para_nueva_postulacion(hoy: str | None = None, lista: list | None = None) -> dict | None:
    """A qué convocatoria entra quien postula hoy: la que recibe postulaciones o, fuera de plazo, la siguiente."""
    hoy = hoy or _hoy()
    candidatas = []
    for c in (listar() if lista is None else lista):
        r = hito(c, "recepcion")
        if r and (r.get("hasta") or r["desde"]) >= hoy:
            candidatas.append((r["desde"], c))
    return min(candidatas, key=lambda x: x[0])[1] if candidatas else None


def en_dias(n: int) -> str:
    return "hoy" if n == 0 else "mañana" if n == 1 else f"en {n} días"


def fecha_corta(h: dict) -> str:
    """Para la línea de tiempo: «17 dic» o «5 nov – 14 dic»."""
    def una(iso):
        d = date.fromisoformat(iso)
        return f"{d.day} {_MESES[d.month - 1][:3]}"
    a, b = h["desde"], h.get("hasta") or h["desde"]
    return una(a) if a == b else f"{una(a)} – {una(b)}"


def estado(c: dict, hoy: str | None = None) -> dict:
    """Cada fase con su situación (pasada, en curso, próxima) y la fase actual en palabras."""
    hoy = hoy or _hoy()
    hitos, siguiente, en_curso = [], None, None
    for h in c.get("hitos") or []:
        fin = h.get("hasta") or h["desde"]
        sit = "pasada" if fin < hoy else "en_curso" if h["desde"] <= hoy else "proxima"
        dias = (date.fromisoformat(h["desde"]) - date.fromisoformat(hoy)).days
        fila = {**h, "situacion": sit, "dias": dias, "texto": rango_texto(h), "corta": fecha_corta(h)}
        hitos.append(fila)
        if sit == "en_curso" and not en_curso:
            en_curso = fila
        if sit == "proxima" and not siguiente:
            siguiente = fila
    r = hito(c, "recepcion") or {}
    limite = r.get("hasta") or r.get("desde") or ""
    abierta = bool(r) and r["desde"] <= hoy <= limite
    if en_curso:
        fase = f"En curso: {en_curso['nombre']}"
    elif siguiente and hitos and hitos[0]["situacion"] == "proxima":
        fase = f"Empieza {en_dias(siguiente['dias'])}: {siguiente['nombre']}"
    elif siguiente:
        fase = f"Próximo: {siguiente['nombre']}, {en_dias(siguiente['dias'])}"
    else:
        fase = "Terminó"
    return {"hitos": hitos, "abierta": abierta, "fecha_limite": limite, "limite_texto": fecha_larga(limite),
            "fase": fase, "siguiente": siguiente,
            "en_curso": en_curso, "terminada": not siguiente and not en_curso,
            "dias_al_limite": (date.fromisoformat(limite) - date.fromisoformat(hoy)).days if limite else None}


def alertas(c: dict, hoy: str | None = None, hay_siguiente: bool = True) -> list[dict]:
    """Lo que el equipo debe resolver ahora, según las fechas: [{nivel, texto, enlace}]."""
    hoy = hoy or _hoy()
    pc = db.postulantes
    base = {"convocatoria_id": c["_id"]}
    por_etapa = {r["_id"]: r for r in pc.aggregate([{"$match": base}, {"$group": {
        "_id": "$etapa", "n": {"$sum": 1},
        "sin_hora": {"$sum": {"$cond": [{"$in": [{"$ifNull": ["$entrevista_fecha", ""]}, ["", None]]}, 1, 0]}}}}])}
    cuenta = lambda etapas, campo="n": sum((por_etapa.get(e) or {}).get(campo, 0) for e in etapas)  # noqa: E731
    enlace = lambda etapa, extra="": f"/postulantes?convocatoria={c['_id']}&etapa={etapa}{extra}"  # noqa: E731
    salida = []
    r, ent, asa, res, cer = (hito(c, t) for t in ("recepcion", "entrevistas", "asamblea", "resultados", "ceremonia"))
    limite = (r.get("hasta") or r["desde"]) if r else ""
    reuniendo = cuenta(("consulta", "documentos"))
    if r and r["desde"] <= hoy <= limite:
        dias = (date.fromisoformat(limite) - date.fromisoformat(hoy)).days
        if reuniendo and dias <= 7:
            salida.append({"nivel": "amber", "enlace": enlace("reuniendo"),
                           "texto": f"{'Hoy vence' if not dias else 'Falta 1 día para' if dias == 1 else f'Faltan {dias} días para'} la fecha límite ({fecha_larga(limite, False)}): "
                                    f"{reuniendo} postulación(es) aún reúnen requisitos."})
    elif r and limite < hoy and reuniendo and not (asa and asa["desde"] < hoy):
        salida.append({"nivel": "red", "enlace": enlace("reuniendo"),
                       "texto": f"Pasó la fecha límite ({fecha_larga(limite, False)}) y {reuniendo} postulación(es) siguen "
                                "reuniendo requisitos: pásalas a «En evaluación» si están completas, o ciérralas."})
    if ent:
        fin_ent = ent.get("hasta") or ent["desde"]
        sin_hora = cuenta(("evaluacion",), "sin_hora")
        dias = (date.fromisoformat(ent["desde"]) - date.fromisoformat(hoy)).days
        if sin_hora and dias <= 10 and hoy <= fin_ent:
            salida.append({"nivel": "amber" if dias > 2 else "red", "enlace": enlace("evaluacion", "&entrevista=sin"),
                           "texto": f"Entrevistas {rango_texto(ent).lower()}: {sin_hora} postulante(s) en evaluación "
                                    "sin fecha y hora de entrevista (hay que comunicársela a cada uno)."})
    if asa and asa["desde"] < hoy:
        sin_decision = cuenta(("evaluacion",))
        if sin_decision:
            salida.append({"nivel": "red", "enlace": enlace("evaluacion"),
                           "texto": f"La Asamblea fue el {fecha_larga(asa['desde'], False)}: {sin_decision} postulación(es) "
                                    "sin decisión. Márcalas «Aprobado» o «No admitido»."})
        pendientes = cuenta(("consulta", "documentos"))
        if pendientes:
            salida.append({"nivel": "amber", "enlace": enlace("reuniendo"),
                           "texto": f"{pendientes} persona(s) no llegaron a postular en esta convocatoria: "
                                    + ("pásalas a la siguiente o ciérralas" if hay_siguiente else "pásalas a la próxima o ciérralas")})
    fin_res = (res.get("hasta") or res["desde"]) if res else ""
    aprobados = cuenta(("aprobado",))
    if aprobados and ((cer and cer["desde"] <= hoy) or (fin_res and fin_res < hoy)):
        salida.append({"nivel": "amber", "enlace": enlace("aprobado"), "clave": "admitidos",
                       "texto": f"{aprobados} admitido(s) aún sin alta como socio: registra su pago en Comprobantes y dales de alta."})
    return salida


def sin_convocatoria() -> int:
    return db.postulantes.count_documents({"etapa": {"$in": list(catalogos.ETAPAS_POSTULANTE_ABIERTAS)},
                                           "convocatoria_id": {"$in": [None, ""]}})


def resumen(hoy: str | None = None, lista: list | None = None) -> dict | None:
    """Para la cabecera de /postulantes: la convocatoria actual, su estado y sus alertas. `lista`: listar() ya leída."""
    lista = listar() if lista is None else lista
    c = actual(hoy, lista=lista)
    if not c:
        return None
    siguiente = para_nueva_postulacion(hoy, lista)
    avisos = alertas(c, hoy, hay_siguiente=bool(siguiente))
    if not siguiente:
        avisos.append({"nivel": "amber", "enlace": "/postulantes/convocatorias", "clave": "crear",
                       "texto": "Crea la próxima convocatoria: quien consulta ahora queda sin fechas"})
    return {"conv": c, "estado": estado(c, hoy), "alertas": avisos, "siguiente": siguiente}


def para_la_web(hoy: str | None = None) -> dict | None:
    """La convocatoria publicada que corresponde mostrar en Admisión (o None)."""
    c = actual(hoy, solo_publicadas=True)
    if not c:
        return None
    return {"conv": c, "estado": estado(c, hoy), "correos": correos_envio(c)}


def como_fuente(hoy: str | None = None) -> dict | None:
    """Datos de la convocatoria publicada para el agente de correos (fuente autorizada)."""
    w = para_la_web(hoy)
    if not w:
        return None
    c, e = w["conv"], w["estado"]
    org = catalogos.get_organizacion()
    return {"id": f"convocatoria:{c['_id']}", "titulo": c["nombre"],
            "datos": {"convocatoria": c["nombre"],
                      "recibe_postulaciones_hoy": e["abierta"],
                      "fecha_limite_de_postulacion": fecha_larga(e["fecha_limite"]) if e["fecha_limite"] else "",
                      "cronograma": [{"etapa": h["nombre"], "fecha": h["texto"], **({"nota": h["nota"]} if h.get("nota") else {})}
                                     for h in e["hitos"]],
                      "enviar_postulaciones_a": correos_envio(c),
                      **({"nota": c["nota_web"]} if c.get("nota_web") else {})}}


# ── Panel ──────────────────────────────────────────────────────────────────────

def _usuario(request: Request) -> str:
    return request.session.get("user_email", "")


def _volver(destino: str, ok: str = "", error: str = "") -> RedirectResponse:
    from urllib.parse import quote
    q = f"?ok={quote(ok)}" if ok else f"?error={quote(error)}" if error else ""
    return RedirectResponse(destino + q, status_code=303)


@router.get("/postulantes/convocatorias", response_class=HTMLResponse)
def ver(request: Request, editar: str = ""):
    from webapp.app import templates, _ctx
    hoy = _hoy()
    filas = []
    for c in listar():
        n = {k: db.postulantes.count_documents({"convocatoria_id": c["_id"], "etapa": {"$in": v}})
             for k, v in (("abiertas", list(catalogos.ETAPAS_POSTULANTE_ABIERTAS)), ("socios", ["socio"]),
                          ("cerradas", list(catalogos.ETAPAS_POSTULANTE_CIERRE)))}
        filas.append({"c": c, "estado": estado(c, hoy), "n": n})
    return templates.TemplateResponse(request, "convocatorias.html", _ctx(
        request, filas=filas, tipos_hito=TIPOS_HITO, editar=editar, sin_conv=sin_convocatoria(),
        org_email=catalogos.get_organizacion().get("email", ""), anio_sugerido=str(date.today().year),
        reglas_web=_admision_web().reglas()))


def _admision_web():
    from webapp.sitio import admision
    return admision


@router.post("/postulantes/convocatorias/reglas-firmas")
async def guardar_reglas_firmas(request: Request):
    """Quién puede firmar como proponente en la web (R10: dato del negocio, editable)."""
    from urllib.parse import quote
    form = await request.form()
    try:
        _admision_web().guardar_reglas({k: form.get(k) for k in ("antiguedad_minima", "firmas_necesarias", "max_invitaciones")}
                                       | {"exigir_al_dia": form.get("exigir_al_dia") == "1"})
    except ValueError as e:
        return RedirectResponse("/postulantes/convocatorias?error=" + quote(str(e)), status_code=303)
    return RedirectResponse("/postulantes/convocatorias?ok=" + quote("Reglas de firmas guardadas"), status_code=303)


def _datos_form(form) -> dict:
    tipos, nombres = form.getlist("h_tipo"), form.getlist("h_nombre")
    desdes, hastas, notas = form.getlist("h_desde"), form.getlist("h_hasta"), form.getlist("h_nota")
    if not (len(tipos) == len(nombres) == len(desdes) == len(hastas) == len(notas)):
        raise ValueError("El cronograma llegó incompleto. Vuelve a cargar la página.")
    return {"nombre": form.get("nombre"), "anio": form.get("anio"), "publicada": form.get("publicada") == "1",
            "correos_envio": [str(x) for x in form.getlist("correo_envio")], "nota_web": form.get("nota_web"),
            "periodo_cuota": form.get("periodo_cuota"), "fecha_ingreso": form.get("fecha_ingreso"),
            "hitos": [{"tipo": t, "nombre": n, "desde": a, "hasta": b, "nota": o}
                      for t, n, a, b, o in zip(tipos, nombres, desdes, hastas, notas)]}


@router.post("/postulantes/convocatorias/guardar")
async def guardar_ruta(request: Request):
    form = await request.form()
    cid = str(form.get("id") or "")
    try:
        guardar(_datos_form(form), cid, _usuario(request))
    except ValueError as e:
        return _volver("/postulantes/convocatorias", error=str(e))
    catalogos.invalidar()
    return _volver("/postulantes/convocatorias", ok="Cronograma guardado." if cid else "Convocatoria creada.")


@router.post("/postulantes/convocatorias/{cid}/siguiente")
def siguiente_ruta(request: Request, cid: str):
    try:
        nuevo = copiar_siguiente(cid, _usuario(request))
    except ValueError as e:
        return _volver("/postulantes/convocatorias", error=str(e))
    from urllib.parse import quote
    return RedirectResponse(f"/postulantes/convocatorias?editar={nuevo}&ok="
                            + quote("Creada con las fechas un año después: revisa los días y publícala."), status_code=303)


@router.post("/postulantes/convocatorias/{cid}/eliminar")
def eliminar_ruta(request: Request, cid: str):
    from webapp import auth
    if not auth.puede_req(request, "postulantes.convocatorias"):
        return _volver("/postulantes/convocatorias", error="No tienes permiso para eliminar convocatorias. "
                                                           "Pídeselo a un administrador.")
    if db.postulantes.count_documents({"convocatoria_id": cid}):
        return _volver("/postulantes/convocatorias", error="Tiene postulaciones: pásalas a otra convocatoria antes de eliminarla.")
    if ObjectId.is_valid(cid):
        convocatorias_col.delete_one({"_id": ObjectId(cid)})
    return _volver("/postulantes/convocatorias", ok="Convocatoria eliminada.")


# ── Para la persona, en la página web (Mi cuenta) ───────────────────────────────

# Cómo ve la persona cada etapa (sin la jerga interna del equipo).
ETAPAS_PARA_LA_PERSONA = {
    "consulta":   "Recibimos tu interés. Completa tu solicitud, tu CV y tus documentos en línea, desde tu postulación.",
    "documentos": "Estamos recibiendo tus documentos. Si te faltan las firmas de tus proponentes, invítalos desde tu postulación.",
    "evaluacion": "Tu expediente está completo: lo evalúa el Comité Calificador.",
    "aprobado":   "¡Fuiste admitido! Te escribiremos para el pago de las cuotas y la ceremonia de incorporación.",
    "socio":      "Ya eres asociado de IPIDET.",
    "desistio":   "Tu postulación quedó cerrada. Puedes volver a postular en la próxima convocatoria.",
    "rechazado":  "Tu postulación no fue admitida en esta convocatoria.",
}


def de_la_persona(email: str, hoy: str | None = None) -> dict | None:
    """La postulación más reciente de quien tiene ese correo (por su ficha de Público), para Mi cuenta:
    etapa explicada, entrevista y cronograma de su convocatoria. Solo lectura."""
    email = (email or "").strip().lower()
    from webapp import db as pdb
    ficha = pdb.ficha_publico_de(email, {"_id": 1})
    if not ficha:
        return None
    p = db.postulantes.find_one({"prospecto_id": str(ficha["_id"])}, sort=[("created_at", -1)])
    if not p:
        return None
    conv = por_id(p.get("convocatoria_id") or "")
    texto = ETAPAS_PARA_LA_PERSONA.get(p.get("etapa"), "")
    if p.get("etapa") in ("consulta", "documentos") and not conv:
        texto = "Quedaste registrado para la próxima convocatoria: te escribiremos cuando abra la recepción de postulaciones."
    return {"etapa": p.get("etapa"), "texto": texto,
            "abierta": p.get("etapa") in catalogos.ETAPAS_POSTULANTE_ABIERTAS,
            "entrevista": {"fecha": p.get("entrevista_fecha") or "", "hora": p.get("entrevista_hora") or ""},
            "conv": conv if conv and conv.get("publicada") else None,
            "estado": estado(conv, hoy) if conv and conv.get("publicada") else None}
