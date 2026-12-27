"""Lo que el agente de correos sabe HOY, calculado de la plataforma en cada revisión (nada copiado, R10).

- `vigente()`: cómo se hace cada trámite y cuánto cuesta según lo publicado en la página web, Productos y las reglas
  de fraccionamiento. Manda sobre una FAQ antigua que diga otra cosa.
- `marcadores()` / `rellenar()`: datos vivos dentro de una FAQ, con la misma forma que en la página web
  («La cuota en Lima es {cuota_lima}»). Si cambia el precio, la FAQ ya dice el nuevo.
- `Ejemplos`: cómo respondió el equipo consultas parecidas, sin datos de las personas. Solo guían el tono y el criterio.

Todo esto es contexto de apoyo: nunca autoriza a enviar sin revisión (eso solo lo dan las fuentes autorizadas).
"""
import logging
import math
import re
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone

from config import catalogos
from config.mongo_client import db

logger = logging.getLogger(__name__)


# ── Datos vivos dentro de las FAQs ─────────────────────────────────────────────

MARCADORES = {
    "cuota_lima": "Cuota anual de Lima del período de trabajo",
    "cuota_provincia": "Cuota anual de provincias del período de trabajo",
    "periodo": "Período de trabajo",
    "max_cuotas": "Máximo de cuotas de un fraccionamiento",
    "url_web": "Página web",
    "url_postular": "Postulación en línea",
    "url_cuenta": "Mi cuenta (ingreso)",
    "url_cuotas": "Mi cuenta → Cuotas (ver, pagar y fraccionar)",
    "url_eventos": "Eventos de la página web",
    "email": "Correo de contacto",
    "telefono": "Teléfono",
    "whatsapp": "WhatsApp",
}
_RE_MARCADOR = re.compile(r"\{([a-z_]+)\}")


def marcadores() -> dict[str, str]:
    """{marcador: valor de hoy}. Vacío = no hay dato (sin precio cargado, página web sin publicar…)."""
    from webapp import fraccionamiento
    from webapp.sitio import config as sitio
    contacto, precios = sitio.contacto(), sitio.cuotas()
    base = sitio.cargar().get("url_base", "").rstrip("/") if sitio.publicada() else ""
    precio = lambda tipo: sitio.soles(precios[tipo]).replace("\xa0", " ") if precios.get(tipo) else ""
    return {
        "cuota_lima": precio("cuota_anual"), "cuota_provincia": precio("cuota_provincia"),
        "periodo": str(catalogos.get_periodo_actual() or ""),
        "max_cuotas": str(fraccionamiento.reglas()["max_cuotas"]),
        "url_web": base,
        "url_postular": f"{base}/postulacion" if base else "",
        "url_cuenta": f"{base}/cuenta" if base else "",
        "url_cuotas": f"{base}/cuenta#cuotas" if base else "",
        "url_eventos": f"{base}/eventos" if base else "",
        "email": contacto.get("email") or "",
        "telefono": catalogos.get_organizacion().get("telefono") or "",
        "whatsapp": contacto.get("whatsapp") or "",
    }


def rellenar(texto: str, valores: dict[str, str]) -> tuple[str, list[str]]:
    """(texto con los datos de hoy, marcadores sin valor). Lo que falta queda como [COMPLETAR: …], que no se envía."""
    faltan: list[str] = []

    def _valor(m):
        v = valores.get(m.group(1))
        if v:
            return v
        faltan.append(m.group(1))
        return f"[COMPLETAR: {MARCADORES.get(m.group(1), m.group(1))}]"
    return _RE_MARCADOR.sub(_valor, str(texto or "")), faltan


# ── Trámites y precios vigentes ────────────────────────────────────────────────

