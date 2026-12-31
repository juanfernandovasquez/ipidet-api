"""Consultas de SOLO LECTURA del agente de correos sobre toda la plataforma (decisión del usuario, 2026-11-28).

El agente las pide como herramientas (tool use) cuando el conocimiento del prompt no alcanza: socios, pagos,
comprobantes, eventos con sus grabaciones, Público y postulantes, empresas, productos, inscripciones de la web,
consejo y cuentas, y correos anteriores. Nada de esto escribe en la base, salvo `guardar_faq`.

Reglas que pone el código, no el modelo:
- Todo lo que sale de aquí es CONTEXTO DE APOYO: un borrador que usó una consulta nunca sale solo
  (`agente_correo._motivos_para_no_enviar_solo`). La revisión del equipo es la barrera.
- No se entrega DNI, fecha de nacimiento ni contraseñas, tampoco al equipo: no sirven para responder correos.
- Grabaciones: en un correo, el enlace solo llega si quien escribe puede verla según la web
  (`sitio.eventos.acceso`, con el remitente verificado por Gmail). En la conversación con el equipo, siempre.
- FAQs (lo único que puede escribir, y solo en la conversación con el equipo, nunca al leer un correo):
  crea o mejora FAQs SIN AUTORIZAR. Una FAQ autorizada no la cambia: deja la propuesta para que el equipo la apruebe.
"""
import json
import logging
import re
from datetime import datetime, timezone

from bson import ObjectId

from config import catalogos
from config.mongo_client import db

logger = logging.getLogger(__name__)

MAX_RESULTADO = 7000          # caracteres por respuesta de una herramienta
MAX_FILAS = 12
_RE_OID = re.compile(r"[0-9a-f]{24}")
_VOCALES = {"a": "[aáàä]", "e": "[eéèë]", "i": "[iíìï]", "o": "[oóòö]", "u": "[uúùü]", "n": "[nñ]"}


def _patron(palabra: str) -> str:
    """Regex sin distinguir tildes ni mayúsculas para una palabra escrita por el modelo."""
    base = re.sub(r"[áàä]", "a", re.sub(r"[éèë]", "e", re.sub(r"[íìï]", "i", re.sub(r"[óòö]", "o",
              re.sub(r"[úùü]", "u", palabra.lower())))))
    return "".join(_VOCALES.get(c, re.escape(c)) for c in base)


def _filtro_texto(texto: str, campos: list[str]) -> dict:
    """Cada palabra debe aparecer en alguno de los campos."""
    palabras = [p for p in re.split(r"\s+", (texto or "").strip()) if p][:6]
    if not palabras:
        return {}
    return {"$and": [{"$or": [{c: {"$regex": _patron(p), "$options": "i"}} for c in campos]} for p in palabras]}


def _limpio(valor):
    if isinstance(valor, ObjectId):
        return str(valor)
    if isinstance(valor, datetime):
        return valor.strftime("%Y-%m-%d %H:%M")
    if isinstance(valor, dict):
        return {k: _limpio(v) for k, v in valor.items() if v not in (None, "", [], {})}
    if isinstance(valor, list):
        return [_limpio(v) for v in valor]
    return valor


def _texto(valor, limite: int = 600) -> str:
    t = re.sub(r"\s+", " ", str(valor or "")).strip()
    return t if len(t) <= limite else t[:limite] + "…"


def _nombre(m: dict) -> str:
    return f"{(m.get('nombres') or '').strip()} {(m.get('apellidos') or '').strip()}".strip()


def _email_principal(m: dict) -> str:
    from webapp import db as pdb
    return pdb.correo_principal(m)


# ── Herramientas ──────────────────────────────────────────────────────────────

def _h(nombre: str, descripcion: str, propiedades: dict | None = None) -> dict:
    propiedades = propiedades or {}
    return {"name": nombre, "description": descripcion, "strict": True,
            "input_schema": {"type": "object", "additionalProperties": False,
                             "properties": propiedades, "required": list(propiedades)}}


