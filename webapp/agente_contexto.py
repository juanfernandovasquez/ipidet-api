"""
Contexto que lee el agente de correos para responder.

El conocimiento se arma en dos niveles:
- FUENTES AUTORIZADAS (`fuentes_autorizadas()`): FAQs marcadas «puede responderse sola», eventos
  con «usar en el agente» y los datos de contacto de la organización. Cada una lleva un id
  (faq:<id>, evento:<id>, org). Una respuesta solo puede salir sin revisión si se apoya
  únicamente en estas fuentes (lo verifica agente_correo, no el modelo).
- VIGENTE HOY (`agente_saber.vigente`): trámites y precios según la plataforma. Es apoyo, pero manda sobre una
  FAQ antigua que diga otra cosa.
- CONTEXTO DE APOYO: FAQs sin autorizar, cuotas, comunicaciones, campañas, cronograma e
  información adicional. Sirve para que el borrador sea útil, pero nunca para enviar solo.

Los eventos sin «usar en el agente» no se incluyen en ningún nivel: están a medio cargar.
`remitente(...)` arma lo que se sabe de quien escribe (siempre es contexto de apoyo).
"""
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from config import catalogos
from config.mongo_client import db
from gmail.client import html_a_texto, sin_citas
from webapp import agente_db, agente_saber

logger = logging.getLogger(__name__)

_LIMA = timezone(timedelta(hours=-5))
_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


def hoy_lima() -> datetime:
    return datetime.now(_LIMA)


def fecha_lima(valor, formato: str = "%Y-%m-%d") -> str:
    """Fecha de MongoDB (sin zona = UTC) o de Gmail, en hora de Lima."""
    if not isinstance(valor, datetime):
        return str(valor or "")[:10]
    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(_LIMA).strftime(formato)


def _texto(valor, limite: int = 1500) -> str:
    texto = str(valor or "").strip()
    if "<" in texto and ">" in texto:
        texto = html_a_texto(texto)
    texto = re.sub(r"\s+\n", "\n", texto)
    return texto if len(texto) <= limite else texto[:limite].rstrip() + "…"