def vigente(valores: dict[str, str] | None = None) -> dict:
    """Cómo se hace hoy cada trámite. Con la página web sin publicar, solo precios y fraccionamiento."""
    from webapp import fraccionamiento
    from webapp.sitio import config as sitio
    v = valores or marcadores()
    r = fraccionamiento.reglas()
    datos: dict = {
        "cuota_anual": {
            "periodo": v["periodo"], "lima_y_extranjero": v["cuota_lima"], "provincias": v["cuota_provincia"],
            "a_quien_corresponde": "Provincias = quien vive en cualquier departamento del Perú fuera de Lima. Lima y el "
                                   "extranjero pagan la de Lima.",
            "fraccionamiento": f"Solo la cuota anual de Lima, en {r['min_cuotas']} a {r['max_cuotas']} cuotas iguales. "
                               "Cada cuota se paga con tarjeta, depósito o transferencia y tiene su comprobante. Cualquier otra "
                               "condición (otros plazos, varios años juntos, descuentos) la decide el equipo.",
        },
    }
    if not v["url_web"]:
        return datos
    cfg = sitio.cargar()
    texto = lambda t: sitio.rellenar(t, sitio_valores).replace("\xa0", " ")
    sitio_valores = sitio.marcadores()
    datos["cuota_anual"]["notas"] = [texto(n) for n in cfg.get("cuota_notas") or []]
    datos["asociarse"] = {
        "donde": v["url_postular"], "requisitos": [texto(x) for x in cfg.get("requisitos_resumen") or []],
        "pasos": [f"{t}: {texto(d)}" for t, d in cfg.get("pasos") or []],
        "fuera_de_plazo": "Si la convocatoria ya cerró, puede dejar registrada su postulación en el mismo enlace: queda para "
                          "la próxima convocatoria y el equipo le escribe cuando abra. No hace falta prometer una fecha.",
        "beneficios": [f"{t}: {texto(d)}" for t, d in cfg.get("beneficios") or []],
    }
    datos["preguntas_de_la_pagina_web"] = [{"pregunta": q, "respuesta": texto(a)} for q, a in cfg.get("preguntas") or []]
    cuenta = v["url_cuenta"]
    datos["tramites_en_linea"] = {
        "como_ingresar": f"En {cuenta} con su correo: llega un código, no hay contraseña. Un socio debe usar el correo "
                         "que tiene registrado en IPIDET para que se le reconozca como socio.",
        "ver_deuda_y_pagar_cuotas": v["url_cuotas"],
        "fraccionar_la_cuota_del_periodo_actual": v["url_cuotas"],
        "descargar_constancia_de_asociado": f"{cuenta}#constancias (socios activos, al instante)",
        "descargar_comprobantes": f"{cuenta}#comprobantes",
        "factura_a_nombre_de_una_empresa": "Al pagar en línea se elige factura y se escribe el RUC. Si ya pagó por "
                                           "transferencia, basta con que envíe el RUC y el correo donde recibirla.",
        "actualizar_datos_y_directorio_de_asociados": f"{cuenta}#datos",
        "inscribirse_a_un_evento": v["url_eventos"],
        "grabaciones": f"{v['url_web']}/grabaciones",
        "revista_y_publicaciones": f"{v['url_web']}/biblioteca",
    }
    return datos


# ── Ejemplos de respuestas del equipo ──────────────────────────────────────────

CATEGORIAS_CON_EJEMPLOS = ("admision", "evento", "consulta_general", "consulta_socio", "pago", "institucional")
DIAS_EJEMPLOS = 120
_VACIAS = set("para como este esta estos estas pero sobre desde hasta donde cuando porque tambien usted ustedes nosotros "
              "gracias saludos cordiales estimado estimada estimados buenas buenos dias tardes noches favor quedo atento "
              "atenta correo mensaje ipidet instituto peruano tributario investigacion desarrollo mediante muchas tengo "
              "seria puede pueden quisiera hola senores adjunto envio http https www".split())
_DESPEDIDA = re.compile(r"^\s*(muchas gracias[.,!]?\s*)?(saludos|atentamente|cordialmente|un cordial saludo|quedamos atentos)"
                        r"[^\n]{0,30}$", re.I | re.M)


def _palabras(texto: str) -> set[str]:
    t = "".join(c for c in unicodedata.normalize("NFD", (texto or "").lower()) if unicodedata.category(c) != "Mn")
    # Raíz corta: «requisito»/«requisitos», «postular»/«postulación» cuentan como la misma palabra.
    return {p[:6] for p in re.findall(r"[a-z]{4,}", t) if p not in _VACIAS}


def sin_firma_personal(texto: str) -> str:
    """El mensaje sin la firma: hasta la despedida. Las firmas de Gmail (nombre, celular, dirección) no enseñan nada."""
    texto = (texto or "").strip()
    ultima = None
    for ultima in _DESPEDIDA.finditer(texto):
        pass
    return texto[:ultima.end()].strip() if ultima and ultima.start() > 0 else texto