_TEXTO = {"type": "string", "description": "Nombre, número, correo, RUC o palabras a buscar"}

HERRAMIENTAS_LECTURA = [
    _h("buscar_socios", "Busca en el padrón de socios por nombre, apellido, N.º de registro (IPIDET-0123), correo o "
       "centro de trabajo. Devuelve hasta 12 con su estado.", {"texto": _TEXTO}),
    _h("ficha_socio", "Ficha completa de un socio: datos, estado de pago de cada período (saldo, cuotas, "
       "comprobante), comprobantes, eventos a los que fue, cargos en el consejo y comentarios del equipo.",
       {"member_id": {"type": "string", "description": "Ejemplo: IPIDET-0123"}}),
    _h("buscar_eventos", "Busca eventos por título o tema, incluidos los pasados y los que aún no están "
       "habilitados para el agente. texto vacío = los más recientes.", {"texto": _TEXTO}),
    _h("ver_evento", "Todo sobre un evento: fecha, precios, modalidad, enlaces, expositores, inscritos, y sus "
       "grabaciones (cada parte con título y enlace) con quién puede verlas.",
       {"evento_id": {"type": "string", "description": "id de 24 caracteres (sin «evento:»)"}}),
    _h("buscar_comprobantes", "Busca boletas, facturas y notas de crédito por número, empresa, RUC, nombre o "
       "N.º de socio. Incluye forma de pago y cuotas de crédito.", {"texto": _TEXTO}),
    _h("buscar_publico", "Busca en Público (personas que no son socias: asistentes, interesados) por nombre, "
       "correo o empresa, con su estado y su proceso de admisión si postuló.", {"texto": _TEXTO}),
    _h("buscar_empresas", "Busca empresas registradas (nombre, razón social, RUC).", {"texto": _TEXTO}),
    _h("buscar_inscripciones_web", "Inscripciones y pagos informados desde la web, por correo, nombre o "
       "evento.", {"texto": _TEXTO}),
    _h("productos_y_precios", "Productos facturables activos: cuotas por período, eventos y sus precios."),
    _h("datos_de_ipidet", "Datos de IPIDET: contacto, redes, consejo directivo vigente, cuentas para pagar, "
       "medios de pago y período de cobro actual."),
    _h("buscar_correos", "Correos que ya pasaron por la cola (asunto, remitente, resumen y lo que se respondió), "
       "para ver cómo se atendió algo antes.", {"texto": _TEXTO}),
    _h("buscar_faqs", "Todas las FAQs activas (autorizadas o no) que coinciden con el texto.", {"texto": _TEXTO}),
    _h("buscar_biblioteca", "Publicaciones de la Biblioteca de la página web (revistas, libros, artículos, documentos) "
       "con su enlace si quien escribe puede verlas.", {"texto": _TEXTO}),
]

HERRAMIENTA_FAQ = _h(
    "guardar_faq", "Guarda una FAQ SIN AUTORIZAR (solo sirve para borradores hasta que el equipo la autorice). "
    "Úsala solo si el equipo lo pide o aportó información general útil para otras personas. faq_id vacío = "
    "nueva; con faq_id mejora esa FAQ. Nunca datos de una persona.",
    {"pregunta": {"type": "string"}, "respuesta": {"type": "string"}, "categoria": {"type": "string"},
     "faq_id": {"type": "string", "description": "id de la FAQ a mejorar, o vacío"}})


