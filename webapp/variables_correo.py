"""Variables {{...}} de las comunicaciones a socios (envío directo, campañas por lotes y programados).

Los valores salen de la base en el momento del envío (R10): la deuda de cada socio, el período
elegido en los filtros, los medios de pago del catálogo y los datos de la organización. Así una
misma plantilla sirve para cualquier año y nunca lleva montos escritos a mano.
"""
import re

from bson import ObjectId

from config import catalogos
from webapp import db as pdb

ESTADOS_CON_DEUDA = catalogos.ESTADOS_CON_DEUDA

# (variable, qué pone) — se listan en la pantalla de Comunicaciones.
VARIABLES: list[tuple[str, str]] = [
    ("nombre_corto",       "Nombre y primer apellido: «Juan Pérez»"),
    ("tratamiento",        "C.P.C., Dr., Econ. … según su título (vacío si no aplica)"),
    ("nombres",            "Solo los nombres"),
    ("apellidos",          "Solo los apellidos"),
    ("nombre",             "Apellidos y nombres, como en el padrón"),
    ("numero_registro",    "Código de asociado: IPIDET-0123"),
    ("periodo",            "Período elegido en los filtros"),
    ("monto",              "Lo que debe del período elegido"),
    ("periodos_adeudados", "Todos los períodos con deuda: «2025 y 2026»"),
    ("deuda_total",        "Suma de lo que debe en todos los períodos"),
    ("deuda_vencida",      "Lo que ya venció (sin las cuotas de fraccionamiento que aún no vencen)"),
    ("detalle_deuda",      "Tabla con lo que debe, período por período (y sus cuotas vencidas)"),
    ("como_pagar",         "Bloque «¿Cómo pagar?»: enlace para pagar en línea y cuentas de IPIDET"),
    ("enlace_pago",        "Dirección para pagar en línea desde su cuenta de la página web"),
    ("enlace_web",         "Dirección para ingresar a su cuenta de la página web"),
    ("correo_ingreso",     "El correo del socio con el que ingresa a la página web"),
    ("medios_pago",        "Medios de pago (catálogo de Configuración)"),
    ("cuentas_pago",       "Cuentas de IPIDET para pagar, un recuadro por cuenta (IPIDET y consejo → Cuentas)"),
    ("org_email",          "Email de contacto de la organización"),
    ("org_telefono",       "Teléfono de la organización"),
    ("org_web",            "Sitio web de la organización"),
    ("firmante",           "Nombre del firmante (Configuración)"),
    ("firmante_cargo",     "Cargo del firmante"),
]

# Variables que solo tienen sentido si el socio debe algo.
_VARS_DEUDA_PERIODO = ("monto",)
_VARS_DEUDA_TOTAL = ("periodos_adeudados", "deuda_total", "deuda_vencida", "detalle_deuda")
VARS_DE_DEUDA = _VARS_DEUDA_PERIODO + _VARS_DEUDA_TOTAL   # un mensaje que las usa es de cobranza

_RE_VAR = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
_PARTICULAS = {"de", "del", "la", "las", "los", "y", "san"}


def _titulo_propio(texto: str) -> str:
    palabras = (texto or "").strip().lower().split()
    return " ".join(p if (i and p in _PARTICULAS) else p[:1].upper() + p[1:] for i, p in enumerate(palabras))


def trato_de(m: dict) -> dict:
    """Nombre de un socio para un correo: «Juan Carlos Pérez Gómez», «Juan Pérez», su tratamiento («C.P.C.») y el
    saludo «Estimado(a) C.P.C. Juan Pérez». `m` = ficha de members (nombres, apellidos, titulo)."""
    nombres = _titulo_propio(m.get("nombres", ""))
    apellidos = _titulo_propio(m.get("apellidos", ""))
    primer_apellido = apellidos.split(" ")[0] if apellidos else ""
    if primer_apellido.lower() in _PARTICULAS:
        primer_apellido = apellidos
    corto = " ".join(x for x in (nombres.split(" ")[0] if nombres else "", primer_apellido) if x)
    trat = catalogos.get_tratamiento(m.get("titulo"))
    return {"nombre_completo": " ".join(x for x in (nombres, apellidos) if x), "nombre_corto": corto,
            "tratamiento": trat, "saludo": "Estimado(a) " + " ".join(x for x in (trat, corto or "asociado(a)") if x)}


