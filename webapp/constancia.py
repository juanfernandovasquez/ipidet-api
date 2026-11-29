"""
Generación de PDF para Constancia de Asociado — IPIDET.
Usa fpdf2 (ya en requirements.txt).
"""
import os
from datetime import date as _date

from fpdf import FPDF

from config import catalogos

_LOGO_PATH  = os.path.join(os.path.dirname(__file__), "..", "mockup_assets", "logo.png")
_FIRMA_PATH = os.path.join(os.path.dirname(__file__), "..", "mockup_assets", "firma_presidenta.png")


def _imagen(clave: str, archivo: str):
    """Lo cargado en la sección IPIDET (logo o firma del firmante); si no hay, el archivo de siempre."""
    import io
    cargado = catalogos.get_imagen_org(clave)
    if cargado:
        return io.BytesIO(cargado[0])
    return archivo if os.path.exists(archivo) else None

_MESES = {
    1: "enero", 2: "febrero", 3: "marzo", 4: "abril",
    5: "mayo", 6: "junio", 7: "julio", 8: "agosto",
    9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
}


def _fecha_larga(d: _date) -> str:
    return f"{d.day} de {_MESES[d.month]} de {d.year}"


def generar_constancia_pdf(
    nombre_completo: str,   # en MAYÚSCULAS
    titulo: str,            # "Contador", "Abogada", etc.
    dni: str | None,
    tipo_socio: str,        # "ordinario", "filial", etc.
    tratamiento: str,       # "el señor" | "la señora"
    fecha_emision: _date | None = None,
) -> bytes:
    """Devuelve los bytes del PDF de constancia."""
    fecha = fecha_emision or _date.today()
    org = catalogos.get_organizacion()

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(left=25, top=25, right=25)
    pdf.set_auto_page_break(auto=False)
    pdf.add_page()

    # ── Logo ──────────────────────────────────────────────────────────────
    logo_w = 52
    logo = _imagen("logo", _LOGO_PATH)
    if logo:
        logo_x = (210 - logo_w) / 2
        pdf.image(logo, x=logo_x, y=25, w=logo_w)
    pdf.ln(42)

    # ── Título ─────────────────────────────────────────────────────────────
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 8, "CERTIFICADO DE ASOCIADO", align="C", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(6)

    # Línea divisoria
    pdf.set_draw_color(34, 139, 34)  # verde
    pdf.set_line_width(0.8)
    pdf.line(25, pdf.get_y(), 185, pdf.get_y())
    pdf.ln(8)

    # ── Cuerpo ──────────────────────────────────────────────────────────────
    pdf.set_font("Helvetica", "", 11)
    pdf.set_text_color(30, 30, 30)

    tipo_label = tipo_socio.lower() if tipo_socio else "ordinario"

    dni_text = ""
    if dni:
        id_verb = "identificada" if tratamiento.startswith("la") else "identificado"
        dni_text = f", {id_verb} con DNI N° {dni},"

    parrafo1 = (
        "El Instituto Peruano de Investigación y Desarrollo Tributario - IPIDET, "
        f"certifica que {tratamiento} {nombre_completo}{dni_text} es asociado(a) "
        f"{tipo_label} de esta institución."
    )

    parrafo2 = (
        "Extendemos el presente certificado a solicitud del interesado(a), "
        "para los fines que estime conveniente."
    )

    pdf.set_font("Helvetica", "", 11)
    pdf.multi_cell(0, 7, parrafo1, align="J")
    pdf.ln(5)
    pdf.multi_cell(0, 7, parrafo2, align="J")
    pdf.ln(12)

    # ── Fecha ───────────────────────────────────────────────────────────────
    pdf.set_font("Helvetica", "", 11)
    pdf.cell(0, 7, f"Lima, {_fecha_larga(fecha)}", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(14)

    # ── Institución ─────────────────────────────────────────────────────────
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 6, "INSTITUTO PERUANO DE INVESTIGACION Y DESARROLLO TRIBUTARIO", align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(24)

    # ── Firma ────────────────────────────────────────────────────────────────
    firma_w = 60   # ancho de la imagen de firma en mm
    firma_x = (210 - firma_w) / 2
    firma = _imagen("firma", _FIRMA_PATH)
    if firma:
        info = pdf.image(firma, x=firma_x, y=pdf.get_y(), w=firma_w)
        firma_h = getattr(info, "rendered_height", 0) or firma_w * (167 / 291)  # alto real de la imagen
        pdf.set_y(pdf.get_y() + firma_h)
    # Línea bajo la firma (o sola si no hay imagen)
    pdf.set_draw_color(30, 30, 30)
    pdf.set_line_width(0.5)
    pdf.line(firma_x, pdf.get_y(), firma_x + firma_w, pdf.get_y())
    pdf.ln(4)

    # ── Nombre y cargo ──────────────────────────────────────────────────────
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(30, 30, 30)
    pdf.cell(0, 6, org["firmante_nombre"], align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, org["firmante_cargo"], align="C", new_x="LMARGIN", new_y="NEXT")

    # ── Footer ──────────────────────────────────────────────────────────────
    footer_y = 267
    pdf.set_y(footer_y)
    pdf.set_draw_color(34, 139, 34)
    pdf.set_line_width(1.5)
    pdf.line(25, footer_y, 25, footer_y + 12)
    pdf.set_line_width(0.3)
    pdf.set_draw_color(200, 200, 200)
    pdf.rect(27, footer_y, 158, 12)

    pdf.set_xy(30, footer_y + 2)
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(80, 80, 80)
    contacto = "  |  ".join(v for v in (org["email"], org["web"], org["telefono"]) if v)
    pdf.cell(0, 4, contacto, new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(30)
    pdf.cell(0, 4, org["ciudad"])

    return bytes(pdf.output())


# ── Emisión (panel y página web usan la misma) ────────────────────────────────

TRATAMIENTOS = ("el señor", "la señora")


def emitir(member_id: str, tratamiento: str, origen: str, email_destino: str = "", por: str = "") -> tuple[str, bytes]:
    """Genera la constancia de un socio y la guarda (con el PDF) en `constancias`. Devuelve (id, pdf).

    `origen`: «panel» (la envía el equipo) o «web» (la genera el socio en Mi cuenta). Es el mismo documento.
    El PDF queda guardado para que el socio vuelva a descargar exactamente lo que se emitió."""
    from datetime import datetime, timezone
    from bson import Binary
    from config.mongo_client import db
    socio = db.members.find_one({"member_id": member_id})
    if not socio:
        raise ValueError("Socio no encontrado.")
    tratamiento = tratamiento if tratamiento in TRATAMIENTOS else "el señor"
    hoy = _date.today()
    pdf = generar_constancia_pdf(
        nombre_completo=f"{socio.get('apellidos', '')} {socio.get('nombres', '')}".strip().upper(),
        titulo=socio.get("titulo", ""), dni=socio.get("dni") or None,
        tipo_socio=socio.get("tipo_socio", "ordinario"), tratamiento=tratamiento, fecha_emision=hoy)
    cid = db.constancias.insert_one({
        "member_id": member_id, "fecha_emision": hoy.isoformat(), "email_destino": email_destino,
        "tratamiento": tratamiento, "origen": origen, "por": por, "datos": Binary(pdf),
        "created_at": datetime.now(timezone.utc)}).inserted_id
    return str(cid), pdf


def de_socio(member_id: str, limite: int = 20) -> list[dict]:
    """Constancias emitidas a un socio (las que guardaron su PDF), más recientes primero."""
    from config.mongo_client import db
    filas = db.constancias.find({"member_id": member_id, "datos": {"$exists": True}}, {"datos": 0}).sort("created_at", -1).limit(limite)
    return [{**f, "_id": str(f["_id"])} for f in filas]


def nombre_archivo(member_id: str, fecha_iso: str) -> str:
    return f"Constancia_IPIDET_{member_id}_{fecha_iso.replace('-', '')}.pdf"
