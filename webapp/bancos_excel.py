"""Excel de la conciliación bancaria del mes, para el contador (pedido del usuario, 2026-12-14: «lo ven personas, no
máquinas: detallado, vistoso, entendible, legible, sin saturar una sola vista»).

Una hoja por tema, cada una con su título, columnas claras, fechas reales, montos con formato y totales con fórmulas:
  Resumen · Ingresos · Egresos · Gastos bancarios · Pendientes · Extracto del banco · No están en el banco
Ingresos y Egresos muestran cada movimiento del banco y, debajo (agrupables con el «+» de Excel), los documentos
que lo sustentan. Todo sale de lo conciliado por campo clave (R8): nada se deduce aquí.
"""
import io
import re
from datetime import date, datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins

from config import catalogos
from config.mongo_client import db

FUENTE = "Arial"
VERDE, VERDE_CLARO, GRIS, GRIS_CLARO = "146C3B", "E8F3EC", "475569", "F1F5F9"
AMBAR, AMBAR_CLARO, ROJO = "B45309", "FEF3C7", "B91C1C"
MONEDA = '#,##0.00;(#,##0.00);"-"'
FECHA = "dd/mm/yyyy"
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "setiembre", "octubre",
          "noviembre", "diciembre")
_TIPOS_DOC = {"boleta": "Boleta", "factura": "Factura", "recibo": "Recibo", "nota_credito": "Nota de crédito"}

_fina = Side(style="thin", color="CBD5E1")
_borde_abajo = Border(bottom=_fina)
_borde_total = Border(top=Side(style="thin", color=GRIS), bottom=Side(style="double", color=GRIS))


def _f(bold=False, color="1E293B", size=10, italic=False) -> Font:
    return Font(name=FUENTE, bold=bold, color=color, size=size, italic=italic)


def _relleno(color: str) -> PatternFill:
    return PatternFill("solid", start_color=color, end_color=color)


def _fecha(v):
    if isinstance(v, datetime):
        return v.date()
    try:
        return date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def _mes_texto(periodo: str) -> str:
    try:
        return f"{_MESES[int(periodo[5:7]) - 1].capitalize()} {periodo[:4]}"
    except (ValueError, IndexError):
        return periodo


# ── Datos: cada movimiento con los documentos que lo sustentan ───────────────

