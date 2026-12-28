"""Consolidado mensual de comprobantes emitidos para contabilidad (pedido del usuario, 2026-12-16).

Mismo contenido que la hoja «INGRESOS-COMPROBANTES-EMITIDOS» que el equipo armaba a mano para el contador, más la
fecha de pago, el medio de pago y el cruce con el banco. Un mes por archivo (por fecha de emisión, como el registro
de ventas). Hojas: Resumen · Comprobantes emitidos · Detalle por línea. Todo sale por FK (R8): nada se deduce.
"""
import io
from datetime import date

from bson import ObjectId
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from webapp import bancos, forma_pago
from webapp import db as pdb
from webapp.bancos_excel import (AMBAR, FECHA, GRIS, MONEDA, ROJO, VERDE, _borde_abajo, _celda, _encabezado, _f,
                                 _fecha, _impresion, _mes_texto, _relleno, _titulo, _total)
from config import catalogos

_BANCO_TEXTO = {"conciliado": "Conciliado", "por_cobrar": "Por cobrar", "fuera": "Cobrado fuera del banco",
                "sin_deposito": "Sin depósito", "sin_estado": "Sin estado de cuenta"}
_COLOR_BANCO = {"conciliado": VERDE, "por_cobrar": AMBAR, "sin_deposito": ROJO}


def _rango(mes: str) -> tuple[str, str]:
    a, m = int(mes[:4]), int(mes[5:7])
    fin = date(a + (m == 12), 1 if m == 12 else m + 1, 1).toordinal() - 1
    return f"{mes}-01", date.fromordinal(fin).isoformat()