class Consultas:
    """Ejecuta las herramientas para un correo. `equipo`: conversación con el equipo (de confianza)."""

    max_resultado = MAX_RESULTADO

    def __init__(self, correo: dict | None = None, equipo: bool = False, usuario: str = ""):
        self.correo = correo or {}
        self.equipo = equipo
        self.usuario = usuario or ("equipo" if equipo else "agente")
        self.usadas: list[dict] = []
        self.faqs: list[dict] = []
        self._persona: dict | None | bool = False

    def herramientas(self) -> list[dict]:
        return HERRAMIENTAS_LECTURA + ([HERRAMIENTA_FAQ] if self.equipo else [])

    def ejecutar(self, nombre: str, entrada: dict) -> tuple[str, bool]:
        """(texto para Claude, es_error)."""
        funcion = getattr(self, f"_t_{nombre}", None)
        if not funcion or (nombre == "guardar_faq" and not self.equipo):
            return f"La herramienta «{nombre}» no existe.", True
        self.usadas.append({"herramienta": nombre, "entrada": {k: str(v)[:200] for k, v in (entrada or {}).items()}})
        try:
            res = funcion(**(entrada or {}))
        except TypeError:
            return "Faltan datos o sobran campos en la consulta.", True
        except Exception:  # noqa: BLE001
            logger.exception("Falló la consulta %s", nombre)
            return "La consulta falló; responde sin ese dato y anótalo en datos_faltantes.", True
        texto = json.dumps(_limpio(res), ensure_ascii=False, default=str)
        if len(texto) > self.max_resultado:
            texto = texto[:self.max_resultado] + " …(resultado recortado: precisa la búsqueda)"
        return texto, False

    # ── Socios ──
    def _t_buscar_socios(self, texto: str):
        q = _filtro_texto(texto, ["apellidos", "nombres", "member_id", "emails.email", "centro_trabajo"])
        filas = db.members.find(q, {"member_id": 1, "apellidos": 1, "nombres": 1, "estado": 1, "tipo_socio": 1,
                                    "titulo": 1, "centro_trabajo": 1, "ubicacion": 1, "emails": 1}).limit(MAX_FILAS)
        return [{"member_id": m.get("member_id"), "nombre": _nombre(m), "estado": catalogos.ESTADOS_SOCIO.get(m.get("estado"), m.get("estado")),
                 "tipo_socio": m.get("tipo_socio"), "titulo": m.get("titulo"), "centro_trabajo": m.get("centro_trabajo"),
                 "ubicacion": m.get("ubicacion"), "email": _email_principal(m)} for m in filas] or "Sin resultados."

    def _t_ficha_socio(self, member_id: str):
        from webapp import agente_contexto, db as pdb, organizacion
        m = db.members.find_one({"member_id": (member_id or "").strip().upper()},
                                {"dni": 0, "fecha_nacimiento": 0, "raw_original": 0})
        if not m:
            return "No existe ese N.º de socio. Usa buscar_socios."
        mid = m["member_id"]
        comps = db.comprobantes.find({"socios": mid, "estado": {"$ne": "anulado"}},
                                     {"numero": 1, "tipo": 1, "fecha_emision": 1, "monto_total": 1, "empresa": 1,
                                      "producto_nombre": 1, "estado": 1}).sort("fecha_emision", -1).limit(10)
        return {
            "member_id": mid, "nombre": _nombre(m), "estado": catalogos.ESTADOS_SOCIO.get(m.get("estado"), m.get("estado")), "tipo_socio": m.get("tipo_socio"),
            "titulo": m.get("titulo"), "centro_trabajo": m.get("centro_trabajo"), "ubicacion": m.get("ubicacion"),
            "celular": m.get("celular"), "celular_no_sirve": bool(m.get("celular_malo")), "linkedin": m.get("linkedin"),
            "emails": [{"email": e.get("email"), "estado": e.get("estado"), "principal": e.get("principal")}
                       for e in m.get("emails") or []],
            "fecha_ingreso": str(m.get("fecha_ingreso") or "")[:10],
            "cuenta": agente_contexto.cuenta_del_socio(mid),
            "comprobantes": list(comps),
            "eventos": pdb.eventos_de_socio(mid)[:10],
            "cargos_en_el_consejo": [{"cargo": c.get("cargo"), "desde": c.get("desde"), "hasta": c.get("hasta"),
                                      "vigente": c.get("vigente")} for c in organizacion.cargos_de_socio(mid)],
            "notas_del_equipo": _texto(m.get("notas"), 800),
            "comentarios_del_equipo": [{"fecha": c.get("fecha"), "texto": _texto(c.get("texto"), 300)}
                                       for c in (m.get("comentarios") or [])[-5:]],
        }

    # ── Eventos ──
    def _t_buscar_eventos(self, texto: str):
        q = _filtro_texto(texto, ["titulo", "descripcion", "lugar"])
        filas = db.eventos_ipidet.find(q, {"titulo": 1, "fecha": 1, "estado": 1, "modalidad": 1, "usar_en_agente": 1,
                                           "link_grabacion": 1, "grabaciones_extra": 1}).sort("fecha", -1).limit(MAX_FILAS)
        return [{"evento_id": str(e["_id"]), "titulo": e.get("titulo"), "fecha": e.get("fecha"), "estado": e.get("estado"),
                 "modalidad": e.get("modalidad"), "tiene_grabacion": bool(e.get("link_grabacion") or e.get("grabaciones_extra")),
                 "habilitado_para_el_agente": bool(e.get("usar_en_agente"))} for e in filas] or "Sin resultados."

    def _t_ver_evento(self, evento_id: str):
        from webapp.sitio import eventos as sitio_ev
        evento_id = (evento_id or "").removeprefix("evento:").strip().lower()
        if not _RE_OID.fullmatch(evento_id):
            return "id de evento no válido. Usa buscar_eventos."
        e = db.eventos_ipidet.find_one({"_id": ObjectId(evento_id)}, {"email_cuerpo": 0})
        if not e:
            return "No existe ese evento."
        return {
            "evento_id": evento_id, "titulo": e.get("titulo"), "fecha": e.get("fecha"), "hora": e.get("hora"),
            "estado": e.get("estado"), "modalidad": e.get("modalidad"), "lugar": e.get("lugar"),
            "precio": e.get("precio"), "precio_socio": e.get("precio_socio"), "precio_no_socio": e.get("precio_publico"),
            "inscripcion_hasta": e.get("fecha_limite_inscripcion"), "inscripcion_en_la_web": e.get("inscripcion_web"),
            "link_registro": e.get("link_registro") if e.get("cobro") != "pago" else "(se cobra: inscripción por la web)",
            "link_zoom": e.get("link_zoom") if self.equipo else ("(solo para inscritos: lo envía el equipo)" if e.get("link_zoom") else ""),
            "habilitado_para_el_agente": bool(e.get("usar_en_agente")),
            "descripcion": _texto(e.get("descripcion"), 1500),
            "expositores": [{"nombre": x.get("nombre"), "cargo": x.get("titulo"), "institucion": x.get("empresa"),
                             "confirmado": x.get("confirmado")} for x in e.get("expositores") or []],
            "inscritos": len(e.get("inscritos") or []) + len(e.get("zoom_registrants") or []),
            "cupo_max": e.get("cupo_max"),
            "informacion_para_consultas": _texto(e.get("agente_info"), 2000),
            "preguntas_y_respuestas": e.get("agente_faqs") or [],
            "grabaciones": self._grabaciones(e, sitio_ev),
        }

    def persona_remitente(self) -> dict | None:
        """Quien escribe, como lo vería la web. Solo si Gmail verificó el remitente."""
        if self._persona is not False:
            return self._persona
        from webapp.sitio import cuentas
        email = (self.correo.get("de_email") or "").strip().lower()
        self._persona = None
        if email and self.correo.get("remitente_verificado"):
            cuenta = cuentas.cuentas_col.find_one({"email": email})
            persona = cuentas.de_cuenta(cuenta) if cuenta and not cuenta.get("bloqueada") else None
            if not (persona and persona.get("registrada")):
                # Probó por Gmail que el correo es suyo: equivale a haberse registrado con él.
                socio = cuentas.socio_de(email)
                persona = {"id": "", "email": email, "registrada": True, "socio": socio,
                           "member_id": socio["member_id"] if socio else None}
            self._persona = persona
        return self._persona

    def _grabaciones(self, e: dict, sitio_ev) -> dict:
        partes = sitio_ev.grabaciones_de(e)
        if not partes:
            return {"hay": False}
        nivel = sitio_ev.nivel_vigente(e)
        res = {"hay": True, "quien_puede_verla": sitio_ev.NIVELES.get(nivel, nivel),
               "disponible_desde": e.get("grabacion_desde") or "", "apertura_programada": e.get("grabacion_apertura") or {}}
        if self.equipo:
            res["aviso"] = "Conversación con el equipo: se muestran los enlaces. Inclúyelos solo si el equipo lo pide."
            res["partes"] = [{"titulo": p["titulo"], "enlace": p["url"]} for p in partes]
            return res
        persona = self.persona_remitente()
        acceso = sitio_ev.acceso(e, persona, sitio_ev.eventos_de(persona) if persona else set())
        if acceso["puede"]:
            res["quien_escribe_puede_verla"] = True
            res["partes"] = [{"titulo": p["titulo"], "enlace": p["url"]} for p in partes]
        else:
            motivos = {"oculta": "No está disponible.", "fecha": "Todavía no está disponible.",
                       "ingresar": "No se pudo verificar quién escribe: el equipo decide si le envía el enlace."}
            res["quien_escribe_puede_verla"] = False
            res["motivo"] = motivos.get(acceso["motivo"], f"Quien escribe no tiene acceso. Quién puede verla: {res['quien_puede_verla']}.")
            res["partes"] = [{"titulo": p["titulo"]} for p in partes]
            res["instruccion"] = "No escribas enlaces de esta grabación: explícale quién puede verla."
        return res

    # ── Facturación ──
    def _t_buscar_comprobantes(self, texto: str):
        from webapp import forma_pago
        q = {"estado": {"$ne": "anulado"}, **_filtro_texto(texto, ["numero", "empresa", "ruc_empresa", "destinatario_nombre",
                                                                   "socios", "producto_nombre", "concepto"])}
        filas = []
        for c in db.comprobantes.find(q, {"numero": 1, "tipo": 1, "fecha_emision": 1, "fecha_pago": 1, "monto_total": 1,
                                         "empresa": 1, "ruc_empresa": 1, "destinatario_nombre": 1, "socios": 1,
                                         "producto_nombre": 1, "estado": 1, "sunat_estado": 1, "cuotas_credito": 1,
                                         "fecha_vencimiento": 1, "monto_acreditado": 1}).sort("fecha_emision", -1).limit(MAX_FILAS):
            fila = {k: c.get(k) for k in ("numero", "tipo", "fecha_emision", "fecha_pago", "monto_total", "empresa",
                                          "ruc_empresa", "destinatario_nombre", "socios", "producto_nombre", "estado",
                                          "sunat_estado", "monto_acreditado")}
            cuotas = forma_pago.cuotas_de(c)
            if cuotas:
                fila["credito"] = {"estado": forma_pago.estado(c, datetime.now().strftime("%Y-%m-%d")), "cuotas": cuotas}
            filas.append(fila)
        return filas or "Sin resultados."

    def _t_buscar_empresas(self, texto: str):
        q = _filtro_texto(texto, ["nombre", "razon_social", "ruc"])
        return list(db.companies.find(q, {"_id": 0, "nombre": 1, "razon_social": 1, "ruc": 1, "tipo": 1, "email": 1})
                    .limit(MAX_FILAS)) or "Sin resultados."

    def _t_productos_y_precios(self):
        return list(db.productos.find({"activo": True}, {"_id": 0, "nombre": 1, "tipo": 1, "precio": 1, "periodo": 1,
                                                         "descripcion": 1}).sort("nombre", 1).limit(40))

    # ── Público, web y correos ──
    def _t_buscar_publico(self, texto: str):
        q = _filtro_texto(texto, ["nombre", "apellido", "email", "empresa"])
        filas = []
        for p in db.publico.find(q, {"nombre": 1, "apellido": 1, "email": 1, "empresa": 1, "titulo": 1, "ciudad": 1,
                                     "estado": 1, "es_socio": 1, "member_id": 1, "tags": 1, "zoom_eventos": 1}).limit(MAX_FILAS):
            pos = db.postulantes.find_one({"prospecto_id": str(p["_id"])}, {"etapa": 1, "tipo_socio": 1, "responsable": 1,
                                                                            "proxima_accion": 1, "requisitos": 1},
                                          sort=[("created_at", -1)])
            filas.append({"nombre": f"{p.get('nombre') or ''} {p.get('apellido') or ''}".strip(), "email": p.get("email"),
                          "empresa": p.get("empresa"), "titulo": p.get("titulo"), "ciudad": p.get("ciudad"),
                          "estado": p.get("estado"), "es_socio": p.get("es_socio"), "member_id": p.get("member_id"),
                          "etiquetas": p.get("tags"),
                          "eventos": [{"titulo": z.get("evento_titulo"), "fecha": z.get("evento_fecha"), "asistio": z.get("asistio")}
                                      for z in (p.get("zoom_eventos") or [])[-5:]],
                          "postulacion": {"etapa": catalogos.ETAPAS_POSTULANTE.get(pos.get("etapa"), (pos.get("etapa"),))[0],
                                          "proxima_accion": pos.get("proxima_accion")} if pos else None})
        return filas or "Sin resultados."

    def _t_buscar_inscripciones_web(self, texto: str):
        q = _filtro_texto(texto, ["email", "nombre", "descripcion", "member_id"])
        return list(db.web_ordenes.find(q, {"_id": 0, "tipo": 1, "estado": 1, "email": 1, "nombre": 1, "member_id": 1,
                                            "evento_id": 1, "descripcion": 1, "evento_fecha": 1, "monto": 1, "monto_pagado": 1,
                                            "periodo": 1, "created_at": 1})
                    .sort("created_at", -1).limit(MAX_FILAS)) or "Sin resultados."

    def _t_buscar_correos(self, texto: str):
        q = {**_filtro_texto(texto, ["asunto", "de_email", "de_nombre", "resumen"])}
        if self.correo.get("_id"):
            q["_id"] = {"$ne": self.correo["_id"]}
        return [{"fecha": c.get("fecha"), "de": c.get("de_email"), "asunto": c.get("asunto"), "estado": c.get("estado"),
                 "resumen": c.get("resumen"), "respuesta_enviada": _texto(c.get("respuesta_enviada"), 700)}
                for c in db.correos.find(q, {"fecha": 1, "de_email": 1, "asunto": 1, "estado": 1, "resumen": 1,
                                             "respuesta_enviada": 1}).sort("fecha", -1).limit(8)] or "Sin resultados."

    def _t_buscar_faqs(self, texto: str):
        from webapp import agente_saber
        q = {"active": True, **_filtro_texto(texto, ["question", "answer", "category"])}
        valores = agente_saber.marcadores()
        return [{"faq_id": str(f["_id"]), "categoria": f.get("category"), "pregunta": f.get("question"),
                 "respuesta": _texto(agente_saber.rellenar(f.get("answer"), valores)[0], 1200),
                 # Con el equipo puede mejorarla: ahí necesita los {marcadores}, que se completan solos.
                 **({"texto_para_editar": f.get("answer")} if self.equipo and "{" in (f.get("answer") or "") else {}),
                 "autorizada": bool(f.get("autorizada"))}
                for f in db.faqs.find(q).limit(MAX_FILAS)] or "Sin resultados."

    def _t_buscar_biblioteca(self, texto: str):
        from webapp.sitio import biblioteca, config as scfg
        q = {"publicado": True, **_filtro_texto(texto, ["titulo", "autores", "tipo", "descripcion"])}
        persona = None if self.equipo else self.persona_remitente()
        filas = []
        for b in db.biblioteca.find(q, {"parrafos": 0}).sort("fecha", -1).limit(MAX_FILAS):
            ok = self.equipo or biblioteca.puede(b, persona)
            fila = {"titulo": b.get("titulo"), "tipo": b.get("tipo"), "fecha": b.get("fecha"), "autores": b.get("autores"),
                    "quien_puede_verla": biblioteca.ACCESOS.get(b.get("acceso"), "Solo socios activos"),
                    "pagina": f"{scfg.cargar().get('url_base', '').rstrip('/')}/biblioteca/{b['_id']}"}
            if ok:
                fila["enlace_archivo"] = b.get("archivo_url") or ""
            else:
                fila["instruccion"] = "Quien escribe no tiene acceso: no escribas el enlace del archivo; explícale quién puede verla."
            filas.append(fila)
        return filas or "Sin resultados."

    # ── IPIDET ──
    def _t_datos_de_ipidet(self):
        from webapp import organizacion
        from webapp.sitio import pagos
        org = catalogos.get_organizacion()
        consejo = organizacion.consejo(incluir_anteriores=False)
        return {
            "contacto": {k: org.get(k) for k in ("email", "web", "telefono", "ciudad", "firmante", "linkedin",
                                                 "instagram", "facebook", "youtube")},
            "consejo_directivo": [{"cargo": p["cargo"], "nombre": p["fila"]["nombre"] if p["fila"] else "(sin asignar)"}
                                  for p in consejo["plazas"]] + [{"cargo": o.get("cargo"), "nombre": o["nombre"]}
                                                                 for o in consejo["otros"]],
            "cuentas_para_pagar": pagos.texto_cuentas(),
            "medios_de_pago": catalogos.get_catalogo("medios_pago"),
            "periodo_de_cobro_actual": catalogos.get_periodo_actual(),
        }

    # ── Escritura: solo FAQs, solo con el equipo ──
    def _t_guardar_faq(self, pregunta: str, respuesta: str, categoria: str, faq_id: str):
        res = guardar_faq(pregunta, respuesta, categoria, faq_id, por=self.usuario)
        self.faqs.append(res)
        return res