def _documentos(m: dict, cache: dict) -> list[dict]:
    """Los documentos ligados a un movimiento (por FK), una fila por documento."""
    from bson import ObjectId
    from webapp import egresos
    pre = cache["pre"]
    docs = []
    for v in (m.get("conciliacion") or {}).get("vinculos") or []:
        oid = ObjectId(v["id"]) if ObjectId.is_valid(str(v.get("id"))) else None
        monto = abs(float(v.get("monto") or 0))
        if v["tipo"] == "comprobante":
            c = pre.comprobantes.get(oid) or {}
            docs.append({"tipo": _TIPOS_DOC.get(c.get("tipo"), (c.get("tipo") or "").capitalize()), "numero": c.get("numero") or "",
                         "fecha": c.get("fecha_emision"), "quien": c.get("empresa") or c.get("destinatario_nombre") or "",
                         "doc_id": c.get("ruc_empresa") or c.get("destinatario_dni") or "",
                         "concepto": c.get("producto_nombre") or c.get("concepto") or "", "monto": monto, "medio": ""})
        elif v["tipo"] in ("pago", "cuota", "parcial"):
            p = pre.pagos.get(oid) or {}
            fila = p if v["tipo"] == "pago" else next(
                (x for x in p.get("cuotas" if v["tipo"] == "cuota" else "pagos_parciales") or []
                 if str(x.get("numero")) == str(v.get("numero"))), {})
            nombre, _, concepto = (v.get("etiqueta") or "").partition(" — ")
            docs.append({"tipo": (fila.get("tipo_comprobante") or "").capitalize() or "Sin comprobante",
                         "numero": fila.get("num_comprobante") or "", "fecha": p.get("fecha_emision_comprobante"),
                         "quien": nombre, "doc_id": p.get("member_id") or "",
                         "concepto": concepto + (f" (cuota {v.get('numero')})" if v["tipo"] == "cuota" else ""),
                         "monto": monto, "medio": fila.get("medio_pago") or ""})
        elif v["tipo"] == "deposito":
            dep = pre.depositos.get(oid) or {}
            for p in dep.get("partes") or []:
                c = pre.comprobantes.get(ObjectId(p["comprobante_id"])) if ObjectId.is_valid(p["comprobante_id"]) else {}
                c = c or {}
                docs.append({"tipo": _TIPOS_DOC.get(c.get("tipo"), (c.get("tipo") or "").capitalize()), "numero": c.get("numero") or "",
                             "fecha": c.get("fecha_emision"), "quien": c.get("empresa") or c.get("destinatario_nombre") or "",
                             "doc_id": c.get("ruc_empresa") or c.get("destinatario_dni") or "",
                             "concepto": (c.get("producto_nombre") or c.get("concepto") or "")
                                         + (f" (cuota {p['cuota']})" if p.get("cuota") else ""),
                             "monto": round(float(p["monto"]), 2), "medio": dep.get("medio") or "",
                             "pago": f"Depósito N.º {dep.get('numero')}"})
        elif v["tipo"] == "orden":
            o = pre.ordenes.get(oid) or {}
            docs.append({"tipo": "Pedido web", "numero": o.get("codigo") or "", "fecha": o.get("fecha_pago"),
                         "quien": o.get("nombre") or o.get("email") or "", "doc_id": "",
                         "concepto": o.get("descripcion") or "", "monto": monto, "medio": "Página web"})
        elif v["tipo"] in ("egreso", "pago_egreso"):
            if v["tipo"] == "pago_egreso":
                pg = pre.pagos_egreso.get(oid) or {}
                lista = sorted((pre.egresos[ObjectId(i)] for i in pg.get("egreso_ids") or []
                                if ObjectId.is_valid(i) and ObjectId(i) in pre.egresos), key=lambda x: x.get("numero") or 0)
                pago_txt = f"Pago N.º {pg.get('numero')}"
            else:
                lista, pago_txt = [pre.egresos.get(oid) or {}], ""
            for x in lista:
                prov = pre.proveedores.get(ObjectId(x["proveedor_id"])) if ObjectId.is_valid(str(x.get("proveedor_id"))) else None
                reemb = pre.proveedores.get(ObjectId(x["reembolsar_a_id"])) if ObjectId.is_valid(str(x.get("reembolsar_a_id"))) else None
                prov, reemb = prov or {}, reemb or {}
                docs.append({"tipo": x.get("tipo_doc") or "Sin documento", "numero": x.get("numero_doc") or "",
                             "fecha": x.get("fecha_documento"), "quien": prov.get("nombre") or "", "doc_id": prov.get("ruc") or "",
                             "concepto": x.get("concepto") or "", "monto": round(egresos.a_pagar(x), 2),
                             "medio": x.get("medio_pago") or "", "egreso": x.get("numero"), "pago": pago_txt,
                             "categoria": x.get("categoria") or "", "reembolso": reemb.get("nombre") or "",
                             "archivo": egresos.nombre_documento(x, proveedor=prov, reembolso=reemb)})
    return docs


class _Precarga:
    """Todo lo ligado del mes en pocas consultas (Atlas tarda ~0,2 s por consulta: nunca una por documento).
    Imita `find_one` de cada colección sobre lo ya traído."""

    def __init__(self, movs: list[dict]):
        from bson import ObjectId
        from webapp import egresos
        ids: dict[str, set] = {}
        for m in movs:
            for v in (m.get("conciliacion") or {}).get("vinculos") or []:
                if ObjectId.is_valid(str(v.get("id"))):
                    ids.setdefault(v["tipo"], set()).add(ObjectId(v["id"]))
        trae = lambda col, tipos: {d["_id"]: d for d in col.find({"_id": {"$in": list(set().union(*[ids.get(t, set()) for t in tipos]))}})}  # noqa: E731
        from webapp import ingresos
        self.depositos = trae(ingresos.depositos_col, ("deposito",))
        ids.setdefault("comprobante", set()).update(
            ObjectId(p["comprobante_id"]) for d in self.depositos.values() for p in d.get("partes") or []
            if ObjectId.is_valid(p["comprobante_id"]))
        self.comprobantes = trae(db.comprobantes, ("comprobante",))
        self.pagos = trae(db.payments, ("pago", "cuota", "parcial"))
        self.ordenes = trae(db.web_ordenes, ("orden",))
        self.pagos_egreso = trae(egresos.pagos_col, ("pago_egreso",))
        eg_ids = ids.get("egreso", set()) | {ObjectId(i) for p in self.pagos_egreso.values() for i in p.get("egreso_ids") or []
                                             if ObjectId.is_valid(i)}
        self.egresos = {d["_id"]: d for d in egresos.egresos_col.find({"_id": {"$in": list(eg_ids)}})}
        prov = {ObjectId(x[k]) for x in self.egresos.values() for k in ("proveedor_id", "reembolsar_a_id")
                if ObjectId.is_valid(str(x.get(k)))}
        self.proveedores = {d["_id"]: d for d in egresos.proveedores_col.find({"_id": {"$in": list(prov)}}, {"nombre": 1, "ruc": 1})}


