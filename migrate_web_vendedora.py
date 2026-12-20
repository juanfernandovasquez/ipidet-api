"""Deja la página web lista para vender (idempotente; no pisa lo que el equipo ya cargó).

1. Fotos del consejo directivo vigente: las trae de la página «Consejo directivo» de ipidet.org (WordPress) y las
   guarda en la ficha de cada socio (members_fotos), solo si todavía no tiene foto. Cada foto se une al socio por
   su nombre en el archivo de WordPress (p. ej. «tadeo-caballero» ↔ TADEO GERMAN CABALLERO RUÍZ): nombre Y apellido.
2. Eventos ya realizados con asistentes de Zoom que no se veían en la web (sin flyer ni «Mostrar en la web»):
   quedan publicados (la web ahora les pone una imagen prediseñada).
3. Webinars sin «Tipo de evento» (los que tienen webinar de Zoom): «Conversatorio» (decisión del usuario, 2026-12-20).
4. Artículos traídos de WordPress: separa autor, cargo, fuente y fecha del texto; marca subtítulos y listas; quita
   líneas que no eran del artículo; pone un resumen si no tiene. Guarda el texto original en `parrafos_original`
   la primera vez y siempre parte de él (se puede correr varias veces).
5. Plantillas de Comunicaciones para convertir a Público en asociados (seguimiento de webinar, consultas de admisión
   e invitación al próximo conversatorio). Se crean una sola vez: si el equipo las edita o borra, no se tocan.
   Lo que cambia en cada envío va como [COMPLETAR: …]: Comunicaciones no deja enviar mientras quede uno.

    python migrate_web_vendedora.py --probar     # solo muestra lo que haría
    python migrate_web_vendedora.py
"""
import re
import sys
import urllib.request
from datetime import datetime, timezone

from config.mongo_client import db
from webapp import fotos, organizacion
from webapp.sitio import portadas

PROBAR = "--probar" in sys.argv
WP_CONSEJO = "https://ipidet.org/consejo-directivo/"
_UA = {"User-Agent": "Mozilla/5.0 (IPIDET migración)"}


def _descargar(url: str, tope: int = 8_000_000) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=20) as r:
        return r.read(tope + 1)


def _sin_tildes(t: str) -> str:
    t = (t or "").lower()
    for a, b in (("áàä", "a"), ("éèë", "e"), ("íìï", "i"), ("óòö", "o"), ("úùü", "u"), ("ñ", "n")):
        t = re.sub(f"[{a}]", b, t)
    return t


# ── 1. Fotos del consejo ──────────────────────────────────────────────────────

def fotos_consejo() -> None:
    print("\n1. Fotos del consejo directivo")
    html = _descargar(WP_CONSEJO, 3_000_000).decode("utf-8", "ignore")
    # Las fotos del consejo vigente están antes de la sección de expresidentes (que usa tamaños 300x300).
    urls = []
    for u in re.findall(r'src="(https://ipidet\.org/wp-content/uploads/[^"]+\.(?:webp|jpg|jpeg|png))"', html):
        if re.search(r"-\d+x\d+\.|logo|icon|favicon", u) or u in urls:
            continue
        urls.append(u)
    for d in organizacion.consejo(incluir_anteriores=False)["vigente"]:
        partes = [p for p in re.split(r"[^a-z]+", _sin_tildes(d["nombre"])) if len(p) > 2]
        candidatas = [u for u in urls
                      if sum(p in re.split(r"[^a-z]+", _sin_tildes(u.rsplit("/", 1)[1])) for p in partes) >= 2]
        ficha = db.members.find_one({"member_id": d["member_id"]}, {"foto_at": 1})
        if (ficha or {}).get("foto_at"):
            print(f"   = {d['nombre']}: ya tiene foto")
            continue
        if len(candidatas) != 1:
            print(f"   ? {d['nombre']}: {len(candidatas)} fotos posibles en WordPress; se deja sin foto")
            continue
        print(f"   + {d['nombre']} ← {candidatas[0].rsplit('/', 1)[1]}")
        if not PROBAR:
            fotos.guardar(d["member_id"], fotos.procesar(_descargar(candidatas[0])), "wordpress", "migrate_web_vendedora")


# ── 2 y 3. Eventos ────────────────────────────────────────────────────────────

