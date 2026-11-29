"""Biblioteca de IPIDET: revistas, libros, artículos y documentos (colección `biblioteca`).

Cada publicación:
  titulo, tipo (catálogo «tipos_biblioteca»), autores, fecha (AAAA-MM-DD, AAAA-MM o AAAA), descripcion,
  parrafos [str] (texto del artículo, si lo tiene), portada_id (web_imagenes), archivo_url (PDF o Drive),
  acceso (ACCESOS), publicado (bool), destacado (bool), origen {wp_id, wp_link} si vino de WordPress.

Acceso: el texto y el enlace del archivo solo llegan a quien puede verlos (igual que las grabaciones).
Se administra en Sitio web → Biblioteca; la página pública es /web/biblioteca.
"""
import re
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from urllib.parse import urlencode

from config import catalogos
from config.mongo_client import db
from webapp.sitio import config, imagenes

biblioteca_col = db.biblioteca
router = APIRouter()

ACCESOS = {
    "publico":     "Todos",
    "registrados": "Personas con cuenta",
    "socios":      "Solo socios activos",
}


def asegurar_indices() -> None:
    for claves, opciones in (([("origen.wp_id", 1)], {"unique": True, "sparse": True}),
                             ([("publicado", 1), ("fecha", -1)], {})):
        try:
            biblioteca_col.create_index(claves, **opciones)
        except Exception as e:  # noqa: BLE001
            print(f"[sitio] Aviso: índice biblioteca.{claves}: {e}")


def puede(item: dict, persona: dict | None) -> bool:
    acceso = item.get("acceso") if item.get("acceso") in ACCESOS else "socios"
    if acceso == "publico":
        return True
    if not persona or not persona.get("registrada"):
        return False
    return acceso == "registrados" or bool(persona.get("socio"))


def _para_web(item: dict, persona: dict | None, con_texto: bool = False) -> dict:
    ok = puede(item, persona)
    res = {"_id": str(item["_id"]), "titulo": item.get("titulo", ""), "tipo": item.get("tipo", ""),
           "autores": item.get("autores", ""), "fecha": item.get("fecha", ""),
           "descripcion": item.get("descripcion", ""), "portada": imagenes.url(item.get("portada_id", "")),
           "acceso": item.get("acceso", "socios"), "acceso_texto": ACCESOS.get(item.get("acceso"), ACCESOS["socios"]),
           "puede": ok, "tiene_archivo": bool(item.get("archivo_url")), "tiene_texto": bool(item.get("parrafos")),
           "destacado": bool(item.get("destacado"))}
    if ok:
        res["archivo"] = config.url_segura(item.get("archivo_url", ""))
        if con_texto:
            res["parrafos"] = item.get("parrafos") or []
    return res


def listado(persona: dict | None) -> list[dict]:
    """Lo publicado, más reciente primero. Sin el enlace ni el texto de lo que la persona no puede ver."""
    orden = {t: i for i, t in enumerate(catalogos.get_catalogo("tipos_biblioteca"))}
    filas = list(biblioteca_col.find({"publicado": True}, {"parrafos": 0}).sort([("fecha", -1), ("titulo", 1)]))
    # Destacados primero; luego por tipo, en el orden del catálogo (revistas y libros antes que documentos).
    filas.sort(key=lambda x: (not x.get("destacado"), orden.get(x.get("tipo"), 99)))
    return [_para_web(x, persona) for x in filas]


def ver(item_id: str, persona: dict | None) -> dict | None:
    if not config.id_valido(item_id):
        return None
    item = biblioteca_col.find_one({"_id": ObjectId(item_id), "publicado": True})
    return _para_web(item, persona, con_texto=True) if item else None


def tipos_usados(filas: list[dict]) -> list[str]:
    usados = {f["tipo"] for f in filas}
    orden = [t for t in catalogos.get_catalogo("tipos_biblioteca") if t in usados]
    return orden + sorted(usados - set(orden) - {""})