def _datos(estado_id) -> dict | None:
    from bson import ObjectId
    from webapp import bancos
    e = db.bancos_estados.find_one({"_id": ObjectId(str(estado_id))}) if ObjectId.is_valid(str(estado_id)) else None
    if not e:
        return None
    crudos = list(db.bancos_movimientos.find({"estado_id": e["_id"]}).sort([("fecha", 1), ("orden", 1)]))
    cache, movs = {"pre": _Precarga(crudos)}, []
    for m in crudos:
        c = m.get("conciliacion") or {}
        conciliado = c.get("estado") == "conciliado"
        docs = _documentos(m, cache) if conciliado else []
        movs.append({**m, "conciliado": conciliado, "docs": docs, "categoria": c.get("categoria") or "",
                     "nota": c.get("nota") or "", "diferencia": round(abs(m["monto"]) - sum(d["monto"] for d in docs), 2) if docs else 0})
    fuera = bancos.fuera_del_banco(e["desde"], e["hasta"])
    return {"estado": e, "movs": movs, "fuera": fuera}


# ── Estilos de hoja ───────────────────────────────────────────────────────────

def _titulo(ws, titulo: str, subtitulo: str, ancho: int) -> int:
    ws.sheet_view.showGridLines = False
    ws["A1"] = titulo
    ws["A1"].font = _f(True, VERDE, 15)
    ws["A2"] = subtitulo
    ws["A2"].font = _f(False, GRIS, 10, italic=True)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ancho)
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ancho)
    ws.row_dimensions[1].height = 24
    return 4


def _encabezado(ws, fila: int, columnas: list[tuple[str, int]]) -> None:
    for i, (texto, ancho) in enumerate(columnas, 1):
        c = ws.cell(row=fila, column=i, value=texto)
        c.font = _f(True, "FFFFFF")
        c.fill = _relleno(VERDE)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = ancho
    ws.row_dimensions[fila].height = 30
    ws.freeze_panes = ws.cell(row=fila + 1, column=1)


def _celda(ws, fila, col, valor, formato=None, negrita=False, color="1E293B", fondo=None, envolver=False, sangria=0,
           italica=False):
    c = ws.cell(row=fila, column=col, value=valor)
    c.font = _f(negrita, color, italic=italica)
    if formato:
        c.number_format = formato
    if fondo:
        c.fill = _relleno(fondo)
    c.alignment = Alignment(vertical="top", wrap_text=envolver, indent=sangria)
    c.border = _borde_abajo
    return c


def _total(ws, fila, ancho, etiqueta, columnas_suma: dict, desde: int, hasta: int, col_etiqueta=1, criterio=None):
    """Fila de total con SUMA (o SUMAR.SI.CONJUNTO sobre las filas de movimiento, para no sumar dos veces el detalle)."""
    for col in range(1, ancho + 1):
        ws.cell(row=fila, column=col).border = _borde_total
        ws.cell(row=fila, column=col).fill = _relleno(GRIS_CLARO)
    ws.cell(row=fila, column=col_etiqueta, value=etiqueta).font = _f(True)
    for col in columnas_suma:
        letra = get_column_letter(col)
        if hasta < desde:
            formula = 0
        elif criterio:
            ccol, valor = criterio
            cl = get_column_letter(ccol)
            formula = f'=SUMIFS({letra}{desde}:{letra}{hasta},{cl}{desde}:{cl}{hasta},"{valor}")'
        else:
            formula = f"=SUM({letra}{desde}:{letra}{hasta})"
        c = ws.cell(row=fila, column=col, value=formula)
        c.number_format, c.font = MONEDA, _f(True)


def _impresion(ws, ancho_paginas=1, horizontal=True) -> None:
    ws.page_setup.orientation = "landscape" if horizontal else "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = ancho_paginas, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins = PageMargins(left=0.4, right=0.4, top=0.5, bottom=0.5)
    ws.oddFooter.center.text = "&P de &N"
    ws.oddFooter.center.font = FUENTE


# ── Hojas ─────────────────────────────────────────────────────────────────────