def _sin_vacios(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


# ── Fuentes autorizadas ────────────────────────────────────────────────────────

def _enlaces_evento(e: dict, proximo: bool, hoy: str) -> dict:
    """El agente respeta los permisos de la web: solo da el enlace de una grabación abierta a todos, y
    no da el registro externo de un evento que se cobra (se saltaría el pago)."""
    from webapp.sitio import config as sitio_cfg, eventos as sitio_ev
    datos: dict = {}
    if proximo:
        if e.get("inscripcion_web"):
            if sitio_cfg.publicada():
                datos["link_inscripcion"] = f"{sitio_cfg.cargar()['url_base'].rstrip('/')}/eventos/{e['_id']}"
        elif e.get("cobro") != "pago":
            datos["link_inscripcion"] = e.get("link_registro")
    partes = sitio_ev.grabaciones_de(e)
    if partes:
        nivel = sitio_ev.nivel_vigente(e, hoy)
        if (e.get("grabacion_desde") or "") > hoy or nivel == "oculta":
            datos["grabacion"] = "Todavía no está disponible. No enviar enlaces."
        elif nivel == "publico":
            datos["grabaciones"] = [{"titulo": p["titulo"], "enlace": p["url"]} for p in partes]
        else:
            # Depende de quién escribe: ver_evento dice si esa persona puede verla y, si puede, trae los enlaces.
            datos["grabacion"] = (f"Hay grabación ({len(partes)} parte{'s' if len(partes) > 1 else ''}). Quién puede "
                                  f"verla: {sitio_ev.NIVELES[nivel]}. Para saber si quien escribe puede verla y obtener "
                                  f"los enlaces, usa ver_evento con el id de este evento.")
    return datos


def _evento_como_fuente(e: dict, hoy: str) -> dict:
    cupo = e.get("cupo_max")
    inscritos = len(e.get("inscritos") or []) + len(e.get("zoom_registrants") or [])
    proximo = (e.get("fecha") or "") >= hoy
    return _sin_vacios({
        "titulo": e.get("titulo"),
        "fecha": e.get("fecha"),
        "hora": e.get("hora"),
        "ya_se_realizo": not proximo,
        "modalidad": e.get("modalidad"),
        "lugar": e.get("lugar"),
        "precio": e.get("precio"),
        "inscripcion_hasta": e.get("fecha_limite_inscripcion"),
        **_enlaces_evento(e, proximo, hoy),
        "cupos_libres": max(0, int(cupo) - inscritos) if str(cupo or "").isdigit() and proximo else None,
        "descripcion": _texto(e.get("descripcion"), 1500),
        "expositores": [
            _sin_vacios({"nombre": x.get("nombre"), "cargo": x.get("titulo"), "institucion": x.get("empresa")})
            for x in e.get("expositores") or []
        ],
        "informacion_para_consultas": _texto(e.get("agente_info"), 3000),
        "preguntas_y_respuestas": [{"pregunta": f["pregunta"], "respuesta": f["respuesta"]}
                                   for f in e.get("agente_faqs") or []],
        "invitacion_enviada": _texto(e.get("email_cuerpo"), 1500) if proximo else None,
    })


def fuentes_autorizadas(valores: dict | None = None) -> dict[str, dict]:
    """{id: {"titulo", "datos"}} — lo único en que puede basarse una respuesta que sale sola."""
    valores = agente_saber.marcadores() if valores is None else valores
    fuentes: dict[str, dict] = {}
    org = catalogos.get_organizacion()
    fuentes["org"] = {"titulo": "Datos de contacto de IPIDET",
                      "datos": _sin_vacios({k: org.get(k) for k in ("email", "web", "telefono", "ciudad")})}
    for f in db.faqs.find({"active": True, "autorizada": True}):
        respuesta, _ = agente_saber.rellenar(f.get("answer"), valores)   # un dato sin valor queda [COMPLETAR]: no sale solo
        fuentes[f"faq:{f['_id']}"] = {"titulo": f.get("question", ""),
                                     "datos": {"categoria": f.get("category"), "pregunta": f.get("question"),
                                               "respuesta": _texto(respuesta, 3000)}}
    hoy = hoy_lima().strftime("%Y-%m-%d")
    hace_90 = (hoy_lima() - timedelta(days=90)).strftime("%Y-%m-%d")
    for e in db.eventos_ipidet.find({"usar_en_agente": True, "estado": {"$ne": "cancelado"},
                                     "fecha": {"$gte": hace_90}}).sort("fecha", 1):
        fuentes[f"evento:{e['_id']}"] = {"titulo": e.get("titulo", ""), "datos": _evento_como_fuente(e, hoy)}
    # Cronograma de admisión publicado (lo cargó y publicó el equipo en Postulantes → Cronograma)
    from webapp import convocatorias
    conv = convocatorias.como_fuente(hoy)
    if conv:
        fuentes[conv["id"]] = {"titulo": conv["titulo"], "datos": conv["datos"]}
    return fuentes


# ── Contexto de apoyo (solo borradores) ────────────────────────────────────────

def _comunicaciones() -> dict:
    desde = datetime.now(timezone.utc) - timedelta(days=45)
    enviadas = [
        _sin_vacios({"fecha": fecha_lima(d.get("fecha")), "asunto": d.get("asunto"), "campania": d.get("campania"),
                     "texto": _texto(d.get("cuerpo"), 900)})
        for d in db.comunicaciones.find({"fecha": {"$gte": desde}}, {"fecha": 1, "asunto": 1, "campania": 1, "cuerpo": 1})
        .sort("fecha", -1).limit(10)
    ]
    campanas = [
        _sin_vacios({"fecha": fecha_lima(d.get("created_at")), "asunto": d.get("asunto"), "texto": _texto(d.get("cuerpo"), 900)})
        for d in db.campanas.find({"created_at": {"$gte": desde}}, {"created_at": 1, "asunto": 1, "cuerpo": 1})
        .sort("created_at", -1).limit(5)
    ]
    programadas = [
        _sin_vacios({"fecha_envio": str(d.get("fecha_envio") or "")[:16], "asunto": d.get("asunto"),
                     "texto": _texto(d.get("cuerpo"), 600)})
        for d in db.comunicaciones_programadas.find({"estado": "pendiente"}).sort("fecha_envio", 1).limit(5)
    ]
    return {"enviadas_ultimos_45_dias": enviadas, "campanas": campanas, "programadas": programadas}


def _cronograma() -> list:
    hoy = hoy_lima().strftime("%Y-%m-%d")
    en_30 = (hoy_lima() + timedelta(days=30)).strftime("%Y-%m-%d")
    return [
        _sin_vacios({"fecha": d.get("fecha_planificada"), "plataforma": d.get("plataforma"),
                     "titulo": d.get("titulo"), "descripcion": _texto(d.get("descripcion"), 300)})
        for d in db.redes_cronograma.find({"fecha_planificada": {"$gte": hoy, "$lte": en_30},
                                           "estado": {"$nin": ["cancelado", "borrador"]}}).sort("fecha_planificada", 1).limit(15)
    ]


def _apoyo(valores: dict) -> dict:
    cfg = catalogos.get_agente_config()
    return {
        "descripcion_de_ipidet": catalogos.get_alianzas_config().get("perfil", ""),
        "informacion_del_equipo": cfg.get("informacion_adicional") or "",
        "faqs_sin_autorizar": [{"id": f"faq:{f['_id']}", "pregunta": f.get("question"), "respuesta": _texto(agente_saber.rellenar(f.get("answer"), valores)[0], 2000),
                                "actualizada": fecha_lima(f.get("updated_at"))}
                               for f in db.faqs.find({"active": True, "autorizada": {"$ne": True}}).limit(60)],
        "comunicaciones": _comunicaciones(),
        "cronograma_de_redes": _cronograma(),
        "cuentas_de_ipidet_para_pagar": _cuentas(),
    }


def _cuentas() -> list[str]:
    """Cuentas de IPIDET y consejo. Apoyo, no fuente autorizada: un número de cuenta siempre lo revisa el equipo."""
    from webapp.sitio import pagos
    return pagos.texto_cuentas()


def conocimiento() -> tuple[str, dict[str, dict]]:
    """(texto para el prompt de sistema, fuentes autorizadas). Igual para todos los correos del día."""
    valores = agente_saber.marcadores()
    fuentes = fuentes_autorizadas(valores)
    texto = (
        f"Fecha de hoy: {hoy_lima():%Y-%m-%d} ({_DIAS[hoy_lima().weekday()]}).\n\n"
        "FUENTES AUTORIZADAS (cada una con su id; cítalas en fuentes_usadas):\n"
        + json.dumps({k: v["datos"] for k, v in fuentes.items()}, ensure_ascii=False, indent=1, default=str)
        + "\n\nVIGENTE HOY SEGÚN LA PLATAFORMA (trámites, precios y enlaces al día; no autorizado, pero si una FAQ o "
          "un correo anterior dice algo distinto, vale esto):\n"
        + json.dumps(agente_saber.vigente(valores), ensure_ascii=False, indent=1, default=str)
        + "\n\nCONTEXTO DE APOYO (no autorizado: si lo usas, la respuesta irá a revisión del equipo):\n"
        + json.dumps(_apoyo(valores), ensure_ascii=False, indent=1, default=str)
    )
    return texto, fuentes


# ── Remitente ──────────────────────────────────────────────────────────────────

def cuenta_del_socio(member_id: str) -> dict:
    """Resumen de SOLO LECTURA del estado de cuenta de un socio, para el borrador del agente.

    Lo mínimo para responder «¿estoy al día?»: estado de cada período de cobro, saldo, cuotas
    pendientes y si tiene comprobante. Nada de DNI, teléfonos, otros correos ni datos de terceros.
    Esta función solo lee: el agente nunca escribe en members ni en payments."""
    from webapp import db as pdb, variables_correo as vc
    socio = pdb.members_col.find_one({"member_id": member_id}, {"estado": 1, "tipo_socio": 1}) or {}
    periodos = set(catalogos.get_periodos_cobro()) | {catalogos.get_periodo_actual()}
    cache: dict = {}
    pagos = []
    docs = list(pdb.payments_col.find({"member_id": member_id, "periodo": {"$in": sorted(periodos)}}).sort("periodo", -1))
    comprobantes = pdb.detalle_comprobantes_de_pagos(docs) if docs else {}
    for p in docs:
        estado = p.get("estado") or ""
        fila = {"periodo": p.get("periodo"),
                "estado": catalogos.ESTADOS_PAGO.get(estado, (estado,))[0],
                "saldo_pendiente_soles": vc.saldo_de_pago(p, cache) if estado in vc.ESTADOS_CON_DEUDA else 0,
                "tiene_comprobante": bool(p.get("comprobante_id") or p.get("num_comprobante"))}
        emitidos = [f"{c.get('tipo') or 'comprobante'} {c['numero']} del {c.get('fecha_emision') or 's/f'}"
                    for c in (e.get("comprobante") or {} for e in comprobantes.get(str(p["_id"]), []))
                    if c.get("numero") and c.get("estado") == "emitido"]
        if emitidos:
            fila["comprobantes"] = sorted(set(emitidos))
        empresa = pdb.a_cargo_de_empresa(p)
        if empresa:   # la factura al crédito es de su empresa: el socio no tiene que pagar nada
            fila["a_cargo_de_su_empresa"] = (f"Lo paga {empresa['empresa'] or 'su empresa'}: factura al crédito "
                                             f"{empresa['numero']} emitida a la empresa, todavía por cobrar.")
        pendientes = [{"cuota": c.get("numero"), "monto_soles": c.get("monto"), "vence": c.get("fecha_venc")}
                      for c in p.get("cuotas") or [] if c.get("estado") != "pagado"]
        if pendientes:
            fila["cuotas_pendientes"] = pendientes
        pagos.append(fila)
    return {"aviso": "Datos de la cuenta de quien escribe (verificado por su email). Solo para el borrador: "
                     "el equipo lo revisa antes de enviar.",
            "estado_del_socio": catalogos.ESTADOS_SOCIO.get(socio.get("estado"), socio.get("estado") or ""), "tipo_socio": socio.get("tipo_socio") or "",
            "pagos_por_periodo": pagos,
            "medios_de_pago": catalogos.get_catalogo("medios_pago"),
            "cuentas_de_ipidet": _cuentas()}


def _tramites_del_remitente(email: str, prospecto_id: str) -> dict:
    """Postulación e inscripciones de quien escribe, lo mismo que ve en Mi cuenta. Solo lectura."""
    from webapp import convocatorias
    datos: dict = {}
    mia = convocatorias.de_la_persona(email)
    if mia:
        p = db.postulantes.find_one({"prospecto_id": prospecto_id}, {"requisitos": 1, "etapa": 1}, sort=[("created_at", -1)]) or {}
        hechos = p.get("requisitos") or {}
        datos["postulacion"] = _sin_vacios({
            "situacion": mia["texto"], "sigue_abierta": mia["abierta"], "entrevista": _sin_vacios(mia["entrevista"]),
            "requisitos_que_faltan": [r.get("corto") or r.get("label") for r in catalogos.get_catalogo("requisitos_admision")
                                      if not (hechos.get(r["id"]) or {}).get("hecho")] if mia["abierta"] and p.get("etapa") != "aprobado" else []})
    ordenes = list(db.web_ordenes.find({"email": email}, {"descripcion": 1, "estado": 1, "evento_fecha": 1, "created_at": 1})
                   .sort("created_at", -1).limit(5))
    if ordenes:
        datos["inscripciones_y_pagos_en_la_pagina_web"] = [
            _sin_vacios({"que": o.get("descripcion"), "estado": o.get("estado"), "fecha_del_evento": o.get("evento_fecha"),
                         "registrado": fecha_lima(o.get("created_at"))}) for o in ordenes]
    return datos


def remitente(correo: dict, hilo: list[dict]) -> tuple[dict, dict]:
    """(contexto para Claude, vínculos para la plataforma: member_id / prospecto_id).

    Si quien escribe es socio por su email exacto, Gmail verificó que el correo viene de ese dominio
    y la configuración lo permite (`datos_socio_en_borradores`), Claude recibe el resumen de solo
    lectura de SU cuenta (cuenta_del_socio). Nunca de otra persona, ni por coincidencia de nombre.
    Lo que use de ahí queda en borrador: el envío automático lo bloquea el código.
    """
    email = correo.get("de_email", "")
    vinculos: dict = {}
    socio = agente_db.buscar_socio_por_email(email)
    contexto: dict = {"email": email, "nombre_visible": correo.get("de_nombre", ""),
                      "es_socio_de_ipidet": bool(socio and socio.get("estado") == "activo")}
    if socio and socio.get("estado") != "activo":     # retirado del padrón: sin datos de cuenta y siempre lo ve el equipo
        vinculos.update(member_id=socio["member_id"], exasociado=True)
        contexto["fue_asociado"] = ("Fue asociado y hoy no lo es: no tiene los beneficios de asociado. No afirmes por qué ni cuándo salió; "
                                    "si quiere volver o pregunta por su situación, dile que el equipo revisará su caso.")
    elif socio:
        vinculos["member_id"] = socio["member_id"]
        if catalogos.get_agente_config().get("datos_socio_en_borradores", True):
            if correo.get("remitente_verificado"):
                try:
                    contexto["cuenta_del_remitente"] = cuenta_del_socio(socio["member_id"])
                    vinculos["uso_cuenta_socio"] = True
                except Exception:
                    logger.exception("No se pudo leer la cuenta del socio %s", socio["member_id"])
            else:
                contexto["cuenta_del_remitente"] = (
                    "No disponible: no se pudo verificar que el correo venga de su dirección. "
                    "No afirmes nada sobre su cuenta.")
    else:
        posible = agente_db.buscar_socio_por_nombre(correo.get("de_nombre", ""))
        if posible:
            vinculos["posible_member_id"] = posible["member_id"]

    if not socio:
        from webapp import asistentes
        suyos = asistentes.de_quien(email)
        if suyos:
            vinculos["asistente_de"] = [m["member_id"] for m in suyos]
            contexto["es_asistente_de"] = {
                "asociados": [f"{m.get('nombres', '')} {m.get('apellidos', '')}".strip() for m in suyos],
                "como_atenderla": "Escribe por esos asociados, que la registraron como su asistente. No invites a asociarse ni digas que no es "
                                  "asociada. No afirmes nada de la cuenta de ellos (cuotas, pagos): deja [COMPLETAR] si hace falta."
                                  + (" Puede ver sus cuotas y comprobantes, pagar e inscribirlos a eventos entrando a la página web con este correo."
                                     if any((m.get("asistente") or {}).get("acceso") for m in suyos) else "")}

    prospecto = agente_db.buscar_prospecto(email)
    if prospecto:
        vinculos["prospecto_id"] = prospecto["prospecto_id"]
    # Sus propios trámites, con la misma condición que la cuenta del socio: remitente verificado por Gmail.
    if correo.get("remitente_verificado") and catalogos.get_agente_config().get("datos_socio_en_borradores", True):
        try:
            propios = _tramites_del_remitente(email.strip().lower(), (prospecto or {}).get("prospecto_id", ""))
        except Exception:
            logger.exception("No se pudieron leer los trámites de quien escribe")
            propios = {}
        if propios:
            contexto["tramites_del_remitente"] = propios
            vinculos["tramites_propios"] = True

    previos = agente_db.historial_remitente(email, excluir_id=correo.get("_id"))
    if previos:
        contexto["correos_previos_a_la_cola"] = [
            _sin_vacios({"fecha": fecha_lima(p.get("fecha")), "asunto": p.get("asunto"), "resumen": p.get("resumen"),
                         "estado": p.get("estado"), "respuesta_enviada": _texto(p.get("respuesta_enviada"), 500)})
            for p in previos
        ]

    if hilo:
        contexto["mensajes_anteriores_del_hilo"] = [
            {"fecha": fecha_lima(m.get("fecha"), "%Y-%m-%d %H:%M"), "de": m.get("de"),
             "texto": _texto(sin_citas(m.get("cuerpo") or ""), 1500)}
            for m in hilo
        ]
    return contexto, vinculos