# ── Panel: Sitio web → Biblioteca ─────────────────────────────────────────────

def _volver(**q) -> RedirectResponse:
    return RedirectResponse("/sitio/biblioteca" + ("?" + urlencode(q) if q else ""), status_code=303)


def _limpio(f: dict) -> dict:
    t = lambda k, n=300: re.sub(r"\s+", " ", str(f.get(k) or "")).strip()[:n]  # noqa: E731
    titulo = t("titulo", 250)
    if not titulo:
        raise ValueError("Falta el título.")
    fecha = t("fecha", 10)
    if fecha and not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", fecha):
        raise ValueError("La fecha va como AAAA, AAAA-MM o AAAA-MM-DD.")
    archivo = t("archivo_url", 1000)
    if archivo and not config.url_segura(archivo).startswith("http"):
        raise ValueError("El enlace del archivo debe empezar con https://")
    tipo = t("tipo", 60)
    if tipo and tipo not in catalogos.get_catalogo("tipos_biblioteca"):
        raise ValueError("Elige un tipo de la lista (se edita en Configuración).")
    parrafos = [p.strip() for p in str(f.get("texto") or "").replace("\r", "").split("\n\n") if p.strip()][:400]
    return {"titulo": titulo, "tipo": tipo, "autores": t("autores", 300), "fecha": fecha,
            "descripcion": str(f.get("descripcion") or "").strip()[:1500], "archivo_url": archivo,
            "parrafos": parrafos, "acceso": f.get("acceso") if f.get("acceso") in ACCESOS else "socios",
            "publicado": f.get("publicado") == "1", "destacado": f.get("destacado") == "1"}


@router.get("/sitio/biblioteca")
def panel(request: Request, buscar: str = ""):
    from webapp.sitio.panel import _pintar
    q = {}
    if buscar.strip():
        q = {"titulo": {"$regex": re.escape(buscar.strip()[:80]), "$options": "i"}}
    filas = list(biblioteca_col.find(q).sort([("fecha", -1), ("titulo", 1)]).limit(500))
    for x in filas:
        x["_id"] = str(x["_id"])
        x["portada"] = imagenes.url(x.get("portada_id", ""))
        x["texto"] = "\n\n".join(x.get("parrafos") or [])
    return _pintar(request, "sitio_biblioteca.html", filas=filas, accesos=ACCESOS, buscar=buscar,
                   tipos=catalogos.get_catalogo("tipos_biblioteca"),
                   total=biblioteca_col.count_documents({}), publicados=biblioteca_col.count_documents({"publicado": True}))


@router.post("/sitio/biblioteca/guardar")
async def guardar(request: Request):
    from webapp.sitio.panel import _solo_admin
    _solo_admin(request)
    form = await request.form()
    f = {k: v for k, v in form.items() if isinstance(v, str)}
    try:
        datos = _limpio(f)
        portada = form.get("portada")
        if portada is not None and getattr(portada, "filename", ""):
            datos["portada_id"] = imagenes.guardar(await portada.read(imagenes.MAX_ORIGINAL + 1), "panel", lado=900)
    except ValueError as e:
        return _volver(error=str(e))
    datos["updated_at"] = datetime.now(timezone.utc)
    item_id = f.get("id", "")
    if item_id:
        if not config.id_valido(item_id):
            raise HTTPException(404)
        biblioteca_col.update_one({"_id": ObjectId(item_id)}, {"$set": datos})
    else:
        datos["created_at"] = datos["updated_at"]
        biblioteca_col.insert_one(datos)
    return _volver(ok="Publicación guardada.")


@router.post("/sitio/biblioteca/{item_id}/eliminar")
def eliminar(request: Request, item_id: str):
    from webapp.sitio.panel import _solo_admin
    _solo_admin(request)
    if config.id_valido(item_id):
        biblioteca_col.delete_one({"_id": ObjectId(item_id)})
    return _volver(ok="Publicación eliminada.")