def _hoja_movimientos(wb, d: dict, ingresos: bool) -> tuple[str, int]:
    """Ingresos (abonos) o Egresos (cargos) conciliados con su detalle. Devuelve (nombre, fila del total)."""
    nombre = "Ingresos" if ingresos else "Egresos"
    ws = wb.create_sheet(nombre)
    if ingresos:
        cols = [("Fecha", 11), ("N.º de operación", 13), ("Descripción en el banco", 30), ("Monto en el banco", 14),
                ("Documento", 15), ("N.º", 14), ("Emitido", 11), ("Cliente", 32), ("RUC / DNI / N.º socio", 15),
                ("Concepto", 32), ("Medio de pago", 13), ("Monto del documento", 14), ("Comisión / diferencia", 14)]
    else:
        cols = [("Fecha", 11), ("N.º de operación", 13), ("Descripción en el banco", 30), ("Monto en el banco", 14),
                ("Pago / Egreso", 15), ("Documento", 15), ("N.º", 14), ("Fecha del doc.", 11), ("Proveedor", 30),
                ("RUC", 13), ("Concepto", 34), ("Nombre del documento", 44), ("Categoría", 22), ("Reembolso a", 18),
                ("Monto", 14), ("Comisión / diferencia", 14)]
    n = len(cols)
    signo = 1 if ingresos else -1
    movs = [m for m in d["movs"] if m["conciliado"] and m["docs"] and (m["monto"] > 0) == ingresos]
    fila = _titulo(ws, f"{nombre} conciliados — {_mes_texto(d['estado']['periodo'])}",
                   f"Cada {'abono' if ingresos else 'cargo'} del estado de cuenta (fila verde) con los documentos que lo "
                   f"sustentan debajo. Usa los botones «1 / 2» de la izquierda para ver solo los totales del banco o todo el detalle.", n)
    _encabezado(ws, fila, cols)
    ws.auto_filter.ref = f"A{fila}:{get_column_letter(n)}{fila}"
    primera = fila + 1
    fila += 1
    col_banco, col_doc, col_dif = 4, n - 1, n
    for m in movs:
        # Fila del movimiento del banco
        for col in range(1, n + 1):
            ws.cell(row=fila, column=col).fill = _relleno(VERDE_CLARO)
        _celda(ws, fila, 1, _fecha(m["fecha"]), FECHA, True, fondo=VERDE_CLARO)
        _celda(ws, fila, 2, m.get("operacion") or "", negrita=True, fondo=VERDE_CLARO)
        _celda(ws, fila, 3, m.get("descripcion") or "", negrita=True, fondo=VERDE_CLARO, envolver=True)
        _celda(ws, fila, col_banco, round(abs(m["monto"]), 2), MONEDA, True, fondo=VERDE_CLARO)
        resumen = f"{len(m['docs'])} documento{'s' if len(m['docs']) != 1 else ''}"
        if not ingresos and m["docs"] and m["docs"][0].get("pago"):
            resumen = f"{m['docs'][0]['pago']} · {resumen}"
        _celda(ws, fila, 5, resumen, color=GRIS, fondo=VERDE_CLARO, italica=True)
        # Diferencia = banco − documentos. En un abono de tarjeta sale negativa (la comisión es un costo: 752.96 − 780);
        # en un cargo, positiva cuando el banco cobró su comisión en el mismo cargo.
        if m["diferencia"]:
            _celda(ws, fila, col_dif, m["diferencia"], MONEDA, color=AMBAR, fondo=VERDE_CLARO)
        fila += 1
        for x in m["docs"]:
            if ingresos:
                valores = [None, None, None, None, x["tipo"], x["numero"], _fecha(x["fecha"]), x["quien"], x["doc_id"],
                           x["concepto"], x["medio"], x["monto"], None]
            else:
                valores = [None, None, None, None, f"Egreso N.º {x.get('egreso')}" if x.get("egreso") else "", x["tipo"],
                           x["numero"], _fecha(x["fecha"]), x["quien"], x["doc_id"], x["concepto"], x.get("archivo", ""),
                           x.get("categoria", ""), x.get("reembolso", ""), x["monto"], None]
            for col, v in enumerate(valores, 1):
                fmt = FECHA if isinstance(v, date) else (MONEDA if col == col_doc and v is not None else None)
                _celda(ws, fila, col, v, fmt, envolver=col in ((8, 9, 10, 11) if ingresos else (9, 11, 12, 13)),
                       sangria=1 if col == 5 else 0)
            ws.row_dimensions[fila].outline_level = 1
            fila += 1
    ultima = fila - 1
    if not movs:
        _celda(ws, fila, 1, f"No hay {nombre.lower()} conciliados en el mes.", italica=True, color=GRIS)
        fila += 1
    fila += 1
    # Totales: el del banco solo suma las filas del banco (columna E dice «N documento(s)» solo en ellas: se usa la fecha)
    _total(ws, fila, n, f"Total {nombre.lower()} del banco", {col_banco: None}, primera, ultima)
    ws.cell(row=fila, column=col_doc, value=f"=SUM({get_column_letter(col_doc)}{primera}:{get_column_letter(col_doc)}{ultima})"
            if ultima >= primera else 0).number_format = MONEDA
    ws.cell(row=fila, column=col_doc).font = _f(True)
    ws.cell(row=fila, column=col_dif, value=f"=SUM({get_column_letter(col_dif)}{primera}:{get_column_letter(col_dif)}{ultima})"
            if ultima >= primera else 0).number_format = MONEDA
    ws.cell(row=fila, column=col_dif).font = _f(True)
    ws.sheet_properties.outlinePr.summaryBelow = False
    _impresion(ws)
    return nombre, fila