def guardar_faq(pregunta: str, respuesta: str, categoria: str, faq_id: str = "", por: str = "agente") -> dict:
    """Crea o mejora una FAQ sin autorizar. Una FAQ autorizada no se toca: {"estado": "requiere_aprobacion"}."""
    pregunta, respuesta = (pregunta or "").strip()[:500], (respuesta or "").strip()[:4000]
    categoria = (categoria or "").strip()[:60] or "Correos"
    if not pregunta or not respuesta:
        return {"estado": "error", "motivo": "Faltan la pregunta o la respuesta."}
    ahora = datetime.now(timezone.utc)
    faq_id = (faq_id or "").strip().lower()
    if faq_id:
        if not _RE_OID.fullmatch(faq_id):
            return {"estado": "error", "motivo": "faq_id no válido."}
        actual = db.faqs.find_one({"_id": ObjectId(faq_id), "active": True})
        if not actual:
            return {"estado": "error", "motivo": "No existe esa FAQ."}
        if actual.get("autorizada"):
            return {"estado": "requiere_aprobacion", "faq_id": faq_id,
                    "motivo": "Esa FAQ responde sola: el cambio lo aprueba el equipo en FAQs."}
        from webapp import db as pdb
        if not pdb.update_faq(faq_id, pregunta, respuesta, categoria, False, por, "Con lo que aportó el equipo al responder un correo", agente=True):
            return {"estado": "error", "motivo": "La FAQ cambió mientras tanto; vuelve a leerla."}
        db.faqs.update_one({"_id": actual["_id"]}, {"$set": {"editada_por_agente": por}})
        return {"estado": "actualizada", "faq_id": faq_id, "autorizada": False}
    nueva = db.faqs.insert_one({"question": pregunta, "answer": respuesta, "category": categoria, "autorizada": False,
                                "active": True, "times_used": 0, "origen": "agente", "creada_por": por,
                                "created_at": ahora, "updated_at": ahora})
    return {"estado": "creada", "faq_id": str(nueva.inserted_id), "autorizada": False}
