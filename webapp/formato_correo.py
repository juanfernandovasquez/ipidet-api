"""Formato de las respuestas de la Cola de emails (pedido del usuario, 2027-01-01: que se vean como las Comunicaciones).

La respuesta se guarda como texto con unas pocas marcas, no como HTML: así sirve igual para la cola, Telegram, las FAQs y lo que
el agente aprende. Nadie ve las marcas: el editor de la cola las muestra ya con formato (`formatoCorreo` de ipidet.js, que
entiende lo mismo que este módulo) y al enviar salen como HTML.

    **negrita** · «- » lista · «1. » pasos · «## » subtítulo · [texto](https://…) enlace (solo en su línea: botón)
    dos o más líneas seguidas «Banco: BCP» → recuadro de datos · una dirección https://… suelta → enlace"""
import html as _html
import re

_LISTA = re.compile(r"^\s*[-•*]\s+(.+)$")
_PASO = re.compile(r"^\s*(\d{1,2})[.)]\s+(.+)$")
_DATO = re.compile(r"^\s*(?:\*\*)?([A-ZÁÉÍÓÚÑ][^:*\n]{1,38}):(?:\*\*)?\s+(\S.{0,200})$")
_BOTON = re.compile(r"^\s*\[([^\]\n]{1,80})\]\((https?://[^\s)]+)\)\s*$")
_EN_LINEA = re.compile(r"\[(?P<t>[^\]\n]+)\]\((?P<u>https?://[^\s)]+)\)|(?P<s>https?://[^\s<>\"']*[^\s<>\"'.,;:)\]*])|\*\*(?P<b>(?=\S)[^\n]+?)\*\*")
IMAGEN = re.compile(r"\[\s*imagen\s*:\s*([^\]\n]+?)\s*\]", re.I)

_ENLACE = "color:#1d6fb8;text-decoration:underline;word-break:break-word"


def _e(t: str) -> str:
    return _html.escape(t or "")


def _enlace(url: str, texto: str = "") -> str:
    return f'<a href="{_e(url)}" style="{_ENLACE}" target="_blank" rel="noopener">{texto or _e(url)}</a>'


def _en_linea(t: str) -> str:
    partes, ultimo = [], 0
    for m in _EN_LINEA.finditer(t):
        partes.append(_e(t[ultimo:m.start()]))
        if m["b"]:
            partes.append(f"<strong>{_en_linea(m['b'])}</strong>")
        else:
            partes.append(_enlace(m["u"] or m["s"], _en_linea(m["t"]) if m["t"] else ""))
        ultimo = m.end()
    return "".join(partes) + _e(t[ultimo:])


def _tipo(linea: str) -> str:
    return ("imagen" if IMAGEN.search(linea) else "titulo" if linea.startswith("## ") else "boton" if _BOTON.match(linea)
            else "lista" if _LISTA.match(linea) else "paso" if _PASO.match(linea)
            else "dato" if _DATO.match(linea) and "://" not in linea.split(" ")[0] else "texto")


def _imagen(linea: str, imagenes: dict[str, str]) -> str:
    partes, ultimo = [], 0
    for m in IMAGEN.finditer(linea):
        partes.append(_en_linea(linea[ultimo:m.start()]))
        nombre = m.group(1).strip()
        url = imagenes.get(nombre.lower())
        partes.append(f'<img src="{_e(url)}" alt="{_e(nombre)}" style="max-width:100%;height:auto;display:block;margin:8px 0;border-radius:8px">'
                      if url else _e(m.group(0)))
        ultimo = m.end()
    return "".join(partes) + _en_linea(linea[ultimo:])