def _hoja_gastos(wb, d: dict) -> int:
    ws = wb.create_sheet("Gastos bancarios")
    cols = [("Fecha", 11), ("N.º de operación", 13), ("Descripción en el banco", 38), ("Categoría", 34), ("Nota", 30), ("Monto", 14)]
    fila = _titulo(ws, f"Gastos y otros movimientos sin documento — {_mes_texto(d['estado']['periodo'])}",
                   "Comisiones, ITF, mantenimiento y lo que se clasificó con una categoría (no corresponde a un comprobante ni a un egreso).",
                   len(cols))
    _encabezado(ws, fila, cols)
    primera = fila + 1
    fila += 1
    for m in d["movs"]:
        if m["conciliado"] and not m["docs"]:
            for col, v in enumerate([_fecha(m["fecha"]), m.get("operacion") or "", m.get("descripcion") or "",
                                     m["categoria"], m["nota"], round(m["monto"], 2)], 1):
                _celda(ws, fila, col, v, FECHA if col == 1 else MONEDA if col == 6 else None, envolver=col in (3, 4, 5),
                       color=(ROJO if col == 6 and m["monto"] < 0 else "1E293B"))
            fila += 1
    ultima = fila - 1
    fila += 1
    _total(ws, fila, len(cols), "Total", {6: None}, primera, ultima)
    _impresion(ws, horizontal=False)
    return fila


def _hoja_pendientes(wb, d: dict) -> int:
    ws = wb.create_sheet("Pendientes")
    ws.sheet_properties.tabColor = AMBAR
    cols = [("Fecha", 11), ("N.º de operación", 13), ("Descripción en el banco", 40), ("Abono", 14), ("Cargo", 14), ("Qué falta", 46)]
    fila = _titulo(ws, f"Movimientos por conciliar — {_mes_texto(d['estado']['periodo'])}",
                   "Están en el banco pero aún no se ligaron a un comprobante, pago, egreso o categoría. Deben quedar en cero al cerrar el mes.",
                   len(cols))
    _encabezado(ws, fila, cols)
    primera = fila + 1
    fila += 1
    for m in d["movs"]:
        if not m["conciliado"]:
            falta = ("Identificar a qué cobro o comprobante corresponde" if m["monto"] > 0
                     else "Registrar o ligar el egreso (N.º de operación del pago)")
            for col, v in enumerate([_fecha(m["fecha"]), m.get("operacion") or "", m.get("descripcion") or "",
                                     round(m["monto"], 2) if m["monto"] > 0 else None,
                                     round(-m["monto"], 2) if m["monto"] < 0 else None, falta], 1):
                _celda(ws, fila, col, v, FECHA if col == 1 else MONEDA if col in (4, 5) else None, fondo=AMBAR_CLARO,
                       envolver=col in (3, 6))
            fila += 1
    ultima = fila - 1
    if ultima < primera:
        _celda(ws, fila, 1, "¡Ninguno! Todos los movimientos del mes están conciliados.", negrita=True, color=VERDE)
        fila += 1
    fila += 1
    _total(ws, fila, len(cols), "Total pendiente", {4: None, 5: None}, primera, ultima)
    _impresion(ws, horizontal=False)
    return fila