def _datos(mes: str) -> dict:
    desde, hasta = _rango(mes)
    # Solo lo que tiene número (lo que llegó a SUNAT); un borrador anulado sin número no es un comprobante.
    filas = [f for f in pdb.registro_ventas(desde, hasta) if f.get("numero_completo")]
    ids = [ObjectId(f["id"]) for f in filas]
    docs = {str(d["_id"]): d for d in pdb.comprobantes_col.find({"_id": {"$in": ids}})}
    # Pagos ligados por FK (para el medio y la fecha de pago cuando el comprobante no los tiene)
    pids = {ObjectId(i["payment_id"]) for d in docs.values() for i in d.get("items") or []
            if ObjectId.is_valid(str(i.get("payment_id")))}
    pagos = {str(p["_id"]): p for p in pdb.payments_col.find({"_id": {"$in": list(pids)}},
                                                             {"fecha_pago": 1, "medio_pago": 1, "cuotas": 1, "pagos_parciales": 1})}
    lista = list(docs.values())
    bancos.marcar_en_banco(lista, "comprobante")
    meses = [(e["desde"], e["hasta"]) for e in bancos.estados_col.find({}, {"desde": 1, "hasta": 1})]
    movs = {str(m["_id"]): m for m in bancos.movimientos_col.find(
        {"_id": {"$in": [ObjectId(d["en_banco"]["movimiento_id"]) for d in lista if d.get("en_banco")]}},
        {"operacion": 1, "fecha": 1})}
    nombres = pdb._NombresSocios() if hasattr(pdb, "_NombresSocios") else None
    pdb.poner_postulantes(lista)
    from webapp import ingresos
    depositos = ingresos.de_comprobantes(list(docs))
    for f in filas:
        d = docs.get(f["id"]) or {}
        f["doc"] = d
        lineas = d.get("items") or []
        fechas, medios = [], []
        for it in lineas:
            p = pagos.get(str(it.get("payment_id")))
            if not p:
                continue
            fila = p
            if it.get("tipo_pago") in ("cuota", "parcial"):
                fila = next((x for x in p.get("cuotas" if it["tipo_pago"] == "cuota" else "pagos_parciales") or []
                             if str(x.get("numero")) == str(it.get("cuota_numero"))), {})
            fechas.append(fila.get("fecha_pago") or "")
            medios.append(fila.get("medio_pago") or "")
        cuotas = forma_pago.cuotas_de(d) if d.get("tipo") in ("factura", "boleta") else []
        cobradas = [c["fecha_pago"] for c in cuotas if c.get("fecha_pago")]
        # Fecha de pago real: la escrita en el comprobante, la de sus cuotas cobradas o la del depósito en el banco.
        # (La del pago del socio no sirve: al registrar el comprobante se copia ahí su fecha de emisión.)
        f["fecha_pago_real"] = (d.get("fecha_pago") or (max(cobradas) if cobradas else "")
                                or ((d.get("en_banco") or {}).get("fecha") or ""))
        f["medio"] = d.get("medio_pago") or ", ".join(dict.fromkeys(m for m in medios if m))
        f["forma"] = "" if d.get("tipo") == "nota_credito" else ("Crédito" if cuotas else "Contado")
        f["cuotas_txt"] = " · ".join(
            f"Cuota {c['numero']}/{len(cuotas)}: S/ {c['monto']:,.2f} vence {_fecha(c['fecha_venc']).strftime('%d/%m/%Y') if _fecha(c['fecha_venc']) else '—'}"
            + (f" (cobrada {_fecha(c['fecha_pago']).strftime('%d/%m/%Y')})" if _fecha(c.get('fecha_pago')) else "")
            for c in cuotas)
        f["venc1"] = cuotas[0]["fecha_venc"] if cuotas else ""
        f["motivo"] = catalogos.MOTIVOS_NOTA_CREDITO.get(d.get("motivo_codigo"), d.get("motivo") or "") \
            if d.get("tipo") == "nota_credito" else ""
        if isinstance(f["motivo"], (tuple, list)):
            f["motivo"] = f["motivo"][0]
        f["descripcion"] = "; ".join(dict.fromkeys(
            (it.get("producto_nombre") or "") + (f" — {it['member_id']}" if it.get("member_id") else "") for it in lineas)) \
            or d.get("concepto") or d.get("producto_nombre") or ""
        estado_banco = bancos.estado_cobro(d, meses) if d.get("tipo") != "nota_credito" else ""
        f["banco"] = _BANCO_TEXTO.get(estado_banco, "")
        f["banco_clave"] = estado_banco
        if d.get("en_banco"):
            mv = movs.get(d["en_banco"]["movimiento_id"]) or {}
            fb = _fecha(d["en_banco"]["fecha"])
            f["banco"] = f"Conciliado {fb.strftime('%d/%m/%Y') if fb else ''} · op. {mv.get('operacion') or '—'}"
        if d.get("cobro_fuera_banco"):
            f["banco"] += f": {d['cobro_fuera_banco'].get('motivo', '')}"
        f["lineas"] = lineas
        deps = depositos.get(f["id"], [])
        f["operaciones"] = "; ".join(
            f"{x['operacion']}" + (f" (S/ {x['monto']:,.2f})" if len(deps) > 1 or x.get("cuota") else "")
            + (f" cuota {x['cuota']}" if x.get("cuota") else "") for x in deps)
        if deps and not f["fecha_pago_real"]:
            f["fecha_pago_real"] = deps[-1]["fecha"]
        notas = [] if d.get("tipo") == "nota_credito" else (d.get("notas_credito") or [])
        f["nc_ref"] = "; ".join(
            f"{n.get('numero', '')} del {_fecha(n.get('fecha')).strftime('%d/%m/%Y') if _fecha(n.get('fecha')) else '—'}"
            f" (−S/ {float(n.get('monto') or 0):,.2f})" for n in notas)
        if notas and f["estado"] == "Anulado con nota de crédito":
            f["estado"] = f"Anulado con NC {', '.join(n.get('numero', '') for n in notas)}"
    return {"mes": mes, "filas": filas, "nombres": nombres}


