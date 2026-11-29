"""
migrate_wordpress.py — Trae de ipidet.org (WordPress) a la plataforma los eventos pasados y la biblioteca.

Qué hace (idempotente: lo ya traído se reconoce por `origen.wp_id` y no se duplica ni se pisa):
  1. Eventos: cada entrada de las categorías de eventos (Conversatorio, Eventos, Foros, Asamblea, Videos,
     Evento Institucional) pasa a Eventos con su fecha (leída del texto; si no, la de la entrada), hora,
     descripción, flyer y grabaciones de YouTube. Las del «Portafolio de eventos» (galerías de fotos) se suman
     como fotos al evento del mismo nombre o, si no hay, crean su evento. Un evento que ya existe en la
     plataforma con el mismo título y fecha cercana no se duplica.
  2. Biblioteca: las revistas y artículos (categoría Artículos), los libros de la página privada «Biblioteca
     IPIDET» y los documentos PDF de la biblioteca de medios. Lo institucional entra SIN PUBLICAR para que el
     equipo decida.
  3. Las imágenes (flyers, portadas y hasta 24 fotos por evento) se copian a la plataforma (web_imagenes). Los
     PDF quedan enlazados donde están (WordPress o Drive): pasarlos a Drive antes de apagar WordPress.

Solo lee la API pública de WordPress. Nunca escribe en WordPress.
  python migrate_wordpress.py --probar     # cuenta qué haría, sin escribir ni descargar imágenes
  python migrate_wordpress.py              # aplica
"""
import difflib
import html as html_lib
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone

from urllib.parse import unquote

import httpx

from config import catalogos
from config.mongo_client import db

PROBAR = "--probar" in sys.argv
WP = "https://ipidet.org/wp-json/wp/v2"
CAT = {56: "Conversatorio", 61: "Eventos", 63: "Portafolio", 71: "Foros", 57: "Asamblea", 67: "Videos",
       77: "Evento Institucional", 58: "Artículos", 75: "Ipidet Te Informa", 59: "Sin categoría"}
EVENTOS = {56, 61, 71, 57, 67, 77}
MESES = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
         "setiembre": 9, "septiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}
MAX_FOTOS = 24
ahora = datetime.now(timezone.utc)
resumen: dict[str, int] = {}


def contar(clave: str, n: int = 1) -> None:
    resumen[clave] = resumen.get(clave, 0) + n


# ── Lectura de WordPress ──────────────────────────────────────────────────────

cliente = httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": "IPIDET-migracion"})


def todas(ruta: str, **params) -> list[dict]:
    res, pagina = [], 1
    while True:
        r = cliente.get(f"{WP}/{ruta}", params={"per_page": 100, "page": pagina, **params})
        if r.status_code == 400:
            break
        r.raise_for_status()
        res += r.json()
        if pagina >= int(r.headers.get("X-WP-TotalPages", 1)):
            break
        pagina += 1
    return res


def limpio(texto: str) -> str:
    """Texto plano: sin etiquetas, entidades ni letras «decoradas» (𝐀𝐁𝐂 → ABC)."""
    t = html_lib.unescape(re.sub(r"<[^>]+>", " ", texto or ""))
    t = unicodedata.normalize("NFKC", t)
    return re.sub(r"\s+", " ", t).strip()


def parrafos(contenido: str) -> list[str]:
    h = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", contenido or "")
    h = re.sub(r"(?i)<br\s*/?>", "\n", h)
    h = re.sub(r"(?i)</(p|div|li|h[1-6]|blockquote|tr)>", "\n\n", h)
    h = re.sub(r"(?i)<h[1-6][^>]*>", "\n\n## ", h)
    bloques = []
    for b in re.split(r"\n\s*\n", h):
        t = limpio(b)
        if t and t not in ("##",) and not re.fullmatch(r"(?i)(##\s*)?link de descarga:?", t):
            bloques.append(t if not t.startswith("##") else "## " + t.lstrip("# ").strip())
    return [b for b in bloques if b != "## "][:400]


