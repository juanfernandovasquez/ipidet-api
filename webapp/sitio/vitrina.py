"""Lo que la página web muestra para vender: cifras, profesiones de los asociados, beneficios y la foto de portada.

Todo sale de la base (R10). Lo único escrito a mano son los textos editables de /sitio/contenido.
Se guarda en caché unos minutos: son datos que cambian poco y el inicio se visita mucho.
"""
import re

from config import catalogos
from config.mongo_client import db
from webapp.sitio import biblioteca, config, eventos, imagenes, portadas

# Íconos de los beneficios: se eligen por palabras del título (el texto lo escribe el equipo).
_ICONOS = (("convers", "micro"), ("grabac", "play"), ("public", "libro"), ("revista", "libro"), ("comit", "personas"),
           ("ifa", "globo"), ("internac", "globo"), ("congres", "globo"), ("tarifa", "recibo"), ("precio", "recibo"),
           ("constan", "premio"), ("directorio", "personas"), ("bibliot", "libro"), ("consejo", "escudo"))

# Profesiones de la ficha (members.titulo) agrupadas para mostrarlas; el resto va a «otras profesiones».
_PROFESIONES = (("Contadores", r"^contad"), ("Abogados", r"^abogad"), ("Economistas", r"econom"))


def icono_beneficio(titulo: str) -> str:
    palabras = re.findall(r"\w+", (titulo or "").lower())
    return next((ic for clave, ic in _ICONOS if any(p.startswith(clave) for p in palabras)), "check")


def beneficios() -> list[dict]:
    return [{"titulo": t, "texto": x, "icono": icono_beneficio(t)} for t, x in config.cargar().get("beneficios") or []]


def profesiones() -> dict:
    """{total, filas: [{nombre, n, pct}], lima_pct} de los asociados activos."""
    def _calcular():
        cuenta, total, lima = {}, 0, 0
        for m in db.members.find({"estado": "activo"}, {"titulo": 1, "ubicacion": 1}):
            total += 1
            lima += (m.get("ubicacion") or "").strip().lower() == "lima"
            t = (m.get("titulo") or "").strip().lower()
            nombre = next((n for n, rx in _PROFESIONES if re.search(rx, t)), "Otras profesiones")
            cuenta[nombre] = cuenta.get(nombre, 0) + 1
        orden = [n for n, _ in _PROFESIONES] + ["Otras profesiones"]
        filas = [{"nombre": n, "n": cuenta.get(n, 0), "pct": round(100 * cuenta.get(n, 0) / total) if total else 0}
                 for n in orden if cuenta.get(n)]
        return {"total": total, "filas": filas, "lima_pct": round(100 * lima / total) if total else 0}
    return catalogos._cached("vitrina_profesiones", _calcular)


def cifras(cfg: dict, anios: int) -> list[dict]:
    """Las cifras de confianza del inicio: calculadas, más las que el equipo agregue a mano."""
    def _calcular():
        res = [{"valor": anios, "texto": "años de trayectoria", "contar": True}]
        if cfg.get("mostrar_cifra_socios") and cfg.get("cifra_socios"):
            res.append({"valor": cfg["cifra_socios"], "texto": "asociados", "contar": True})
        en_vivo = eventos.asistentes_ultimo_anio()
        if en_vivo >= 100:
            res.append({"valor": f"+{en_vivo // 100 * 100:,}", "texto": "asistentes a nuestros eventos en los últimos 12 meses", "contar": False})
        rev = biblioteca.ultima_revista()
        n = biblioteca.numero_revista(rev)
        if n:
            res.append({"valor": f"N.º {n}", "texto": "de nuestra revista Tributación & Desarrollo", "contar": False})
        res += [{"valor": v, "texto": t, "contar": False} for v, t in cfg.get("cifras") or []]
        return res[:4]
    return catalogos._cached(f"vitrina_cifras_{anios}", _calcular)


def foto_portada(cfg: dict) -> str:
    """La foto de la portada: la elegida en /sitio/contenido o la primera foto del evento más reciente que tenga fotos."""
    propia = config.url_segura(cfg.get("portada_foto", ""), imagen=True)
    if propia:
        return propia

    def _buscar():
        ev = db.eventos_ipidet.find_one({"fotos_ids.0": {"$exists": True}, "estado": {"$ne": "cancelado"}},
                                        {"fotos_ids": 1}, sort=[("fecha", -1)])
        return imagenes.url(ev["fotos_ids"][0]) if ev else ""
    return catalogos._cached("vitrina_foto", _buscar)


def fotos_recientes(n: int = 6) -> list[dict]:
    """[{url, alt}] de los últimos eventos para la galería del inicio; `alt` es el texto para lectores de pantalla."""
    def _buscar():
        res = []
        for ev in db.eventos_ipidet.find({"fotos_ids.0": {"$exists": True}, "estado": {"$ne": "cancelado"},
                                          "publicar_web": {"$ne": False}}, {"fotos_ids": 1, "titulo": 1, "fecha": 1}, sort=[("fecha", -1)]).limit(4):
            alt = f"Foto del evento «{portadas.titulo_legible(ev.get('titulo', ''))}», {portadas._fecha_larga(ev.get('fecha', ''))}"
            res += [{"url": imagenes.url(x), "alt": alt} for x in (ev.get("fotos_ids") or [])[:3]]
        return res[:n]
    return catalogos._cached("vitrina_fotos", _buscar)


def testimonios() -> list[dict]:
    return [{"frase": f.strip().strip("«»\""), "nombre": n, "cargo": c} for f, n, c in config.cargar().get("testimonios") or []]


# Las redes de las que IPIDET o sus asociados forman parte. Solo ellas salen con su logo («Nuestra red internacional»);
# el resto (SUNAT, Tribunal Fiscal…) va como enlace de texto, para que nadie lea un respaldo que no existe.
REDES_PROPIAS = ("ILADT", "IFA", "IFA Perú")


def enlaces_interes() -> list[dict]:
    return [{"nombre": n, "logo": config.url_segura(l, imagen=True), "web": config.url_segura(w), "red": n in REDES_PROPIAS}
            for n, l, w in config.cargar().get("enlaces_interes") or [] if n and config.url_segura(w)]


def cuota_mensual(cuotas: dict) -> str:
    """«S/ 65 al mes» a partir de la cuota anual de Lima."""
    anual = cuotas.get("cuota_anual")
    return config.soles(round(anual / 12)) if anual else ""
