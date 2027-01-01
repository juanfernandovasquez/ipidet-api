"""
Un evento visto de punta a punta: qué falta, a cuántos llegó, qué dinero movió y qué correos salieron sobre él.

Todo se calcula al abrir, por llaves (evento_id, member_id); nada se guarda. También arma los mensajes del evento
(invitación, recordatorio, gracias, grabación) con los datos de su ficha: los usa Comunicaciones, que es la única que envía.
"""
from datetime import date, datetime, timedelta, timezone
from html import escape

from bson import ObjectId

from config import catalogos
from webapp import db as pdb
from webapp import variables_correo as vcorreo
from webapp.convocatorias import fecha_larga
from webapp.sitio import config as sitio_config, eventos as sitio_eventos

TIPOS_MENSAJE = [("invitacion", "Invitación"), ("recordatorio", "Recordatorio"), ("gracias", "Gracias por asistir"),
                 ("grabacion", "La grabación ya está disponible"), ("propio", "El correo guardado en su ficha")]

_CAMPOS_LISTA = {"titulo": 1, "fecha": 1, "hora": 1, "lugar": 1, "modalidad": 1, "estado": 1, "descripcion": 1, "expositores": 1, "cupo_max": 1,
                 "flyer_url": 1, "portada_web_id": 1, "publicar_web": 1, "inscripcion_web": 1, "link_registro": 1, "link_zoom": 1, "cobro": 1,
                 "precio": 1, "precio_socio": 1, "precio_publico": 1, "tipo_evento": 1, "checklist": 1, "usar_en_agente": 1, "link_grabacion": 1,
                 "grabaciones_extra": 1, "zoom_webinar_id": 1, "zoom_synced_at": 1, "fecha_limite_inscripcion": 1, "origen": 1,
                 "inscritos.asistio": 1, "inscritos.member_id": 1, "zoom_registrants.asistio": 1}


# ── Mensajes ──

def _enlace_inscripcion(ev: dict) -> str:
    """Dónde se inscribe quien recibe el correo. Nunca el enlace de la sesión de Zoom: ese va solo a los inscritos."""
    if ev.get("inscripcion_web") and sitio_eventos.publicable(ev):
        url = vcorreo._url_web(f"/eventos/{ev['_id']}")
        if url:
            return url
    return sitio_config.url_segura(ev.get("link_registro") or "") or ""


def _datos(ev: dict) -> str:
    filas = [("Fecha", fecha_larga(ev["fecha"]) if ev.get("fecha") else ""), ("Hora", ev.get("hora")),
             ("Modalidad", {"virtual": "Virtual", "presencial": "Presencial", "hibrido": "Presencial y virtual"}.get(ev.get("modalidad") or "", "")),
             ("Lugar", ev.get("lugar")), ("Precio", sitio_eventos.texto_precio(ev))]
    return "<p>" + "<br>".join(f"<strong>{k}:</strong> {escape(str(v))}" for k, v in filas if v) + "</p>"


def _expositores(ev: dict) -> str:
    filas = [", ".join(x for x in (e.get("nombre"), e.get("titulo"), e.get("empresa")) if x)
             for e in ev.get("expositores") or [] if e.get("nombre") and e.get("confirmado")]
    return f"<p><strong>{'Exponen' if len(filas) > 1 else 'Expone'}:</strong></p><ul>" + "".join(f"<li>{escape(f)}</li>" for f in filas) + "</ul>" if filas else ""


def _boton(url: str, texto: str) -> str:
    return (f'<p><a href="{escape(url, quote=True)}" style="display:inline-block;background:#2f6b36;color:#ffffff;text-decoration:none;'
            f'padding:11px 20px;border-radius:8px;font-weight:bold">{escape(texto)}</a></p>')


