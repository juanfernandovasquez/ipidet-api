"""Google Drive: subir documentos de egresos directo al Drive de IPIDET (decisión del usuario, 2026-12-13).

El archivo NO se guarda en la plataforma: llega del navegador, se valida y se envía al Drive en la misma petición;
la plataforma guarda solo el enlace (`egresos.archivos`). Si el archivo pesa más de 1 MB, el servidor web lo
mantiene un instante en un temporal mientras lo recibe, y se borra al terminar.

Cuenta: la que se conecta una vez con `python conectar_drive.py` (recomendado: administracion@). Permiso mínimo
`drive.file`: la plataforma solo ve los archivos y carpetas que ella misma crea. Crea su carpeta raíz
(«IPIDET — Documentos de egresos») y dentro una por año y una por mes; se pueden mover o compartir en el Drive sin
que se rompa nada (guardamos el id, no la ruta).

Variables (solo en .env y Render, nunca en el código): GOOGLE_DRIVE_CLIENT_ID, GOOGLE_DRIVE_CLIENT_SECRET,
GOOGLE_DRIVE_REFRESH_TOKEN. Sin ellas, `disponible()` es False y la pantalla lo dice.
"""
import io
import logging
import os

from config.mongo_client import db

logger = logging.getLogger(__name__)
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
CARPETA_RAIZ = "IPIDET — Documentos de egresos"
MESES = ["01 Enero", "02 Febrero", "03 Marzo", "04 Abril", "05 Mayo", "06 Junio", "07 Julio", "08 Agosto",
         "09 Septiembre", "10 Octubre", "11 Noviembre", "12 Diciembre"]
MAX_BYTES = 15 * 1024 * 1024
_CONFIG = "drive_egresos"

# Tipos aceptados, reconocidos por los primeros bytes (R13: nunca por la extensión que manda el navegador)
_FIRMAS = [
    (b"%PDF", "application/pdf", "pdf"),
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"<?xml", "application/xml", "xml"),
    (b"\xef\xbb\xbf<?xml", "application/xml", "xml"),
    (b"PK\x03\x04", "application/zip", "zip"),   # ZIP de SUNAT (XML + PDF); también DOCX y XLSX
]
_OFFICE = {"docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
           "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def disponible() -> bool:
    return all(os.getenv(k) for k in ("GOOGLE_DRIVE_CLIENT_ID", "GOOGLE_DRIVE_CLIENT_SECRET", "GOOGLE_DRIVE_REFRESH_TOKEN"))


def _servicio():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    cred = Credentials(None, refresh_token=os.getenv("GOOGLE_DRIVE_REFRESH_TOKEN"),
                       client_id=os.getenv("GOOGLE_DRIVE_CLIENT_ID"), client_secret=os.getenv("GOOGLE_DRIVE_CLIENT_SECRET"),
                       token_uri="https://oauth2.googleapis.com/token", scopes=SCOPES)
    return build("drive", "v3", credentials=cred, cache_discovery=False)


def tipo_de_archivo(raw: bytes, nombre: str = "") -> tuple[str, str]:
    """(mime, extensión) según la firma de bytes; ValueError si no es un tipo aceptado."""
    for firma, mime, ext in _FIRMAS:
        if raw.startswith(firma):
            if ext == "zip":   # un DOCX o XLSX también empieza con PK: se respeta la extensión si es de Office
                pedida = (nombre.rsplit(".", 1)[-1] if "." in nombre else "").lower()
                if pedida in _OFFICE:
                    return _OFFICE[pedida], pedida
            return mime, ext
    raise ValueError("Sube un PDF, una imagen (JPG o PNG), un XML, un ZIP de SUNAT o un archivo de Word o Excel.")


def _carpeta(svc, nombre: str, padre: str | None) -> str:
    """Id de la carpeta `nombre` dentro de `padre` (la crea si no existe; solo ve las que creó la plataforma)."""
    q = ["mimeType = 'application/vnd.google-apps.folder'", "trashed = false",
         "name = '" + nombre.replace("\\", "\\\\").replace("'", "\\'") + "'"]
    if padre:
        q.append(f"'{padre}' in parents")
    r = svc.files().list(q=" and ".join(q), fields="files(id)", pageSize=1, spaces="drive").execute()
    if r.get("files"):
        return r["files"][0]["id"]
    meta = {"name": nombre, "mimeType": "application/vnd.google-apps.folder", **({"parents": [padre]} if padre else {})}
    return svc.files().create(body=meta, fields="id").execute()["id"]


def _raiz(svc) -> str:
    doc = db.config.find_one({"_id": _CONFIG}) or {}
    rid = doc.get("carpeta_id")
    if rid:
        try:
            f = svc.files().get(fileId=rid, fields="id, trashed").execute()
            if not f.get("trashed"):
                return rid
        except Exception:  # noqa: BLE001 — borrada o sin acceso: se crea otra
            pass
    rid = _carpeta(svc, CARPETA_RAIZ, None)
    db.config.update_one({"_id": _CONFIG}, {"$set": {"carpeta_id": rid}}, upsert=True)
    return rid


def subir(raw: bytes, nombre: str, fecha: str, nombre_original: str = "") -> dict:
    """Sube el archivo a «IPIDET — Documentos de egresos / AAAA / MM Mes» con ese nombre. Devuelve {id, url, nombre}.
    Nada se escribe en disco ni en la base: solo se devuelve el enlace."""
    if not disponible():
        raise ValueError("El Drive todavía no está conectado (falta correr `python conectar_drive.py` y poner las "
                         "variables GOOGLE_DRIVE_* en Render).")
    if not raw:
        raise ValueError("El archivo está vacío.")
    if len(raw) > MAX_BYTES:
        raise ValueError(f"El archivo pesa {len(raw) / 1048576:.1f} MB; el máximo es 15 MB.")
    mime, ext = tipo_de_archivo(raw, nombre_original)
    from googleapiclient.http import MediaIoBaseUpload
    svc = _servicio()
    anio, mes = (fecha or "")[:4], (fecha or "")[5:7]
    carpeta = _raiz(svc)
    if anio.isdigit():
        carpeta = _carpeta(svc, anio, carpeta)
        if mes.isdigit() and 1 <= int(mes) <= 12:
            carpeta = _carpeta(svc, MESES[int(mes) - 1], carpeta)
    final = nombre if nombre.lower().endswith("." + ext) else f"{nombre}.{ext}"
    media = MediaIoBaseUpload(io.BytesIO(raw), mimetype=mime, resumable=len(raw) > 5 * 1024 * 1024)
    f = svc.files().create(body={"name": final, "parents": [carpeta]}, media_body=media,
                           fields="id, webViewLink, name").execute()
    return {"id": f["id"], "url": f.get("webViewLink") or f"https://drive.google.com/file/d/{f['id']}/view", "nombre": f.get("name") or final}