def _hoja_emitidos(wb, d: dict) -> int:
    ws = wb.create_sheet("Comprobantes emitidos")
    cols = [("Fecha de emisión", 11), ("Tipo de comprobante", 15), ("Serie-Número", 13), ("Cliente", 34),
            ("Doc. cliente", 13), ("Descripción", 44), ("Moneda", 9), ("Monto (S/)", 12), ("Monto neto (S/)", 13),
            ("Base gravada", 12), ("IGV", 10), ("Exonerado / inafecto", 13), ("Forma de pago", 10), ("Detalle de cuotas", 34),
            ("Venc. 1.ª cuota", 11), ("Fecha de pago", 11), ("Medio de pago", 14), ("N.º de operación", 16), ("Banco (cruce)", 30),
            ("Comprobante afectado", 13), ("Notas de crédito que lo afectan", 28), ("Motivo NC", 26), ("Estado", 20),
            ("Emitido en", 12), ("Orden de compra", 13),
            ("Observación", 30)]
    fila = _titulo(ws, f"Comprobantes emitidos — {_mes_texto(d['mes'])}",
                   "Emitidos en el mes (por fecha de emisión). Las notas restan; lo anulado va en cero. Fecha de pago: la del comprobante, sus cuotas cobradas o el depósito en el banco.",
                   12)
    _encabezado(ws, fila, cols)
    ws.auto_filter.ref = f"A{fila}:{get_column_letter(len(cols))}{fila}"
    ws.freeze_panes = ws.cell(row=fila + 1, column=4)
    primera = fila + 1
    fila += 1
    for f in d["filas"]:
        nc = f["clase"] == "nota_credito"
        monto = abs(float(f["doc"].get("monto_total") or 0))
        valores = [_fecha(f["fecha_emision"]), f["tipo"], f["numero_completo"], f["cliente"], f["doc_cliente"],
                   f["descripcion"], "PEN", monto, f["total"], f["gravadas"], f["igv"],
                   round(f["exoneradas"] + f["inafectas"], 2), f["forma"], f["cuotas_txt"], _fecha(f["venc1"]),
                   _fecha(f["fecha_pago_real"]), f["medio"], f["operaciones"], f["banco"], f["referencia"], f["nc_ref"], f["motivo"], f["estado"],
                   f["origen"], f["doc"].get("orden_compra") or "", f["observacion"]]
        for col, v in enumerate(valores, 1):
            fmt = FECHA if isinstance(v, date) else (MONEDA if col in (8, 9, 10, 11, 12) else None)
            c = _celda(ws, fila, col, v, fmt, envolver=col in (4, 6, 14, 18, 19, 21, 22, 26))
            if nc and col in (2, 3, 9):
                c.font = _f(col == 3, ROJO)
            if col == 19 and f["banco_clave"] in _COLOR_BANCO:
                c.font = _f(True, _COLOR_BANCO[f["banco_clave"]])
            if col == 21 and f["nc_ref"]:
                c.font = _f(True, ROJO)
            if col == 23 and f["estado"] != "Vigente":
                c.font = _f(True, ROJO)
        fila += 1
    ultima = fila - 1
    if ultima < primera:
        _celda(ws, fila, 1, "No hay comprobantes emitidos en el mes.", italica=True, color=GRIS)
        fila += 1
    fila += 1
    _total(ws, fila, len(cols), "Totales del mes", {9: None, 10: None, 11: None, 12: None}, primera, ultima)
    _impresion(ws, ancho_paginas=2)
    return fila


def _hoja_lineas(wb, d: dict) -> None:
    ws = wb.create_sheet("Detalle por línea")
    cols = [("Fecha de emisión", 11), ("Serie-Número", 13), ("Tipo", 13), ("Cliente", 32), ("N.º socio", 13),
            ("Socio", 32), ("Concepto", 40), ("Cuota", 8), ("Monto (S/)", 12)]
    fila = _titulo(ws, f"Detalle por línea — {_mes_texto(d['mes'])}",
                   "Qué cobra cada comprobante: una fila por línea, con el socio cuando corresponde.", len(cols))
    _encabezado(ws, fila, cols)
    ws.auto_filter.ref = f"A{fila}:I{fila}"
    primera = fila + 1
    fila += 1
    nombres = d.get("nombres")
    for f in d["filas"]:
        signo = 0 if f["estado"].startswith(("Anulado", "Dado de baja")) and f["clase"] != "nota_credito" else (-1 if f["clase"] == "nota_credito" else 1)
        for it in f["lineas"] or [{"producto_nombre": f["descripcion"], "monto": f["doc"].get("monto_total")}]:
            mid = it.get("member_id") or ""
            m = nombres.get(mid) if (mid and nombres is not None) else None
            socio = f"{(m or {}).get('apellidos', '')} {(m or {}).get('nombres', '')}".strip()
            if not mid and it.get("postulante_id"):   # pagó su ingreso y aún no es socio
                socio = next((p["nombre"] for p in f["doc"].get("postulantes_info") or []
                              if p["postulante_id"] == str(it["postulante_id"])), "")
            valores = [_fecha(f["fecha_emision"]), f["numero_completo"], f["tipo"], f["cliente"], mid, socio or "",
                       it.get("producto_nombre") or "", it.get("cuota_numero") or "",
                       round(signo * float(it.get("monto") or 0), 2)]
            for col, v in enumerate(valores, 1):
                _celda(ws, fila, col, v, FECHA if col == 1 else MONEDA if col == 9 else None, envolver=col in (4, 6, 7))
            fila += 1
    ultima = fila - 1
    fila += 1
    _total(ws, fila, len(cols), "Total", {9: None}, primera, ultima)
    _impresion(ws)