def mensaje(ev: dict, tipo: str, publico: bool = False) -> dict:
    """{asunto, cuerpo, aviso}: el correo ya redactado con lo que dice la ficha. Lo que falta queda en [COMPLETAR: …]."""
    titulo, t = ev.get("titulo") or "", escape(ev.get("titulo") or "")
    hola = "<p>Hola, {{nombre}}:</p>" if publico else "<p>Hola, {{nombre_corto}}:</p>"
    firma = f"<p>Saludos,<br>{escape(catalogos.get_organizacion().get('nombre_corto') or 'IPIDET')}</p>"
    flyer = ev.get("flyer_url") or ""
    if flyer.startswith("/"):   # los correos necesitan la dirección completa
        flyer = (sitio_config.cargar().get("url_base") or "").rstrip("/").removesuffix("/web") + flyer
    imagen = f'<p><img src="{escape(flyer, quote=True)}" alt="{t}" style="max-width:100%;height:auto"></p>' if flyer.startswith("https://") else ""
    inscribirse, aviso = _enlace_inscripcion(ev), ""
    boton = _boton(inscribirse, "Inscribirme") if inscribirse else "<p>Inscríbete aquí: [COMPLETAR: enlace de inscripción]</p>"

    if tipo == "propio" and (ev.get("email_cuerpo") or ev.get("email_asunto")):
        datos = {"evento_titulo": titulo, "evento_fecha": fecha_larga(ev["fecha"]) if ev.get("fecha") else "", "evento_hora": ev.get("hora") or "",
                 "evento_lugar": ev.get("lugar") or "", "flyer_url": flyer}
        asunto, cuerpo = ev.get("email_asunto") or titulo, ev.get("email_cuerpo") or ""
        for k, v in datos.items():
            asunto, cuerpo = asunto.replace("{{" + k + "}}", v), cuerpo.replace("{{" + k + "}}", escape(v, quote=True))
        return {"asunto": asunto, "cuerpo": cuerpo, "aviso": "Es el correo guardado en la ficha del evento."}
    if tipo == "recordatorio":
        asunto = f"Recordatorio: {titulo}"
        cuerpo = (f"{hola}<p>Te recordamos nuestro próximo evento, <strong>{t}</strong>.</p>{_datos(ev)}"
                  f"<p>Si ya te inscribiste, usa el enlace de acceso que recibiste. Si aún no, todavía estás a tiempo:</p>{boton}{firma}")
        aviso = "El enlace de la sesión no va en este correo: cada inscrito tiene el suyo."
    elif tipo == "gracias":
        asunto = f"Gracias por acompañarnos: {titulo}"
        cuerpo = f"{hola}<p>Gracias por participar en <strong>{t}</strong>. Nos alegró contar contigo.</p>"
        if publico:
            admision = vcorreo._url_web("/admision")
            cuerpo += "<p>Si quieres seguir de cerca estos temas, puedes ser parte de IPIDET.</p>" + (_boton(admision, "Conocer cómo asociarme") if admision else "")
        cuerpo += firma
        aviso = "Elige en «A quién» el evento y «Asistieron»."
    elif tipo == "grabacion":
        asunto = f"Ya puedes ver la grabación: {titulo}"
        url = vcorreo._url_web(f"/grabaciones/{ev['_id']}") if ev.get("link_grabacion") else ""
        cuerpo = (f"{hola}<p>La grabación de <strong>{t}</strong> ya está disponible en nuestra página web. Ingresa con tu correo para verla.</p>"
                  + (_boton(url, "Ver la grabación") if url else "<p>[COMPLETAR: enlace de la grabación]</p>") + firma)
        nivel = sitio_eventos.NIVELES.get(sitio_eventos.nivel_vigente(ev), "")
        aviso = f"Hoy la grabación la ve: {nivel}." if ev.get("link_grabacion") else "Este evento aún no tiene grabación cargada."
    else:
        asunto = f"Invitación: {titulo}"
        cuerpo = (f"{hola}<p>Te invitamos a <strong>{t}</strong>.</p>{imagen}"
                  + (f"<p>{escape(ev['descripcion'])}</p>" if ev.get("descripcion") else "") + _datos(ev) + _expositores(ev) + boton + firma)
        aviso = "Escrito con los datos de la ficha del evento. Si cambias la ficha, vuelve a cargarlo."
    return {"asunto": asunto, "cuerpo": cuerpo, "aviso": aviso}


