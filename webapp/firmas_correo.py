"""Firmas de las personas del equipo en las respuestas de la Cola de emails (con el diseño que usan en Gmail).

Viven en `config.correo_firmas` y se editan en /inbox/configuracion (R10): nombre, cargo, teléfono, dirección, web y
la cuenta desde la que esa firma sale sola. El agente cierra sus borradores con la firma general de su configuración
(«Saludos cordiales, / Equipo IPIDET»); al enviar, la despedida se conserva y el nombre general se cambia por la firma
elegida. Lo que el agente envía sin revisión lleva siempre la general: ninguna persona lo revisó.
"""
import html as _html
import re
import secrets

from config import catalogos
from config.mongo_client import db

_config = db.config
_ID = "correo_firmas"

EQUIPO, NINGUNA = "equipo", "ninguna"
CAMPOS = {"nombre": 80, "cargo": 80, "telefono": 40, "direccion": 160, "web": 120}
MAX_FIRMAS = 20
_WEB = re.compile(r"^(https?://)?[\w-]+(\.[\w-]+)+(/[^\s\"'<>]*)?$", re.I)


def listar() -> list[dict]:
    return (_config.find_one({"_id": _ID}) or {}).get("valores") or []


def validar(filas, cuentas) -> tuple[list[dict], dict]:
    """(firmas limpias, errores {fila: {campo: mensaje}}). Una firma por cuenta como máximo."""
    conocidas = {f["id"] for f in listar()}
    limpias, errores, tomadas, usados = [], {}, {}, set()
    for i, fila in enumerate(filas[:MAX_FIRMAS] if isinstance(filas, list) else []):
        fila = fila if isinstance(fila, dict) else {}
        f = {c: re.sub(r"\s+", " ", str(fila.get(c) or "")).strip() for c in CAMPOS}
        mal = {c: f"Máximo {tope} caracteres" for c, tope in CAMPOS.items() if len(f[c]) > tope}
        if not f["nombre"]:
            mal["nombre"] = "Escribe el nombre"
        if f["web"] and not _WEB.match(f["web"]):
            mal["web"] = "Escribe una dirección como www.ejemplo.org"
        f["cuenta"] = str(fila.get("cuenta") or "").strip().lower()
        if f["cuenta"]:
            if f["cuenta"] not in cuentas:
                mal["cuenta"] = "Esa cuenta no está entre las que responden"
            elif f["cuenta"] in tomadas:
                mal["cuenta"] = f"Esa cuenta ya firma con {tomadas[f['cuenta']]}"
            else:
                tomadas[f["cuenta"]] = f["nombre"]
        ident = str(fila.get("id") or "")
        f["id"] = ident if ident in conocidas and ident not in usados else secrets.token_hex(5)
        usados.add(f["id"])
        if mal:
            errores[str(i)] = mal
        limpias.append(f)
    return limpias, errores


def guardar(firmas: list[dict]) -> None:
    _config.update_one({"_id": _ID}, {"$set": {"valores": firmas}}, upsert=True)


# ── Qué firma lleva una respuesta ──────────────────────────────────────────────

def valida(clave: str, firmas: list[dict]) -> bool:
    return clave in (EQUIPO, NINGUNA) or any(f["id"] == clave for f in firmas)


def por_cuenta(firmas: list[dict]) -> dict[str, str]:
    return {f["cuenta"]: f["id"] for f in firmas if f.get("cuenta")}


def de_correo(doc: dict, cuenta: str, firmas: list[dict]) -> str:
    """La que eligió el equipo en ese correo; si no, la de la cuenta desde la que se responde; si no, la general."""
    elegida = doc.get("firma") or ""
    if elegida and valida(elegida, firmas):
        return elegida
    return por_cuenta(firmas).get((cuenta or "").lower(), EQUIPO)


def nombre_de(clave: str, firmas: list[dict]) -> str:
    if clave == NINGUNA:
        return "Sin firma"
    return next((f["nombre"] for f in firmas if f["id"] == clave), general()[1] or "Firma general")