def youtube(contenido: str) -> list[str]:
    ids = re.findall(r"(?:youtube(?:-nocookie)?\.com/(?:watch\?v=|embed/|live/|shorts/)|youtu\.be/)([\w-]{11})", contenido or "")
    return list(dict.fromkeys(ids))


def pdfs(contenido: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r'https?://[^"\'\s<>]+\.pdf', contenido or "")))


def fotos_de(contenido: str) -> list[str]:
    urls = []
    for tag in re.findall(r"<img[^>]+>", contenido or ""):
        m = re.search(r'srcset="([^"]+)"', tag)
        if m:  # la versión más grande del srcset
            cands = [(int(w), u) for u, w in re.findall(r"(\S+)\s+(\d+)w", m.group(1))]
            if cands:
                urls.append(max(cands)[1])
                continue
        m = re.search(r'src="([^"]+)"', tag)
        if m:
            urls.append(re.sub(r"-\d+x\d+(\.\w+)$", r"\1", m.group(1)))
    return [u for u in dict.fromkeys(urls) if "/wp-content/uploads/" in u][:MAX_FOTOS]


def portada_de(post: dict) -> str:
    media = (post.get("_embedded") or {}).get("wp:featuredmedia") or []
    return (media[0] or {}).get("source_url", "") if media else ""