def _hoja_resumen(ws, d: dict, f_total: int) -> None:
    ws.title = "Resumen"
    ws.sheet_view.showGridLines = False
    ws.sheet_properties.tabColor = VERDE
    for col, ancho in zip("ABCDE", (4, 40, 10, 16, 40)):
        ws.column_dimensions[col].width = ancho
    fiscal = catalogos.get_datos_fiscales()
    ws["B1"] = "Comprobantes emitidos"
    ws["B1"].font = _f(True, VERDE, 18)
    ws["B2"] = _mes_texto(d["mes"])
    ws["B2"].font = _f(True, "1E293B", 14)
    ws["B3"] = f"{fiscal.get('razon_social') or 'IPIDET'} · RUC {fiscal.get('ruc') or ''}"
    ws["B3"].font = _f(False, GRIS)
    fila = 5

    def bloque(titulo, cab=("", "Cantidad", "Monto (S/)")):
        nonlocal fila
        for col, t in zip((2, 3, 4), (titulo,) + cab[1:]):
            c = ws.cell(row=fila, column=col, value=t)
            c.font, c.fill = _f(True, "FFFFFF"), _relleno(VERDE)
        fila += 1

    def linea(etq, n, monto, negrita=False, color="1E293B", nota=""):
        nonlocal fila
        ws.cell(row=fila, column=2, value=etq).font = _f(negrita, color)
        ws.cell(row=fila, column=3, value=n).font = _f(negrita, color)
        c = ws.cell(row=fila, column=4, value=monto)
        c.number_format, c.font = MONEDA, _f(negrita, color)
        for col in (2, 3, 4):
            ws.cell(row=fila, column=col).border = _borde_abajo
        if nota:
            ws.cell(row=fila, column=5, value=nota).font = _f(False, GRIS, 9, italic=True)
        fila += 1

    hoja = "'Comprobantes emitidos'"
    rng = lambda col: f"{hoja}!${col}$5:${col}${f_total - 2}"  # noqa: E731
    bloque("Por tipo de comprobante")
    for tipo in ("Factura", "Boleta", "Nota de crédito"):
        linea(tipo, f'=COUNTIFS({rng("B")},"{tipo}")', f'=SUMIFS({rng("I")},{rng("B")},"{tipo}")')
    linea("Total neto del mes", f'=COUNTA({rng("C")})', f"={hoja}!I{f_total}", True, nota="Las notas de crédito restan; lo anulado va en cero")
    fila += 1
    bloque("Impuestos")
    linea("Base gravada", "", f"={hoja}!J{f_total}")
    linea("IGV", "", f"={hoja}!K{f_total}")
    linea("Exonerado / inafecto", "", f"={hoja}!L{f_total}")
    fila += 1
    bloque("Forma de pago (sin notas de crédito)")
    for forma in ("Contado", "Crédito"):
        linea(forma, f'=COUNTIFS({rng("M")},"{forma}")', f'=SUMIFS({rng("I")},{rng("M")},"{forma}")')
    fila += 1
    bloque("Cruce con el banco")
    for clave, texto in _BANCO_TEXTO.items():
        criterio = f"{texto}*"
        linea(texto, f'=COUNTIFS({rng("S")},"{criterio}")', f'=SUMIFS({rng("I")},{rng("S")},"{criterio}")',
              color=_COLOR_BANCO.get(clave, "1E293B"))
    fila += 1
    ws.cell(row=fila, column=2, value="Hojas: «Comprobantes emitidos» (uno por fila, con fecha y medio de pago y cruce con el banco) "
                                      "y «Detalle por línea» (qué cobra cada comprobante, con el socio).").font = _f(False, GRIS, 9, italic=True)
    ws.merge_cells(start_row=fila, start_column=2, end_row=fila, end_column=5)
    _impresion(ws, horizontal=False)


def libro(mes: str) -> tuple[bytes, str]:
    d = _datos(mes)
    wb = Workbook()
    portada = wb.active
    f_total = _hoja_emitidos(wb, d)
    _hoja_lineas(wb, d)
    _hoja_resumen(portada, d, f_total)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), f"Comprobantes_emitidos_{mes}.xlsx"


def agregar_a(wb, mes: str) -> None:
    """La misma hoja «Comprobantes emitidos» dentro de otro libro (el de la conciliación del mes)."""
    _hoja_emitidos(wb, _datos(mes))