def eventos() -> None:
    print("\n2. Eventos realizados que no se veían en la web")
    hoy = datetime.now().strftime("%Y-%m-%d")
    q = {"estado": {"$ne": "cancelado"}, "fecha": {"$lt": hoy}, "publicar_web": None,
         "flyer_url": {"$in": [None, ""]}, "zoom_registrants.0": {"$exists": True}}
    for e in db.eventos_ipidet.find(q, {"titulo": 1, "fecha": 1}):
        print(f"   + {e['fecha']} {e['titulo'][:70]}")
    if not PROBAR:
        db.eventos_ipidet.update_many(q, {"$set": {"publicar_web": True}})

    print("\n3. Webinars sin tipo → Conversatorio")
    q = {"estado": {"$ne": "cancelado"}, "tipo_evento": {"$in": [None, ""]}, "zoom_webinar_id": {"$nin": [None, ""]}}
    for e in db.eventos_ipidet.find(q, {"titulo": 1, "fecha": 1}):
        print(f"   + {e['fecha']} {e['titulo'][:70]}")
    if not PROBAR:
        db.eventos_ipidet.update_many(q, {"$set": {"tipo_evento": "Conversatorio"}})


# ── 4. Artículos ──────────────────────────────────────────────────────────────

# Medios por dominio, para el crédito «Publicado originalmente en …».
_MEDIOS = {"lacamara.pe": "La Cámara", "esan.edu.pe": "ESAN", "americaeconomia.com": "América Economía",
           "gestion.pe": "Gestión", "deloitte.com": "Deloitte Perú", "agnitio.pe": "Agnitio",
           "diariosinfronteras.com.pe": "Diario Sin Fronteras", "elperuano.pe": "El Peruano", "andina.pe": "Andina"}

# Líneas que no son del artículo: enlaces de otras notas del sitio de origen que se colaron al importar.
_AJENAS = {"Estrella Peinado: Potenciar oportunidades para el cacao",
           "Cynthia Sánchez: La inclusión laboral de la comunidad LGBTIQ+",
           "Yusith Vega: Compliance, escudo empresarial ante la corrupción",
           "Elaborado por:"}

# Párrafos que se mezclaron con otra nota al importar (título → comienzo del párrafo a quitar).
_MEZCLADOS = {"La experiencia jurídica de ESAN": ("En la última cumbre del G7",)}

# Casos que la lectura automática no resuelve bien (título → datos).
_A_MANO = {
    "Reforma Tributaria (2018-2019)": {"autores": "Sonia Jackeline Miranda Avalos",
                                       "autor_cargo": "Asesora y consultora tributaria en el grupo de consultores fiscales Perú"},
    "Presentación de la declaración jurada anual": {
        "autores": "Juan Alberto Paredes",
        "autor_cargo": "Abogado por la Pontificia Universidad Católica del Perú. Consultor en Acerta Asesores. Asociado al IPIDET"},
    "El gran reto de la nueva reforma tributaria": {"autores": "Marcial García"},
    "El sistema tributario del Perú": {"fuente_nombre": "Gestión"},
    # Su «fuente» en WordPress era la de otro artículo (Deloitte). Es un episodio del podcast de Gestión, como el de
    # Régimen Mype; no se halló la página del episodio, así que el crédito va a la serie (decisión del usuario, 2026-12-20).
    "Consultorio Tributario: Marketing": {"fuente_url": "https://gestion.pe/podcast/consultorio-tributario/",
                                          "fuente_nombre": "Gestión (podcast Consultorio Tributario)"},
}


def _medio(url: str) -> str:
    m = re.match(r"https?://(?:www\d?\.)?([^/]+)", url or "")
    dominio = m.group(1).lower() if m else ""
    return next((v for k, v in _MEDIOS.items() if dominio.endswith(k)), dominio)


def _es_subtitulo(p: str, siguiente: str) -> bool:
    if len(p) > 80 or len(p.split()) > 11 or not siguiente or len(siguiente) <= len(p):
        return False
    if re.search(r"[.:;,?!»”\"…]$", p) or re.match(r"(?i)(fuente|por|autor|publicado)\b", p):
        return False
    return bool(re.match(r"^([IVX]+\s*[.\-]+\s*|\d+\s*[.\-]+\s*)?[A-ZÁÉÍÓÚÑ¿]", p))


def _limpiar_subtitulo(p: str) -> str:
    p = re.sub(r"^([IVX]+)\s*[.\-]+\s*", r"\1. ", p)        # «I .-INTRODUCCIÓN» → «I. INTRODUCCIÓN»
    p = re.sub(r"^(\d+)\s*[.\-]+\s*", r"\1. ", p)
    return portadas.titulo_legible(p)