def clave_titulo(t: str) -> str:
    t = unicodedata.normalize("NFKD", limpio(t).lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"^(conversatorio institucional|conversatorio|presentacion de libro|presentacion|ipidet)\s*[:\-–]?\s*", "", t)
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def fecha_evento(texto: str, publicado: date) -> tuple[str, bool]:
    """(AAAA-MM-DD, es_exacta). Lee «jueves 13 de octubre» del texto; si no, usa la fecha de la entrada."""
    t = unicodedata.normalize("NFKD", texto.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    m = re.search(r"\b(\d{1,2})\s+de\s+(" + "|".join(MESES) + r")(?:\s+(?:de|del)\s+(20\d\d))?", t)
    if m:
        dia, mes = int(m.group(1)), MESES[m.group(2)]
        anio = int(m.group(3)) if m.group(3) else publicado.year
        try:
            f = date(anio, mes, dia)
            if not m.group(3) and f < publicado - timedelta(days=45):
                f = date(anio + 1, mes, dia)
            return f.isoformat(), True
        except ValueError:
            pass
    return publicado.isoformat(), False


def hora_de(texto: str) -> str:
    m = re.search(r"(\d{1,2})[:.](\d{2})\s*([ap])\.?\s*m", texto.lower())
    if not m:
        return ""
    h, mi = int(m.group(1)) % 12, int(m.group(2))
    return f"{h + (12 if m.group(3) == 'p' else 0):02d}:{mi:02d}"


def tipo_evento(categorias: set[int], titulo: str) -> str:
    t = limpio(titulo).lower()
    if 71 in categorias or t.startswith(("foro", "i foro", "ii foro", "iii foro", "iv foro", "v foro", "vi foro")) or " foro " in f" {t} ":
        return "Foro"
    if 57 in categorias or t.startswith("asamblea"):
        return "Asamblea"
    if t.startswith(("presentación", "presentacion")):
        return "Presentación"
    if 56 in categorias or t.startswith("conversatorio"):
        return "Conversatorio"
    return ""


# ── Imágenes ──────────────────────────────────────────────────────────────────

def imagen(url: str, lado: int = 1400) -> str:
    if not url:
        return ""
    if PROBAR:
        contar("imágenes por copiar")
        return ""
    from webapp.sitio import imagenes
    try:
        i = imagenes.desde_url(url.replace("http://", "https://"), lado=lado)
        contar("imágenes copiadas")
        return i
    except ValueError as e:
        contar("imágenes que fallaron")
        print(f"  ! imagen {url}: {e}")
        return ""


# ── Eventos ───────────────────────────────────────────────────────────────────

def migrar_eventos(posts: list[dict]) -> None:
    col = db.eventos_ipidet
    existentes = list(col.find({}, {"titulo": 1, "fecha": 1, "origen": 1, "fotos_ids": 1}))
    anuncios = sorted([p for p in posts if set(p["categories"]) & EVENTOS], key=lambda p: p["date"])
    portafolio = sorted([p for p in posts if 63 in p["categories"] and not set(p["categories"]) & EVENTOS],
                        key=lambda p: p["date"])

    def ya_traido(wp_id: str):
        return next((e for e in existentes if (e.get("origen") or {}).get("wp_id") == wp_id), None)

    def parecido(titulo: str, fecha: str, dias: int):
        k = clave_titulo(titulo)
        f = date.fromisoformat(fecha)
        mejor = None
        for e in existentes:
            try:
                fe = date.fromisoformat(e.get("fecha") or "")
            except ValueError:
                continue
            if abs((fe - f).days) > dias:
                continue
            r = difflib.SequenceMatcher(None, k, clave_titulo(e.get("titulo", ""))).ratio()
            if r >= 0.82 and (not mejor or r > mejor[0]):
                mejor = (r, e)
        return mejor[1] if mejor else None

    for p in anuncios:
        wp_id = f"post:{p['id']}"
        if ya_traido(wp_id):
            contar("eventos ya traídos antes")
            continue
        titulo = limpio(p["title"]["rendered"])[:250]
        texto = limpio(p["content"]["rendered"])
        fecha, exacta = fecha_evento(texto, date.fromisoformat(p["date"][:10]))
        if parecido(titulo, fecha, 10):
            contar("eventos que ya estaban en la plataforma")
            continue
        vids = youtube(p["content"]["rendered"])
        doc = {
            "titulo": titulo, "fecha": fecha, "hora": hora_de(texto), "lugar": "", "estado": "activo",
            "modalidad": "virtual" if "zoom" in texto.lower() else "",
            "descripcion": "\n\n".join(parrafos(p["content"]["rendered"]))[:6000],
            "tipo_evento": tipo_evento(set(p["categories"]), titulo),
            "link_grabacion": f"https://youtu.be/{vids[0]}" if vids else "",
            "grabaciones_extra": [{"titulo": f"Parte {n}", "url": f"https://youtu.be/{v}"} for n, v in enumerate(vids[1:], 2)],
            "publicar_web": True, "usar_en_agente": False, "inscritos": [], "cupo_max": None,
            "origen": {"wp_id": wp_id, "wp_link": p["link"], "wp_categorias": [CAT.get(c, c) for c in p["categories"]],
                       "fecha_exacta": exacta},
            "created_at": ahora,
        }
        contar("eventos nuevos")
        contar("eventos con grabación" if vids else "eventos sin grabación")
        if not exacta:
            contar("eventos con fecha de la entrada (revisar)")
        if not PROBAR:
            doc["flyer_url"] = (lambda i: f"/web/img/{i}.jpg" if i else "")(imagen(portada_de(p)))
            doc["_id"] = col.insert_one(doc).inserted_id
        else:
            imagen(portada_de(p))
        existentes.append(doc)

    for p in portafolio:
        wp_id = f"post:{p['id']}"
        titulo = limpio(p["title"]["rendered"])[:250]
        urls = fotos_de(p["content"]["rendered"])
        if ya_traido(wp_id) or any(wp_id in ((e.get("origen") or {}).get("portafolio") or []) for e in existentes):
            contar("galerías ya traídas antes")
            continue
        destino = parecido(titulo, p["date"][:10], 150)
        fotos = [] if PROBAR else [i for i in (imagen(u, 1200) for u in urls) if i]
        if PROBAR:
            for _ in urls:
                imagen("x")
        if destino:
            contar("galerías unidas a su evento")
            if not PROBAR and destino.get("_id"):
                col.update_one({"_id": destino["_id"]}, {"$addToSet": {"fotos_ids": {"$each": fotos},
                                                                       "origen.portafolio": wp_id}})
            continue
        contar("eventos nuevos desde el portafolio")
        doc = {"titulo": titulo, "fecha": p["date"][:10], "hora": "", "lugar": "", "estado": "activo", "modalidad": "",
               "descripcion": "\n\n".join(parrafos(p["content"]["rendered"]))[:6000],
               "tipo_evento": tipo_evento(set(p["categories"]), titulo), "publicar_web": True, "usar_en_agente": False,
               "inscritos": [], "cupo_max": None, "fotos_ids": fotos,
               "origen": {"wp_id": wp_id, "wp_link": p["link"], "wp_categorias": ["Portafolio"], "fecha_exacta": False,
                          "portafolio": [wp_id]},
               "created_at": ahora}
        if not PROBAR:
            portada = imagen(portada_de(p)) or (fotos[0] if fotos else "")
            doc["flyer_url"] = f"/web/img/{portada}.jpg" if portada else ""
            doc["_id"] = col.insert_one(doc).inserted_id
        existentes.append(doc)

    # Eventos traídos sin flyer pero con fotos: la primera foto hace de portada.
    for e in col.find({"origen.wp_id": {"$exists": True}, "flyer_url": {"$in": ["", None]}, "fotos_ids.0": {"$exists": True}},
                      {"fotos_ids": 1}):
        contar("eventos con su primera foto como portada")
        if not PROBAR:
            col.update_one({"_id": e["_id"]}, {"$set": {"flyer_url": f"/web/img/{e['fotos_ids'][0]}.jpg"}})


# ── Biblioteca ────────────────────────────────────────────────────────────────

# Página privada «Biblioteca IPIDET» (id 12352), leída el 2026-11-28: lo que no está como entrada.
LIBROS_PAGINA = [
    {"wp_id": "pagina:12352:td8", "titulo": "Tributación & Desarrollo N° 8", "tipo": "Revistas", "fecha": "2026-09",
     "archivo_url": "https://drive.google.com/file/d/1ogZ_--O5-LKVVZaNXwi3ujYTTrKo9CRO/view",
     "portada": "https://ipidet.org/wp-content/uploads/2026/10/353865c5-2826-4202-8321-28c19d0db8a5.jpeg"},
    {"wp_id": "pagina:12352:bicentenario", "titulo": "Tributación & Bicentenario", "tipo": "Libros", "fecha": "2023-01",
     "archivo_url": "media:LIBRO-HOMENAJE-TB-IPIDET.pdf",
     "portada": "https://ipidet.org/wp-content/uploads/2023/01/tributacion-bicentenario.png"},
    {"wp_id": "pagina:12352:derecho-aduanero", "titulo": "Derecho Tributario y Aduanero: aspectos relevantes en los procedimientos y en la era digital",
     "tipo": "Libros", "fecha": "2021-12", "archivo_url": "",
     "portada": "https://ipidet.org/wp-content/uploads/2021/12/derecho-tributario-aduanero-2021.png"},
    {"wp_id": "pagina:12352:fronteras", "titulo": "Fronteras Contables", "tipo": "Libros", "fecha": "2021-10",
     "autores": "Carlos Valle Larrea",
     "archivo_url": "media:Fronteras-Contables-Carlos-Valle-Larrea.pdf",
     "portada": "https://ipidet.org/wp-content/uploads/2021/10/libro-fronteras-contables.jpg"},
]

# PDF de la biblioteca de medios que no cuelgan de una entrada: (nombre del archivo, título, tipo, acceso, publicado)
DOCUMENTOS = {
    "Actualización-en-Derecho-tributario-internacional-2021.pdf": ("Actualización en Derecho Tributario Internacional 2021", "Libros", "socios", True),
    "Directivas-VI-Foro.pdf": ("Directivas del VI Foro", "Foros", "publico", True),
    "DIRECTIVAS-V-FORO.pdf": ("Directivas del V Foro", "Foros", "publico", True),
    "CARACTERISTICAS-DE-TRABAJO-V-FORO.pdf": ("Características de los trabajos del V Foro", "Foros", "publico", True),
    "FORO_BASES_TRABAJO.pdf": ("Bases de los trabajos del IV Foro", "Foros", "publico", True),
    "IV-FORO-INTERNACIONAL-DE-TRIBUTACIÓN-Y-CONTABILIDAD-IPIDET.pdf": ("IV Foro Internacional de Tributación y Contabilidad", "Foros", "publico", True),
    "ESTATUTO-IPIDET.pdf": ("Estatuto de IPIDET", "Documentos institucionales", "socios", False),
    "MEMORIA-IPIDET-2021.pdf": ("Memoria IPIDET 2021", "Documentos institucionales", "socios", False),
    "REGLAMENTO-DE-FILIALES-IPIDET-2021.pdf": ("Reglamento de filiales 2021", "Documentos institucionales", "socios", False),
    "MANUAL-DE-USO-ASOCIADOS-IPIDET.pdf": ("Manual de uso para asociados", "Documentos institucionales", "socios", False),
    "IPIDET-PRESENTACION.pdf": ("Presentación de IPIDET", "Documentos institucionales", "publico", False),
    "CONVENIO-IPIDET-PUCP.pdf": ("Convenio IPIDET – PUCP", "Documentos institucionales", "socios", False),
    "CONVENIO-IPIDET-UNMSM.pdf": ("Convenio IPIDET – UNMSM", "Documentos institucionales", "socios", False),
    "CONVENIO-IPIDET-U-LIMA.pdf": ("Convenio IPIDET – Universidad de Lima", "Documentos institucionales", "socios", False),
    "CONVENIO-IPIDET-SUNAT.pdf": ("Convenio IPIDET – SUNAT", "Documentos institucionales", "socios", False),
    "CONVENIO-IPIDET-GEST.pdf": ("Convenio IPIDET – GEST", "Documentos institucionales", "socios", False),
    "CONVENIO-IPIDET-ASSETS-CONTABLES.pdf": ("Convenio IPIDET – Assets Contables", "Documentos institucionales", "socios", False),
    "Guia-de-postulacion-IPIDET-.pdf": ("Guía de postulación", "Documentos institucionales", "publico", True),
    "Guia-de-postulacion-IPIDET-Fiales.pdf": ("Guía de postulación – filiales", "Documentos institucionales", "publico", True),
    "Reglamento-de-admision.pdf": ("Reglamento de admisión", "Documentos institucionales", "publico", True),
    "Beneficios-de-los-asociados.pdf": ("Beneficios de los asociados", "Documentos institucionales", "publico", True),
    "Solicitud-de-Admision.pdf": ("Solicitud de admisión", "Documentos institucionales", "publico", True),
    "001_ASAMBLEA_GENERAL_ORDINARIA.pdf": ("Asamblea General Ordinaria (2019)", "Documentos institucionales", "socios", False),
}
# Nunca se traen: facturas o datos de una persona y publicaciones de terceros.
NO_TRAER = ("1-FE-IPIDET", "juridica_", "EEFF_ASOCIADOS", "PRESENTACION-EEFF", "POSTULANTES_NUEVO")


DOCUMENTOS = {unicodedata.normalize("NFC", k): v for k, v in DOCUMENTOS.items()}


def guardar_item(doc: dict, portada: str = "") -> None:
    col = db.biblioteca
    if col.find_one({"origen.wp_id": doc["origen"]["wp_id"]}, {"_id": 1}):
        contar("biblioteca: ya traídos antes")
        return
    contar(f"biblioteca: {doc['tipo'] or 'sin tipo'}{'' if doc['publicado'] else ' (sin publicar)'}")
    if PROBAR:
        imagen(portada)
        return
    doc["portada_id"] = imagen(portada, 900) if portada else ""
    doc.update(created_at=ahora, updated_at=ahora)
    col.insert_one(doc)


def migrar_biblioteca(posts: list[dict], media: list[dict]) -> None:
    usados = set()
    for p in posts:
        if not set(p["categories"]) & {58, 75}:
            continue
        titulo = limpio(p["title"]["rendered"])[:250]
        archivo = (pdfs(p["content"]["rendered"]) or [""])[0]
        usados.add(unicodedata.normalize("NFC", unquote(archivo.rsplit("/", 1)[-1])))
        revista = re.search(r"(?i)tributaci[oó]n\s*&\s*desarrollo|tributo\s*&\s*aduanas|revista", titulo)
        # Fuera los renglones que son solo el nombre de un archivo («REVISTA-No-7-TRIBUTACION-DESARROLLO»).
        cuerpo = [x for x in parrafos(p["content"]["rendered"]) if not re.fullmatch(r"[\w\-–.()°º]+", x)]
        guardar_item({
            "titulo": re.sub(r"\s*[–-]\s*IPIDET$", "", titulo), "tipo": "Revistas" if revista else "Artículos",
            "autores": "", "fecha": p["date"][:10],
            "descripcion": "" if not revista else " ".join(cuerpo[:2])[:300],
            "parrafos": [] if revista else cuerpo, "archivo_url": archivo,
            "acceso": "publico", "publicado": True, "destacado": False,
            "origen": {"wp_id": f"post:{p['id']}", "wp_link": p["link"]},
        }, portada_de(p))
    por_nombre = {unquote(m["source_url"].rsplit("/", 1)[-1]): m["source_url"] for m in media}
    for x in LIBROS_PAGINA:
        archivo = x["archivo_url"]
        if archivo.startswith("media:"):
            usados.add(archivo[6:])
            archivo = por_nombre.get(archivo[6:], "")
        guardar_item({"titulo": x["titulo"], "tipo": x["tipo"], "autores": x.get("autores", ""), "fecha": x["fecha"],
                      "descripcion": "", "parrafos": [], "archivo_url": archivo, "acceso": "socios",
                      "publicado": bool(archivo), "destacado": x["wp_id"].endswith("td8"),
                      "origen": {"wp_id": x["wp_id"], "wp_link": "https://ipidet.org/biblioteca-ipidet/"}}, x["portada"])
    for m in media:
        nombre = unicodedata.normalize("NFC", unquote(m["source_url"].rsplit("/", 1)[-1]))
        if nombre in usados or nombre.startswith(NO_TRAER) or nombre not in DOCUMENTOS:
            if nombre.startswith(NO_TRAER):
                contar("biblioteca: PDF que no se traen (datos personales o de terceros)")
            continue
        titulo, tipo, acceso, publicado = DOCUMENTOS[nombre]
        usados.add(nombre)
        guardar_item({"titulo": titulo, "tipo": tipo, "autores": "", "fecha": m["date"][:7], "descripcion": "",
                      "parrafos": [], "archivo_url": m["source_url"], "acceso": acceso, "publicado": publicado,
                      "destacado": False, "origen": {"wp_id": f"media:{m['id']}", "wp_link": m["source_url"]}})


def asegurar_tipos() -> None:
    """Agrega «Asamblea» y «Foro» a los tipos de evento si el catálogo ya se guardó sin ellos."""
    doc = db.config.find_one({"_id": "tipos_evento"})
    if doc and not PROBAR:
        faltan = [t for t in ("Foro", "Asamblea") if t not in (doc.get("valores") or [])]
        if faltan:
            db.config.update_one({"_id": "tipos_evento"}, {"$push": {"valores": {"$each": faltan}}})
            catalogos.invalidar()


def main() -> None:
    print("Leyendo ipidet.org…")
    posts = todas("posts", _embed="wp:featuredmedia")
    media = todas("media", mime_type="application/pdf", _fields="id,date,title,source_url,post")
    print(f"{len(posts)} entradas y {len(media)} PDF")
    asegurar_tipos()
    migrar_eventos(posts)
    migrar_biblioteca(posts, media)
    print(("Haría:" if PROBAR else "Hecho:"))
    for k, v in sorted(resumen.items()):
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