TIPOS_MOVIMIENTO = {"ingreso": ("Ingreso", VERDE), "egreso": ("Egreso", "1D4ED8"), "gasto": ("Gasto bancario", GRIS),
                    "otro_abono": ("Otro abono", GRIS), "pendiente": ("Por conciliar", AMBAR)}


def tipo_movimiento(m: dict) -> str:
    """Qué es cada línea del banco, según cómo se concilió (nada se deduce): con documentos → ingreso o egreso;
    clasificado sin documento → gasto bancario (cargo) u otro abono; sin conciliar → por conciliar.
    Es la misma regla que reparte las hojas Ingresos, Egresos, Gastos bancarios y Pendientes."""
    if not m["conciliado"]:
        return "pendiente"
    if m["docs"]:
        return "ingreso" if m["monto"] > 0 else "egreso"
    return "gasto" if m["monto"] < 0 else "otro_abono"


def _hoja_extracto(wb, d: dict) -> tuple[int, int]:
    ws = wb.create_sheet("Extracto del banco")
    cols = [("Fecha", 11), ("N.º de operación", 13), ("Descripción", 38), ("Tipo", 15), ("Abono", 14), ("Cargo", 14),
            ("Saldo", 14), ("Estado", 13)]
    e = d["estado"]
    fila = _titulo(ws, f"Extracto {e['banco']} {e['cuenta']} — {_mes_texto(e['periodo'])}",
                   "El estado de cuenta tal cual. «Tipo» indica la hoja con el detalle de cada línea.", len(cols))
    _encabezado(ws, fila, cols)
    ws.auto_filter.ref = f"A{fila}:H{fila}"
    fila += 1
    _celda(ws, fila, 3, "Saldo anterior", negrita=True)
    _celda(ws, fila, 7, e["resumen"]["saldo_anterior"], MONEDA, True)
    fila += 1
    primera = fila
    for m in d["movs"]:
        texto, color = TIPOS_MOVIMIENTO[tipo_movimiento(m)]
        for col, v in enumerate([_fecha(m["fecha"]), m.get("operacion") or "", m.get("descripcion") or "", texto,
                                 round(m["monto"], 2) if m["monto"] > 0 else None,
                                 round(-m["monto"], 2) if m["monto"] < 0 else None, m.get("saldo"),
                                 "Conciliado" if m["conciliado"] else "Pendiente"], 1):
            c = _celda(ws, fila, col, v, FECHA if col == 1 else MONEDA if col in (5, 6, 7) else None, envolver=col == 3)
            if col == 4:
                c.font = _f(True, color)
            if col == 8:
                c.font = _f(True, VERDE if m["conciliado"] else AMBAR)
        fila += 1
    ultima = fila - 1
    fila += 1
    _total(ws, fila, len(cols), "Totales del mes", {5: None, 6: None}, primera, ultima)
    # Por tipo: cuánto movió cada uno (SUMAR.SI.CONJUNTO sobre la columna «Tipo»)
    fila += 2
    ws.cell(row=fila, column=3, value="Por tipo").font = _f(True, VERDE)
    fila += 1
    for clave in ("ingreso", "egreso", "gasto", "otro_abono", "pendiente"):
        texto, color = TIPOS_MOVIMIENTO[clave]
        if not any(tipo_movimiento(m) == clave for m in d["movs"]):
            continue
        ws.cell(row=fila, column=4, value=texto).font = _f(True, color)
        for col in (5, 6):
            letra = get_column_letter(col)
            c = ws.cell(row=fila, column=col, value=f'=SUMIFS({letra}{primera}:{letra}{ultima},D{primera}:D{ultima},"{texto}")')
            c.number_format, c.font = MONEDA, _f()
            c.border = _borde_abajo
        ws.cell(row=fila, column=4).border = _borde_abajo
        fila += 1
    _impresion(ws, horizontal=False)
    return fila_total_extracto(ws, primera, ultima), primera


def fila_total_extracto(ws, primera: int, ultima: int) -> int:
    """La fila de «Totales del mes» (la que usa el Resumen): dos filas después de la última línea del extracto."""
    return ultima + 2