# ── Qué falta ──

def _tareas(ev: dict, correos: int | None = None) -> list[dict]:
    """Lo que necesita el evento según su momento: [{texto, hecho, parte}]. Solo lo que la ficha puede comprobar por sí misma."""
    hoy = str(date.today())
    if (ev.get("fecha") or "") >= hoy:
        exp = [e for e in ev.get("expositores") or [] if e.get("nombre")]
        filas = [("Hora y lugar o modalidad", bool(ev.get("hora") and (ev.get("lugar") or ev.get("modalidad"))), "datos"),
                 ("Descripción", bool(ev.get("descripcion")), "datos"),
                 ("Precio o «Gratuito»", bool(sitio_eventos.texto_precio(ev)), "web"),
                 ("Expositores confirmados", bool(exp) and all(e.get("confirmado") for e in exp), "datos"),
                 ("Flyer", bool(ev.get("flyer_url")), "difusion"),
                 ("Visible en la página web", sitio_eventos.publicable(ev), "web"),
                 ("Forma de inscribirse", bool(ev.get("inscripcion_web") or ev.get("link_registro")), "web"),
                 ("El agente de correos puede responder sobre él", bool(ev.get("usar_en_agente")), "difusion")]
        if correos is not None:
            filas.append(("Invitación enviada", correos > 0, "difusion"))
    else:
        regs = [*(ev.get("inscritos") or []), *(ev.get("zoom_registrants") or [])]
        filas = [("Asistencia registrada", any(r.get("asistio") is not None for r in regs), "inscritos"),
                 ("Grabación cargada", bool(ev.get("link_grabacion")), "web")]
    return [{"texto": t, "hecho": h, "parte": p} for t, h, p in filas]


def _dias(fecha: str) -> int | None:
    try:
        return (date.fromisoformat(fecha) - date.today()).days
    except (TypeError, ValueError):
        return None


def proximos() -> list[dict]:
    """Los eventos por venir, con su avance y lo que les falta (una sola consulta)."""
    salida = []
    for ev in pdb.eventos_col.find({"estado": "activo", "fecha": {"$gte": str(date.today())}}, _CAMPOS_LISTA).sort([("fecha", 1), ("hora", 1)]).limit(12):
        tareas = _tareas(ev)
        salida.append({"_id": str(ev["_id"]), "titulo": ev.get("titulo") or "", "fecha": ev["fecha"], "hora": ev.get("hora") or "", "lugar": ev.get("lugar") or "",
                       "dias": _dias(ev["fecha"]), "inscritos": len(ev.get("inscritos") or []) + len(ev.get("zoom_registrants") or []),
                       "cupo": ev.get("cupo_max"), "hechas": sum(t["hecho"] for t in tareas), "total": len(tareas),
                       "faltan": [t for t in tareas if not t["hecho"]]})
    return salida


def por_cerrar(dias: int = 45) -> list[dict]:
    """Eventos realizados hace poco a los que aún les falta cerrar algo (asistencia o grabación)."""
    desde, hoy = str(date.today() - timedelta(days=dias)), str(date.today())
    salida = []
    for ev in pdb.eventos_col.find({"estado": {"$ne": "cancelado"}, "fecha": {"$gte": desde, "$lt": hoy}, "origen.wp_id": {"$exists": False}},
                                   _CAMPOS_LISTA).sort("fecha", -1):
        faltan = [t for t in _tareas(ev) if not t["hecho"]]
        if faltan:
            salida.append({"_id": str(ev["_id"]), "titulo": ev.get("titulo") or "", "fecha": ev["fecha"], "faltan": faltan})
    return salida