def leer_articulo(doc: dict) -> dict:
    parrafos = [str(x).strip() for x in (doc.get("parrafos_original") or doc.get("parrafos") or []) if str(x).strip()]
    datos = {"autores": doc.get("autores") or "", "autor_cargo": doc.get("autor_cargo") or "",
             "fuente_url": doc.get("fuente_url") or "", "fuente_nombre": doc.get("fuente_nombre") or ""}
    cuerpo, cabecera = [], True
    mezclados = next((v for k, v in _MEZCLADOS.items() if (doc.get("titulo") or "").startswith(k)), ())
    for i, p in enumerate(parrafos):
        if p in _AJENAS or re.match(r"(?i)^im[aá]genes?:", p) or (mezclados and p.startswith(mezclados)):
            continue
        if cabecera and i < 5:
            m = re.match(r"(?i)^publicado el\b", p)
            if m:
                continue
            m = re.match(r"^Por:?\s+(?:Dr\.?\s+|Dra\.?\s+)?(.+?)\s+el\s+\d{1,2}\s+de\b", p)
            if m:
                datos["autores"] = datos["autores"] or m.group(1).strip()
                continue
            m = re.match(r"^(?:Por|Autor):\s*(?:Dr\.?\s+)?([^,.]+?)[,.]\s*(.+)$", p)
            if m:
                datos["autores"] = datos["autores"] or m.group(1).strip()
                cargo = re.split(r",?\s+(?:analizó|explicó|escribió|comentó)\b", m.group(2))[0].strip(" ,.")
                datos["autor_cargo"] = datos["autor_cargo"] or cargo[:200]
                continue
            m = re.match(r"(?i)^fuente:\s*(https?://\S+)", p)
            if m:
                datos["fuente_url"] = datos["fuente_url"] or m.group(1).strip()
                continue
            if re.match(r"(?i)^autor:", p):       # «Autor: Nombre Cargo…» sin coma: el nombre va en _A_MANO
                datos["autores"] = datos["autores"] or p[6:].strip()[:120]
                continue
            if datos["autores"] and not datos["autor_cargo"] and len(p) < 170 and not p.endswith(".") \
                    and not re.match(r"(?i)^(fuente|en |la |el |los |las )", p):
                datos["autor_cargo"] = re.sub(r"^.*?–\s*", "", p).strip()[:200]   # «Dr. X – Abogado. Socio …»
                continue
        m = re.match(r"(?i)^fuente:\s*(.+)$", p)
        if m:                                   # «Fuente: ESAN» al final
            if not datos["fuente_url"] and not m.group(1).startswith("http"):
                nombre = re.split(r"\s+(?:Ver|Leer)", m.group(1))[0].strip(" .")   # «El Peruano Ver el artículo…»
                datos["fuente_nombre"] = datos["fuente_nombre"] or nombre
            elif not datos["fuente_url"]:
                datos["fuente_url"] = m.group(1).strip()
            continue
        cabecera = False
        cuerpo.append(p)
    # Subtítulos y listas «Término: definición» después de una línea que termina en «:».
    res = []
    for i, p in enumerate(cuerpo):
        sig = cuerpo[i + 1] if i + 1 < len(cuerpo) else ""
        if p.startswith("## ") or p.startswith("- "):
            res.append(p)
        elif _es_subtitulo(p, sig):
            res.append("## " + _limpiar_subtitulo(p))
        elif re.match(r"^[A-ZÁÉÍÓÚÑ¿][^:]{2,60}\s?:\s+\S", p) and res and (res[-1].endswith(":") or res[-1].startswith("- ")):
            res.append("- " + p)
        else:
            res.append(p)
    for clave, valores in _A_MANO.items():
        if (doc.get("titulo") or "").startswith(clave):
            datos.update(valores)
    if datos["fuente_url"] and not datos["fuente_nombre"]:
        datos["fuente_nombre"] = _medio(datos["fuente_url"])
    datos["parrafos"] = res
    if not (doc.get("descripcion") or "").strip():
        primero = next((x for x in res if not x.startswith(("## ", "- ")) and len(x) > 80), "")
        if primero:
            corto = primero if len(primero) <= 230 else primero[:230].rsplit(" ", 1)[0].rstrip(",;:") + "…"
            datos["descripcion"] = corto
    return datos


def articulos() -> None:
    print("\n4. Artículos traídos de WordPress")
    for doc in db.biblioteca.find({"parrafos.0": {"$exists": True}}):
        d = leer_articulo(doc)
        quitados = len(doc.get("parrafos_original") or doc["parrafos"]) - len(d["parrafos"])
        subt = sum(1 for p in d["parrafos"] if p.startswith("## "))
        print(f"   · {doc['titulo'][:55]:55} | autor: {d['autores'][:28]:28} | fuente: {d['fuente_nombre'][:18]:18} "
              f"| −{quitados} líneas, {subt} subtítulos")
        if PROBAR:
            continue
        cambios = {**d, "updated_at": datetime.now(timezone.utc)}
        if not doc.get("parrafos_original"):
            cambios["parrafos_original"] = doc["parrafos"]
        db.biblioteca.update_one({"_id": doc["_id"]}, {"$set": cambios})