def _hoja_fuera(wb, d: dict) -> int:
    ws = wb.create_sheet("No están en el banco")
    cols = [("Tipo", 16), ("Registro", 52), ("Fecha", 11), ("Monto", 14)]
    fila = _titulo(ws, f"Registrado en la plataforma, pero no está en el banco — {_mes_texto(d['estado']['periodo'])}",
                   "Cobros y pagos del mes que no se ligaron a ningún movimiento: revisar si se cobraron o pagaron por otra vía.",
                   len(cols))
    _encabezado(ws, fila, cols)
    from webapp import bancos
    primera = fila + 1
    fila += 1
    for x in (d["fuera"] or {}).get("ingresos", []) + (d["fuera"] or {}).get("egresos", []):
        for col, v in enumerate([bancos.TIPOS_VINCULO.get(x["tipo"], x["tipo"]), x.get("etiqueta") or "",
                                 _fecha(x.get("fecha")), round(x["monto"], 2)], 1):
            _celda(ws, fila, col, v, FECHA if col == 3 else MONEDA if col == 4 else None, envolver=col == 2)
        fila += 1
    ultima = fila - 1
    if ultima < primera:
        _celda(ws, fila, 1, "Nada: todo lo registrado en el mes está en el banco.", negrita=True, color=VERDE)
        fila += 1
    fila += 1
    _total(ws, fila, len(cols), "Total", {4: None}, primera, ultima)
    _impresion(ws, horizontal=False)
    return fila


def _hoja_resumen(ws, d: dict, ref: dict) -> None:
    e, r = d["estado"], d["estado"]["resumen"]
    fiscal = catalogos.get_datos_fiscales()
    ws.title = "Resumen"
    ws.sheet_view.showGridLines = False
    ws.sheet_properties.tabColor = VERDE
    for col, ancho in zip("ABCD", (4, 46, 18, 46)):
        ws.column_dimensions[col].width = ancho
    ws["B1"] = "Conciliación bancaria"
    ws["B1"].font = _f(True, VERDE, 18)
    ws["B2"] = _mes_texto(e["periodo"]) + (" — PREVIO (sin estado de cuenta)" if e.get("previo") else "")
    ws["B2"].font = _f(True, AMBAR if e.get("previo") else "1E293B", 14)
    datos = [("Institución", fiscal.get("razon_social") or "IPIDET"), ("RUC", fiscal.get("ruc") or ""),
             ("Banco y cuenta", f"{e['banco']} · {e['cuenta']} · {e['moneda']}"),
             ("Período", f"del {_fecha(e['desde']).strftime('%d/%m/%Y')} al {_fecha(e['hasta']).strftime('%d/%m/%Y')}"),
             ("Generado", datetime.now().strftime("%d/%m/%Y %H:%M"))]
    fila = 4
    for k, v in datos:
        ws.cell(row=fila, column=2, value=k).font = _f(False, GRIS)
        ws.cell(row=fila, column=3, value=v).font = _f(True)
        fila += 1

    def bloque(titulo):
        nonlocal fila
        fila += 1
        c = ws.cell(row=fila, column=2, value=titulo)
        c.font = _f(True, "FFFFFF")
        for col in (2, 3):
            ws.cell(row=fila, column=col).fill = _relleno(VERDE)
        fila += 1

    def linea(etiqueta, valor, formato=MONEDA, negrita=False, color="1E293B", nota=""):
        nonlocal fila
        ws.cell(row=fila, column=2, value=etiqueta).font = _f(negrita, color)
        c = ws.cell(row=fila, column=3, value=valor)
        c.number_format, c.font = formato, _f(negrita, color)
        for col in (2, 3):
            ws.cell(row=fila, column=col).border = _borde_abajo
        if nota:
            ws.cell(row=fila, column=4, value=nota).font = _f(False, GRIS, 9, italic=True)
        fila += 1
        return fila - 1

    ex = "'Extracto del banco'"
    bloque("1. Saldos según el banco")
    f_ant = linea("Saldo anterior", r["saldo_anterior"])
    f_abo = linea("(+) Abonos del mes", f"={ex}!E{ref['extracto_total']}", nota="Suma de abonos del extracto")
    f_car = linea("(−) Cargos del mes", f"={ex}!F{ref['extracto_total']}", nota="Suma de cargos del extracto")
    f_cal = linea("Saldo calculado (anterior + abonos − cargos)", f"=C{f_ant}+C{f_abo}-C{f_car}", negrita=True)
    f_fin = linea("Saldo final según el banco", r["saldo_final"], negrita=True)
    linea("Diferencia (debe ser cero)", f"=ROUND(C{f_cal}-C{f_fin},2)", negrita=True, color=VERDE,
          nota="Si no es cero, el estado de cuenta está incompleto")

    bloque("2. De qué se componen los movimientos")
    linea("Ingresos con documento", f"=Ingresos!D{ref['ingresos_total']}", nota="Hoja «Ingresos»: abono por abono, con sus comprobantes")
    linea("Comisiones descontadas de los ingresos", f"=Ingresos!M{ref['ingresos_total']}", nota="Diferencia entre lo cobrado y lo abonado (tarjetas)")
    linea("Egresos con documento", f"=Egresos!D{ref['egresos_total']}", nota="Hoja «Egresos»: cargo por cargo, con sus egresos")
    linea("Gastos bancarios y otros sin documento", f"='Gastos bancarios'!F{ref['gastos_total']}", nota="Hoja «Gastos bancarios» (cargos en negativo)")
    linea("Abonos pendientes de conciliar", f"=Pendientes!D{ref['pendientes_total']}", color=AMBAR, nota="Hoja «Pendientes»")
    linea("Cargos pendientes de conciliar", f"=Pendientes!E{ref['pendientes_total']}", color=AMBAR, nota="Hoja «Pendientes»")

    bloque("3. Avance de la conciliación")
    total = len(d["movs"])
    conc = sum(1 for m in d["movs"] if m["conciliado"])
    linea("Movimientos del banco", total, "0")
    linea("Conciliados", conc, "0", color=VERDE)
    linea("Pendientes", total - conc, "0", color=AMBAR if total - conc else VERDE)
    linea("Porcentaje conciliado", conc / total if total else 1, "0%", negrita=True)
    linea("Registrado en la plataforma, pero no en el banco", f"='No están en el banco'!D{ref['fuera_total']}",
          nota="Hoja «No están en el banco»: revisar si se cobró o pagó por otra vía")

    bloque("Hojas de este archivo")
    for hoja, texto in (("Ingresos", "Cada abono con los comprobantes o pagos que lo sustentan."),
                        ("Egresos", "Cada cargo con los egresos (y su proveedor, documento y categoría) que lo sustentan."),
                        ("Gastos bancarios", "Comisiones, ITF, mantenimiento y lo clasificado sin documento."),
                        ("Pendientes", "Lo que falta conciliar (en ámbar)."),
                        ("Extracto del banco", "El estado de cuenta tal cual, con su saldo."),
                        ("No están en el banco", "Lo registrado en la plataforma que el banco no muestra."),
                        ("Comprobantes emitidos", "Facturas, boletas y notas del mes con forma, fecha y medio de pago.")):
        ws.cell(row=fila, column=2, value=hoja).font = _f(True, VERDE)
        ws.cell(row=fila, column=2).hyperlink = f"#'{hoja}'!A1"
        ws.cell(row=fila, column=3, value=texto).font = _f(False, GRIS)
        ws.merge_cells(start_row=fila, start_column=3, end_row=fila, end_column=4)
        fila += 1
    fila += 1
    ws.cell(row=fila, column=2, value="Montos en soles. Entre paréntesis, montos negativos. Cada vínculo con el banco se hizo por "
                                      "campo clave (N.º de operación, comprobante o pago): nada se deduce.").font = _f(False, GRIS, 9, italic=True)
    ws.merge_cells(start_row=fila, start_column=2, end_row=fila, end_column=4)
    _impresion(ws, horizontal=False)