def anonimo(texto: str, nombres: list[str] | None = None, montos: bool = False) -> str:
    """Quita lo que identifica a una persona: su nombre, correos ajenos, números largos y enlaces de reuniones."""
    t = str(texto or "")
    t = re.sub(r"https?://\S*(zoom\.us|meet\.google|teams\.)\S*", "[enlace de la reunión]", t, flags=re.I)
    t = re.sub(r"[\w.+-]+@(?!ipidet\.org)[\w-]+\.[\w.-]+", "[correo]", t, flags=re.I)
    t = re.sub(r"\+\d{1,3}[\s\d-]{7,}\d", "[teléfono]", t)
    t = re.sub(r"(?<![\w/=-])\d{7,}(?![\w/-])", "[número]", t)
    if montos:
        t = re.sub(r"S/\.?\s*\d[\d.,]*", "S/ [monto]", t)
    for n in sorted({p for x in nombres or [] for p in re.findall(r"[^\W\d_]{3,}", x or "")}, key=len, reverse=True):
        t = re.sub(rf"\b{re.escape(n)}\b", "[nombre]", t, flags=re.I)
    return re.sub(r"\[nombre\](\s+\[nombre\])+", "[nombre]", t)


def nombres_de(doc: dict) -> list[str]:
    c = doc.get("contacto") or {}
    visible = doc.get("de_nombre") or ""
    return [visible if "@" not in visible else "", c.get("nombre", ""), c.get("apellido", "")]


class Ejemplos:
    """Respuestas reales del equipo (enviadas desde la cola o desde Gmail). Se leen una vez por revisión."""

    def __init__(self):
        desde = datetime.now(timezone.utc) - timedelta(days=DIAS_EJEMPLOS)
        corto = lambda campo, n: {"$substrCP": [{"$ifNull": [f"${campo}", ""]}, 0, n]}
        self.filas = list(db.correos.aggregate([
            {"$match": {"estado": {"$in": ["enviado", "respondido_gmail"]}, "fecha": {"$gte": desde},
                        "categoria": {"$in": list(CATEGORIAS_CON_EJEMPLOS)}, "respuesta_enviada": {"$nin": ["", None]}}},
            {"$sort": {"fecha": -1}}, {"$limit": 300},
            {"$project": {"asunto": 1, "fecha": 1, "categoria": 1, "de_email": 1, "de_nombre": 1, "contacto": 1,
                          "cuerpo": corto("cuerpo", 1500), "respuesta": corto("respuesta_enviada", 2500)}}]))
        for f in self.filas:
            f["_p"] = _palabras(f"{f.get('asunto')} {f['cuerpo']}")
        self.frecuencia = Counter(p for f in self.filas for p in f["_p"])

    def parecidos(self, correo: dict, cuantos: int = 3) -> list[dict]:
        mias = _palabras(f"{correo.get('asunto')} {(correo.get('cuerpo') or '')[:1500]}")
        peso = lambda p: math.log(1 + len(self.filas) / self.frecuencia[p])
        puntuadas = []
        for f in self.filas:
            comunes = mias & f["_p"]
            if f.get("de_email") == correo.get("de_email") or len(comunes) < 2 or len(f["respuesta"]) < 60:
                continue
            puntuadas.append((sum(map(peso, comunes)) / math.sqrt(len(f["_p"]) + 5), f))
        elegidas: list[dict] = []
        vistas: list[set] = []
        for _, f in sorted(puntuadas, key=lambda x: -x[0]):
            resp = _palabras(f["respuesta"])
            # El equipo suele copiar la misma respuesta: una vez basta.
            if any(len(resp & v) > 0.7 * max(1, min(len(resp), len(v))) for v in vistas):
                continue
            vistas.append(resp)
            delicado = f.get("categoria") in ("consulta_socio", "pago")
            limpiar = lambda t: anonimo(t, nombres_de(f), montos=delicado).strip()
            elegidas.append({"fecha": f["fecha"].strftime("%Y-%m-%d"), "consulta": limpiar(f["cuerpo"])[:400],
                             "respondio_el_equipo": limpiar(sin_firma_personal(f["respuesta"]))[:1200]})
            if len(elegidas) == cuantos:
                break
        return elegidas