# ── 5. Plantillas de seguimiento para Público ─────────────────────────────────

def _plantillas() -> list[dict]:
    from webapp.sitio import config as web
    cfg = web.cargar()
    base = (cfg.get("url_base") or "").rstrip("/")

    def enlace(ruta: str, texto: str) -> str:
        return f'<a href="{base}{ruta}">{texto}</a>' if base.startswith("https://") else texto

    beneficios = "".join(f"<li><strong>{t}:</strong> {x}</li>" for t, x in (cfg.get("beneficios") or [])[:6])
    firma = "<p>Saludos cordiales,<br><strong>IPIDET</strong><br>Instituto Peruano de Investigación y Desarrollo Tributario</p>"
    return [
        {"key": "publico_gracias_webinar", "orden": 101, "tipo": "publico",
         "nombre": "Público 1 · Gracias por asistir (después de un webinar)",
         "asunto": "Gracias por acompañarnos, {{nombre}}",
         "cuerpo": ("<p>Hola, {{nombre}}:</p><p>Gracias por inscribirte a nuestro conversatorio «[COMPLETAR: nombre del evento]». "
                    "Si no pudiste conectarte, puedes ver la grabación aquí: [COMPLETAR: enlace de la grabación].</p>"
                    "<p>Estos espacios son parte de lo que viven cada mes los asociados de IPIDET. Como asociado tienes:</p>"
                    f"<ul>{beneficios}</ul>"
                    f"<p>Si te interesa ser parte, conoce cómo asociarte: {enlace('/tramites', 'Admisión IPIDET')}. "
                    "La postulación es 100 % en línea.</p>" + firma)},
        {"key": "publico_invitacion_asociarse", "orden": 102, "tipo": "publico",
         "nombre": "Público 2 · Invitación a asociarse (consultas de admisión)",
         "asunto": "{{nombre}}, te contamos cómo ser parte de IPIDET",
         "cuerpo": ("<p>Hola, {{nombre}}:</p><p>Hace un tiempo nos escribiste por la admisión a IPIDET. Queremos contarte "
                    "qué ganas al asociarte:</p>"
                    f"<ul>{beneficios}</ul>"
                    "<p>La postulación es 100 % en línea: tu solicitud, tu CV y las firmas de tus proponentes, sin papeles. "
                    "Si no conoces asociados, te ayudamos a conseguirlos.</p>"
                    "<p>Próxima convocatoria: [COMPLETAR: fechas de la convocatoria].</p>"
                    f"<p>{enlace('/tramites', 'Ver beneficios y cómo postular')}</p>" + firma)},
        {"key": "publico_proximo_conversatorio", "orden": 103, "tipo": "publico",
         "nombre": "Público 3 · Invitación al próximo conversatorio",
         "asunto": "{{nombre}}, te esperamos en nuestro próximo conversatorio",
         "cuerpo": ("<p>Hola, {{nombre}}:</p><p>Te invitamos a «[COMPLETAR: nombre del evento]», el [COMPLETAR: fecha y hora], "
                    "con [COMPLETAR: expositores].</p><p>Inscríbete aquí: [COMPLETAR: enlace de inscripción].</p>"
                    "<p>Los asociados de IPIDET participan sin costo en todos los conversatorios y ven todas las grabaciones. "
                    f"{enlace('/tramites', 'Conoce los beneficios de asociarte')}.</p>" + firma)},
    ]


def plantillas() -> None:
    from webapp import db as pdb
    print("\n5. Plantillas de seguimiento para Público (Comunicaciones)")
    ahora = datetime.now(timezone.utc)
    for p in _plantillas():
        existe = pdb.plantillas_col.find_one({"key": p["key"]}, {"_id": 1})
        print(f"   {'=' if existe else '+'} {p['nombre']}")
        if not PROBAR and not existe:
            pdb.plantillas_col.insert_one({**p, "activa": True, "origen": "web_vendedora", "created_at": ahora})


if __name__ == "__main__":
    print("PRUEBA: no se guarda nada." if PROBAR else "Aplicando cambios…")
    fotos_consejo()
    eventos()
    articulos()
    plantillas()
    print("\nListo." if not PROBAR else "\nFin de la prueba.")