def _soles(monto: float) -> str:
    return f"S/ {monto:,.2f}"  # mismo formato que el filtro `soles` de la web


def _cuentas() -> list[dict]:
    from webapp.sitio import pagos
    return pagos.datos_cuentas()


def _esc(texto: str) -> str:
    return texto.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _lista(items: list[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " y " + items[-1]


def _precio_producto(producto_id: str | None, cache: dict) -> float:
    if not producto_id:
        return 0.0
    if producto_id not in cache:
        try:
            prod = pdb.productos_col.find_one({"_id": ObjectId(producto_id)}, {"precio": 1})
        except Exception:
            prod = None
        cache[producto_id] = float((prod or {}).get("precio") or 0)
    return cache[producto_id]


def saldo_de_pago(pago: dict, cache: dict | None = None) -> float:
    """Lo que el socio falta pagar de un registro de payments, según su estado. Si su empresa tiene la factura al
    crédito por cobrar, la deuda es de la empresa: al socio no se le cobra (0)."""
    cache = {} if cache is None else cache
    estado = pago.get("estado")
    if estado not in ESTADOS_CON_DEUDA:
        return 0.0
    if pago.get("_id") and pdb.a_cargo_de_empresa(pago):
        return 0.0
    if estado == "fraccionamiento":
        cuotas = pago.get("cuotas") or []
        pendiente = sum(c.get("monto") or 0 for c in cuotas if c.get("estado") != "pagado")
        sin_cuota = max(0.0, (pago.get("monto_objetivo") or 0) - sum(c.get("monto") or 0 for c in cuotas))
        return round(pendiente + sin_cuota, 2)
    descuento = float((pago.get("descuento") or {}).get("monto") or 0)
    total = pago.get("monto_total") or max(0.0, _precio_producto(pago.get("producto_id"), cache) - descuento)
    if estado == "parcial":
        return round(max(0.0, total - sum(p.get("monto") or 0 for p in pago.get("pagos_parciales") or [])), 2)
    return round(total, 2)


def _fecha(f: str) -> str:
    return f"{f[8:10]}/{f[5:7]}/{f[:4]}" if len(f or "") == 10 else ""


def _detalle_html(c: dict) -> str:
    """Tabla de lo que debe (correo HTML con estilos en línea)."""
    td = 'style="padding:7px 14px 7px 0;border-bottom:1px solid #e2e8f0;vertical-align:top"'
    filas = []
    for x in c.get("lineas") or []:
        nota = ""
        if x["vencidas"]:
            v = x["vencidas"]
            s_ = "s" if len(v) > 1 else ""
            nota = (f'<br><span style="color:#b91c1c;font-size:12px">Vencida{s_}: cuota{s_} '
                    f'{_lista([str(q["numero"]) for q in v])} de {v[0]["de"]}</span>')
        if x["proximas"]:
            q = x["proximas"][0]
            nota += (f'<br><span style="color:#64748b;font-size:12px">Próxima: cuota {q["numero"]} de {q["de"]}, '
                     f'vence el {_fecha(q["fecha_venc"])}</span>')
        filas.append(f'<tr><td {td}><strong>{_esc(x["periodo"])}</strong></td><td {td}>{_esc(x["concepto"])}{nota}</td>'
                     f'<td {td} align="right"><strong>{_soles(x["saldo"])}</strong></td></tr>')
    if not filas:
        return ""
    th = 'style="padding:6px 14px 6px 0;color:#64748b;font-weight:600;border-bottom:2px solid #cbd5e1"'
    total = (f'<tr><td colspan="2" style="padding:9px 14px 7px 0"><strong>Total pendiente</strong></td>'
             f'<td style="padding:9px 0 7px" align="right"><strong>{_soles(c["total"])}</strong></td></tr>')
    return ('<table style="border-collapse:collapse;margin:12px 0;font-size:14px;color:#1e293b;width:100%">'
            f'<tr><th align="left" {th}>Período</th><th align="left" {th}>Concepto</th><th align="right" {th}>Pendiente</th></tr>'
            + "".join(filas) + total + "</table>")


def _url_web(ruta: str) -> str:
    from webapp.sitio import config as sitio_config
    base = str(sitio_config.cargar().get("url_base") or "").rstrip("/")   # la única dirección de la página web
    return f"{base}{ruta}" if base.startswith("https://") and sitio_config.publicada() else ""


def enlace_pago() -> str:
    """Mi cuenta → Cuotas de la página web, donde el socio ve lo que debe y lo paga ("" si la web no está publicada)."""
    return _url_web("/cuenta#cuotas")


_CAJA = ('<table role="presentation" width="100%" style="border-collapse:separate;border:1px solid #e2e8f0;border-radius:8px;'
         'margin:10px 0;background:#f8fafc;font-size:14px;color:#1e293b"><tr><td style="padding:12px 16px">{}</td></tr></table>')


def _cuentas_html(cuentas: list[dict], numero: int = 0) -> str:
    """Un recuadro por cuenta, con cada dato en su fila. El titular va una sola vez si todas son del mismo.
    Con `numero`, los títulos siguen esa numeración."""
    titulares = {c["titular"] for c in cuentas if c["titular"]}
    comun = titulares.pop() if len(titulares) == 1 and all(c["titular"] for c in cuentas) else ""
    partes = []
    for n, c in enumerate(cuentas):
        filas = c["filas"] + ([("Titular", c["titular"])] if c["titular"] and not comun else [])
        titulo = (f"{numero + n}. " if numero else "") + c["titulo"]
        partes.append(_CAJA.format(
            f'<strong>{_esc(titulo)}</strong><table role="presentation" style="border-collapse:collapse;margin-top:6px;font-size:14px">'
            + "".join(f'<tr><td style="padding:3px 14px 3px 0;color:#64748b;vertical-align:top;width:105px">{_esc(k)}</td>'
                      f'<td style="padding:3px 0;vertical-align:top;word-break:break-word">{_esc(v)}</td></tr>' for k, v in filas)
            + "</table>"))
    if comun:
        partes.append(f'<p style="margin:4px 0 12px;font-size:13px;color:#64748b">Titular: {_esc(comun)}</p>')
    return "".join(partes)


def _como_pagar(org: dict, cuentas: list[dict]) -> str:
    email = _esc(org.get("email", ""))
    varias = bool(cuentas)
    partes = ['<p style="margin:18px 0 4px;font-size:16px"><strong>¿Cómo pagar?</strong></p>']
    url = enlace_pago()
    if url:
        partes.append(_CAJA.format(
            f'<strong>{"1. " if varias else ""}En la página web</strong>'
            '<br><span style="color:#64748b">Ingrese con su correo: verá lo que debe y podrá pagarlo o informar su depósito.</span>'
            f'<br><a href="{url}" style="display:inline-block;margin-top:10px;background:#1f5130;color:#ffffff;'
            'padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:600">Ver y pagar mi deuda</a>'))
    if cuentas:
        partes.append(_cuentas_html(cuentas, 2 if url else 1))
    else:
        partes.append(f'<p style="margin:8px 0">Si prefiere depositar o transferir, escríbanos a {email} y le '
                      'enviamos los datos de la cuenta.</p>')
    partes.append('<p style="margin:12px 0"><strong>Después de pagar</strong>, envíenos la constancia a '
                  f'{email}' + (" o infórmela desde su cuenta en la página web" if url else "")
                  + ". Con ella registramos su pago y emitimos su comprobante.</p>")
    return "".join(partes)


def contexto(member_ids: list[str], periodo: str | None) -> dict[str, dict]:
    """Valores por socio. Pocas consultas para toda la lista: la deuda sale de `cobranza.cartera` (la misma que
    usan los segmentos de cobranza), así el correo dice exactamente lo que muestra la plataforma."""
    from webapp import cobranza
    periodo = periodo or catalogos.get_periodo_actual()
    org = catalogos.get_organizacion()
    cuentas = _cuentas()
    comunes = {
        "periodo":        periodo,
        "medios_pago":    _lista(catalogos.get_catalogo("medios_pago")),
        "cuentas_pago":   _cuentas_html(cuentas),
        "org_email":      org.get("email", ""),
        "org_telefono":   org.get("telefono", ""),
        "org_web":        org.get("web", ""),
        "firmante":       _titulo_propio(org.get("firmante_nombre", "")),
        "firmante_cargo": org.get("firmante_cargo", ""),
        "como_pagar":     _como_pagar(org, cuentas),
        "enlace_pago":    enlace_pago(),
        "enlace_web":     _url_web("/ingresar"),
    }
    ids = [m for m in dict.fromkeys(member_ids) if m]
    socios = {m["member_id"]: m for m in pdb.members_col.find(
        {"member_id": {"$in": ids}}, {"member_id": 1, "nombres": 1, "apellidos": 1, "titulo": 1, "emails": 1})}
    car = cobranza.cartera(ids) if ids else {}

    out = {}
    for mid in ids:
        m = socios.get(mid, {})
        nombres = _titulo_propio(m.get("nombres", ""))
        apellidos = _titulo_propio(m.get("apellidos", ""))
        primer_apellido = apellidos.split(" ")[0] if apellidos else ""
        if primer_apellido.lower() in _PARTICULAS:  # «De la Cruz»: se deja completo
            primer_apellido = apellidos
        c = car.get(mid) or {"lineas": [], "total": 0.0, "exigible": 0.0}
        d = {x["periodo"]: x["saldo"] for x in c["lineas"]}
        out[mid] = {
            **comunes,
            "nombres":            nombres,
            "apellidos":          apellidos,
            "nombre_corto":       " ".join(x for x in (nombres.split(" ")[0] if nombres else "", primer_apellido) if x),
            "tratamiento":        catalogos.get_tratamiento(m.get("titulo")),
            "correo_ingreso":     pdb.correo_principal(m) or "",
            "numero_registro":    mid,
            "member_id":          mid,
            "monto":              _soles(d[periodo]) if d.get(periodo) else "",
            "periodos_adeudados": _lista(sorted(d)),
            "deuda_total":        _soles(c["total"]) if c["total"] > 0 else "",
            "deuda_vencida":      _soles(c["exigible"]) if c["exigible"] > 0 else "",
            "detalle_deuda":      _detalle_html(c),
            "deuda_num":          c["total"],   # no es variable: para medir lo recuperado después
        }
    return out


def muestra(periodo: str | None) -> dict:
    """Vista previa sin destinatarios: los datos comunes reales y los del socio como «variable»."""
    vals = {k: f"«{k}»" for k, _ in VARIABLES}
    vals.update(contexto(["__muestra__"], periodo)["__muestra__"])
    for k in ("nombres", "apellidos", "nombre_corto", "tratamiento", "numero_registro", "member_id",
              "correo_ingreso", "monto", "periodos_adeudados", "deuda_total", "deuda_vencida", "detalle_deuda"):
        vals[k] = f"«{k}»"
    return vals


def usadas(*textos: str) -> set[str]:
    return {m.group(1) for t in textos for m in _RE_VAR.finditer(t or "")}


def sustituir(texto: str, destinatario: dict, valores: dict | None) -> str:
    """Reemplaza las variables. Sin `valores` (Público u otro origen) usa lo que trae el destinatario."""
    nombre = destinatario.get("nombre", "")
    vals = {"nombre": nombre or "asociado(a)", "titulo": destinatario.get("titulo", ""),
            "ubicacion": destinatario.get("ubicacion", ""), "estado_pago": destinatario.get("estado_pago", "")}
    vals.update(valores or {})
    vals.setdefault("nombre_corto", nombre)
    texto = _RE_VAR.sub(lambda m: str(vals.get(m.group(1), "")), texto or "")
    return re.sub(r"(?<=\S)  +(?=\S)", " ", texto)  # «Estimado(a)  Juan» cuando no hay tratamiento


def sin_deuda(destinatarios: list[dict], valores: dict[str, dict], asunto: str, cuerpo: str) -> list[dict]:
    """Destinatarios a los que el mensaje les hablaría de una deuda que no tienen."""
    vars_usadas = usadas(asunto, cuerpo)
    pide_periodo = bool(vars_usadas & set(_VARS_DEUDA_PERIODO))
    pide_total = bool(vars_usadas & set(_VARS_DEUDA_TOTAL))
    if not (pide_periodo or pide_total):
        return []
    malos = []
    for d in destinatarios:
        v = valores.get(d.get("member_id", ""), {})
        if (pide_periodo and not v.get("monto")) or (pide_total and not v.get("deuda_total")):
            malos.append(d)
    return malos


def falta_completar(*textos: str) -> bool:
    return any("[COMPLETAR" in (t or "").upper() for t in textos)