def libro(estado_id) -> tuple[bytes, str] | None:
    """(bytes del .xlsx, nombre del archivo) o None si el estado de cuenta no existe."""
    d = _datos(estado_id)
    if not d:
        return None
    wb = Workbook()
    portada = wb.active
    _, f_ing = _hoja_movimientos(wb, d, True)
    _, f_egr = _hoja_movimientos(wb, d, False)
    f_gas = _hoja_gastos(wb, d)
    f_pen = _hoja_pendientes(wb, d)
    f_ext, _ = _hoja_extracto(wb, d)
    f_fue = _hoja_fuera(wb, d)
    from webapp import comprobantes_excel
    comprobantes_excel.agregar_a(wb, d["estado"]["periodo"])
    _hoja_resumen(portada, d, {"ingresos_total": f_ing, "egresos_total": f_egr, "gastos_total": f_gas,
                               "pendientes_total": f_pen, "extracto_total": f_ext, "fuera_total": f_fue})
    for ws in wb.worksheets:
        ws.sheet_view.zoomScale = 100
    buf = io.BytesIO()
    wb.save(buf)
    e = d["estado"]
    nombre = re.sub(r"[^\w.-]", "_", f"Conciliacion_{e['banco']}_{e['periodo']}.xlsx")
    return buf.getvalue(), nombre