def a_html(texto: str, imagenes: dict[str, str] | None = None) -> str:
    """El cuerpo de la respuesta, con estilos en línea (los programas de correo ignoran las hojas de estilo)."""
    salida = []
    for bloque in re.split(r"\n\s*\n", (texto or "").replace("\r\n", "\n").strip()):
        lineas = [l.rstrip() for l in bloque.split("\n") if l.strip()]
        i = 0
        while i < len(lineas):
            tipo, j = _tipo(lineas[i]), i + 1
            while j < len(lineas) and _tipo(lineas[j]) == tipo:
                j += 1
            grupo, i = lineas[i:j], j
            if tipo == "dato" and len(grupo) > 1:
                filas = "".join(
                    f'<tr><td style="padding:3px 14px 3px 0;color:#64748b;vertical-align:top;width:110px">{_e(m[1])}</td>'
                    f'<td style="padding:3px 0;vertical-align:top;word-break:break-word;color:#1e293b">{_en_linea(re.sub(r"^[*][*](.*)[*][*]$", r"\1", m[2]))}</td></tr>'
                    for m in map(_DATO.match, grupo))
                salida.append('<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:12px 16px;margin:0 0 16px">'
                              f'<table role="presentation" style="border-collapse:collapse;font-size:14px;line-height:1.5">{filas}</table></div>')
            elif tipo in ("lista", "paso"):
                patron, etiqueta = (_LISTA, "ul") if tipo == "lista" else (_PASO, "ol")
                desde = f' start="{int(_PASO.match(grupo[0])[1])}"' if tipo == "paso" else ""
                salida.append(f'<{etiqueta}{desde} style="margin:0 0 16px;padding-left:22px">' + "".join(
                    f'<li style="margin:0 0 6px">{_en_linea(patron.match(l).groups()[-1])}</li>' for l in grupo) + f"</{etiqueta}>")
            elif tipo == "titulo":
                salida += [f'<p style="margin:20px 0 8px;font-size:16px;font-weight:bold;color:#1e3a5f">{_en_linea(l[3:])}</p>' for l in grupo]
            elif tipo == "boton":
                salida += ['<p style="margin:0 0 16px"><a href="{}" target="_blank" rel="noopener" style="display:inline-block;background:#1f5130;color:#ffffff;'
                           'padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:600">{}</a></p>'.format(_e(m[2]), _e(m[1].replace("**", "")))
                           for m in map(_BOTON.match, grupo)]
            elif tipo == "imagen":
                salida += [f'<div style="margin:0 0 16px">{_imagen(l, imagenes or {})}</div>' for l in grupo]
            else:
                salida.append('<p style="margin:0 0 16px">' + "<br>\n".join(_en_linea(l) for l in grupo) + "</p>")
    return "\n".join(salida)


def a_texto(texto: str) -> str:
    """Sin marcas: para la versión de solo texto del correo, Telegram y lo que lee el agente para aprender."""
    t = re.sub(r"(?m)^## ", "", texto or "")
    t = re.sub(r"\*\*(?=\S)([^\n]+?)\*\*", r"\1", t)
    return re.sub(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)", lambda m: m[2] if m[1] == m[2] else f"{m[1]}: {m[2]}", t)


# ── El correo que llegó, para leerlo en la cola ──

_CITA = re.compile(r"(?m)^(?:\s*>|\s*(?:El|On) [^\n]{6,160}(?:\n[^\n]{0,120})?(?:escribió|wrote):|-{2,}\s*(?:Mensaje original|Original Message|Forwarded message|Mensaje reenviado)"
                   r"|_{10,}\s*$|\*?(?:De|From):\*? [^\n]+\n\*?(?:Enviado|Fecha|Sent|Date)[^\n]*:)", re.I)


def _legible(t: str) -> str:
    t = re.sub(r"\n[ \t]*(?:\n[ \t]*)+", "\n\n", t.strip())
    partes, ultimo = [], 0
    for m in re.finditer(r"https?://[^\s<>\"']*[^\s<>\"'.,;:)\]*]", t):
        url = m.group(0)
        corto = url if len(url) <= 60 else re.match(r"https?://([^/?#]+)", url)[1] + "/…"
        partes += [_e(t[ultimo:m.start()]), f'<a href="{_e(url)}" title="{_e(url)}" target="_blank" rel="noopener noreferrer nofollow">{_e(corto)}</a>']
        ultimo = m.end()
    return ("".join(partes) + _e(t[ultimo:])).replace("\n", "<br>")


def recibido(texto: str) -> str:
    """Párrafos, enlaces y la conversación citada plegada. Es texto de un tercero: todo va escapado."""
    texto = (texto or "").replace("\r\n", "\n")
    m = _CITA.search(texto)
    propio, citado = (texto[:m.start()], texto[m.start():]) if m else (texto, "")
    salida = f"<div>{_legible(propio)}</div>" if propio.strip() else ""
    if citado.strip():
        citado = re.sub(r"(?m)^\s*(?:>\s?)+", "", citado)
        abierto = " open" if len(propio.strip()) < 40 else ""     # un reenvío: lo importante está ahí
        salida += f'<details class="correo-citado"{abierto}><summary>Mensajes anteriores</summary><div>{_legible(citado)}</div></details>'
    return salida