def general() -> tuple[str, str]:
    """(despedida, nombre) de la firma general: «Saludos cordiales,» y «Equipo IPIDET»."""
    lineas = [l.strip() for l in (catalogos.get_agente_config().get("firma") or "").splitlines() if l.strip()]
    if len(lineas) > 1 and lineas[0].endswith(","):
        return lineas[0], "\n".join(lineas[1:])
    return "", "\n".join(lineas)


def _patron(texto: str) -> str:
    return r"\s+".join(re.escape(p) for p in texto.split())


def sin_firma(texto: str, firmas: list[dict] | None = None) -> str:
    """El mensaje sin el nombre que lo cierra (la general o el de una persona, en su propia línea o pegado a la
    despedida). La despedida se conserva: es parte de lo que se escribe."""
    texto = (texto or "").replace("\r\n", "\n").rstrip()
    despedida, nombre = general()
    for n in filter(None, [nombre, *(f["nombre"] for f in (listar() if firmas is None else firmas))]):
        inicio = r"(?:\A|\n)[ \t]*" + (rf"|(?<=[\s.]){_patron(despedida)}\s+" if despedida else "")
        m = re.search(rf"({inicio}){_patron(n)}[\s.]*\Z", texto)
        if m:
            return texto[:m.end(1)].rstrip()
    return texto


def como_texto(f: dict) -> str:
    return "\n".join(f[c] for c in CAMPOS if f.get(c))


def como_html(f: dict, logo: str = "") -> str:
    """La firma tal como sale de Gmail: logo a la izquierda, línea gris y datos a la derecha."""
    def linea(campo: str, tamano: str, color: str, negrita: bool = False) -> str:
        if not f.get(campo):
            return ""
        valor = (f'<span style="font-size:{tamano};font-family:Arial,sans-serif;color:{color};'
                 f'font-weight:{700 if negrita else 400}">{_html.escape(f[campo])}</span>')
        if campo == "web":
            url = f["web"] if re.match(r"https?://", f["web"], re.I) else f"https://{f['web']}"
            valor = f'<a href="{_html.escape(url)}" style="text-decoration:none" target="_blank">{valor}</a>'
        return f'<p style="line-height:1.38;margin:0">{valor}</p>'

    persona = linea("nombre", "13.5pt", "#4f4f4f", True) + linea("cargo", "9pt", "#1a8e3a", True)
    datos = (linea("telefono", "8.5pt", "#555555") + linea("direccion", "8.5pt", "#555555")
             + linea("web", "8.5pt", "#1976d2", True))
    imagen = (f'<td style="border:0;border-right:1.25pt solid #cfcfcf;vertical-align:top;padding:32pt 19pt 5pt 5pt">'
              f'<img src="{_html.escape(logo)}" width="172" alt="IPIDET" '
              'style="display:block;border:0;width:172px;max-width:100%;height:auto"></td>') if logo else ""
    return ('<table cellpadding="0" cellspacing="0" style="border:0;border-collapse:collapse"><tbody><tr>'
            f'{imagen}<td style="border:0;vertical-align:top;padding:5pt 5pt 5pt {"19pt" if logo else "0"}">{persona}'
            f'{"<br>" if datos else ""}{datos}</td></tr></tbody></table>')


def aplicar(texto: str, clave: str, firmas: list[dict], logo: str = "") -> dict:
    """{cuerpo, texto, html}: lo que escribió el equipo y la firma aparte. La general va dentro del cuerpo."""
    cuerpo = sin_firma(texto, firmas)
    f = next((x for x in firmas if x["id"] == clave), None)
    if f:
        return {"cuerpo": cuerpo, "texto": como_texto(f), "html": como_html(f, logo)}
    if clave == EQUIPO and general()[1] and cuerpo:
        despedida, nombre = general()
        salto = "\n" if cuerpo.splitlines()[-1].rstrip().endswith(",") else "\n\n"
        cuerpo = f"{cuerpo}{salto}{nombre}"
    return {"cuerpo": cuerpo, "texto": "", "html": ""}