def resumen(ev: dict, web: dict, acceso) -> dict:
    """Lo que muestra la pestaña Resumen. `acceso(seccion)` dice si quien mira puede ver Egresos o Comunicaciones."""
    eid = str(ev["_id"])
    regs = [*(ev.get("inscritos") or []), *(ev.get("zoom_registrants") or [])]
    en_web = [o for o in web.get("ordenes") or [] if o.get("estado") == "confirmada"]
    miembros = {i.get("member_id") for i in ev.get("inscritos") or []}
    # Un socio que se inscribió en la web ya está en `inscritos`: no se cuenta dos veces.
    solo_web = [o for o in en_web if not o.get("member_id") or o["member_id"] not in miembros]
    correos = list(pdb.comunicaciones_col.find({"evento_id": eid}, {"asunto": 1, "fecha": 1, "total_enviados": 1, "filtros.modo": 1}).sort("fecha", -1)) \
        if acceso("comunicaciones") else None
    programados = list(pdb.programados_col.find({"evento_id": eid, "estado": "pendiente"}, {"asunto": 1, "fecha_envio": 1, "destinatarios_count": 1})) \
        if acceso("comunicaciones") else []
    for c in [*(correos or []), *programados]:
        c["_id"] = str(c["_id"])
    gastos = None
    if acceso("egresos"):
        gastos = list(pdb._db.egresos.find({"evento_id": eid, "estado": {"$ne": "anulado"}}, {"numero": 1, "concepto": 1, "monto": 1, "estado": 1}).sort("numero", 1))
        for g in gastos:
            g["_id"] = str(g["_id"])
    tareas = _tareas(ev, None if correos is None else len(correos))
    asistentes = sum(1 for r in [*regs, *solo_web] if r.get("asistio"))
    total = len(regs) + len(solo_web)
    gastado = sum(float(g.get("monto") or 0) for g in gastos or [])
    return {"dias": _dias(ev.get("fecha")), "pasado": (ev.get("fecha") or "") < str(date.today()), "tareas": tareas, "faltan": sum(not t["hecho"] for t in tareas),
            "inscritos": total, "asistentes": asistentes, "pct": round(100 * asistentes / total) if total else None,
            "cobrado": web.get("cobrado") or 0, "gastos": gastos, "gastado": gastado, "resultado": (web.get("cobrado") or 0) - gastado,
            "correos": correos, "programados": programados}


# Lo que se repite de un evento a otro. Nunca la fecha, los inscritos, los enlaces de Zoom ni la grabación.
_SE_COPIA = ("titulo", "descripcion", "hora", "lugar", "modalidad", "cupo_max", "precio", "cobro", "precio_socio", "precio_publico", "tipo_afectacion",
             "tipo_evento", "inscripcion_web", "agente_info", "agente_faqs", "email_asunto", "email_cuerpo")


def duplicar(evento_id: str, fecha: str) -> str:
    """Un evento nuevo con lo que se repite del anterior. Nace sin publicar y sin que el agente lo use."""
    ev = pdb.eventos_col.find_one({"_id": ObjectId(evento_id)}, {c: 1 for c in _SE_COPIA}) if ObjectId.is_valid(evento_id or "") else None
    if not ev:
        raise ValueError("Ese evento ya no existe.")
    if str(date.fromisoformat(fecha)) < str(date.today()):   # ValueError si la fecha no es válida
        raise ValueError("Elige una fecha por venir.")
    return str(pdb.eventos_col.insert_one({
        "descripcion": "", "hora": "", "lugar": "", "cupo_max": None, **{c: ev[c] for c in _SE_COPIA if c in ev}, "fecha": fecha, "estado": "activo",
        "publicar_web": False, "usar_en_agente": False, "inscritos": [], "copiado_de": evento_id, "created_at": datetime.now(timezone.utc)}).inserted_id)
