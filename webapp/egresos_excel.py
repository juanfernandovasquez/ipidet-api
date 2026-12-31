"""Excel de Egresos y de Reembolsos (para el contador). Traen lo mismo que la pantalla con los filtros puestos."""
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from config.mongo_client import db
from webapp import egresos as eg
from webapp.bancos_excel import AMBAR, FECHA, MONEDA, VERDE, _celda, _encabezado, _f, _fecha, _impresion, _titulo, _total


def _hoja(titulo: str, subtitulo: str, columnas: list, filas: list, sumas: list[str], fijas: int) -> Workbook:
    """`columnas`: (texto, ancho, formato). `sumas`: columnas con total."""
    wb = Workbook()
    ws = wb.active
    ws.title = titulo
    cab = _titulo(ws, titulo, subtitulo, 8)
    _encabezado(ws, cab, [c[:2] for c in columnas])
    ws.freeze_panes = ws.cell(row=cab + 1, column=fijas + 1)
    for n, valores in enumerate(filas, cab + 1):
        for col, (valor, (_, ancho, formato)) in enumerate(zip(valores, columnas), 1):
            _celda(ws, n, col, valor, formato, envolver=ancho >= 24)
    fin = cab + len(filas)
    ws.auto_filter.ref = f"A{cab}:{get_column_letter(len(columnas))}{max(fin, cab)}"
    nombres = [c[0] for c in columnas]
    _total(ws, fin + 1, len(columnas), "Total", {nombres.index(s) + 1: None for s in sumas}, cab + 1, fin)
    _impresion(ws)
    return wb


def _proveedores() -> dict:
    return {str(p["_id"]): p for p in eg.proveedores_col.find({}, {"nombre": 1, "ruc": 1})}


def egresos(docs: list[dict], filtros: str) -> Workbook:
    provs = _proveedores()
    ids = [o for o in {eg._oid(e.get("evento_id") or "") for e in docs} if o]
    eventos = {str(v["_id"]): v.get("titulo") or "" for v in db.eventos_ipidet.find({"_id": {"$in": ids}}, {"titulo": 1})} if ids else {}
    estados = eg.estados()
    cols = [("N.º", 7, None), ("Fecha documento", 12, FECHA), ("Concepto", 44, None), ("Categoría", 24, None), ("Proveedor", 30, None),
            ("RUC", 13, None), ("Tipo comprobante", 18, None), ("N.º comprobante", 16, None), ("Moneda", 9, None),
            ("Monto original", 12, MONEDA), ("Tipo de cambio", 9, "0.000"), ("Monto S/", 12, MONEDA), ("Retención S/", 12, MONEDA),
            ("A pagar S/", 12, MONEDA), ("Estado", 12, None), ("Fecha de pago", 12, FECHA), ("Operación", 14, None),
            ("Reembolsar a", 28, None), ("Evento", 30, None), ("Etiquetas", 24, None), ("Archivos", 40, None)]
    filas = []
    for e in docs:
        p = provs.get(e.get("proveedor_id") or "", {})
        filas.append([e.get("numero"), _fecha(e.get("fecha_documento")), e.get("concepto"), e.get("categoria"), p.get("nombre", ""),
                      p.get("ruc", ""), e.get("tipo_doc"), e.get("numero_doc"), e.get("moneda"), e.get("monto_original"), e.get("tipo_cambio"),
                      e.get("monto"), e.get("retencion") or 0, eg.a_pagar(e), estados.get(e.get("estado"), (e.get("estado"),))[0],
                      _fecha(e.get("fecha_pago")), e.get("operacion", ""), provs.get(e.get("reembolsar_a_id") or "", {}).get("nombre", ""),
                      eventos.get(e.get("evento_id") or "", ""), ", ".join(e.get("etiquetas") or []), " ; ".join(e.get("archivos") or [])])
    return _hoja("Egresos", f"{len(docs)} egreso(s) · Filtros: {filtros}", cols, filas, ["Monto S/", "Retención S/", "A pagar S/"], 3)


def reembolsos(datos: dict) -> Workbook:
    cols = [("Persona", 30, None), ("DNI o RUC", 13, None), ("Situación", 20, None), ("Fecha del reembolso", 12, FECHA), ("Operación", 14, None),
            ("En el banco", 12, FECHA), ("N.º egreso", 8, None), ("Fecha documento", 12, FECHA), ("Concepto", 44, None), ("Categoría", 24, None),
            ("Proveedor", 30, None), ("Comprobante", 24, None), ("Reembolso S/", 13, MONEDA), ("Etiquetas", 24, None), ("Archivos", 40, None)]
    filas, colores = [], []
    for g in datos["grupos"]:
        for e in g["egresos"]:
            fecha = g["fecha"] if g["tipo"] == "hecho" else e.get("fecha_pago") if g["tipo"] == "sin_operacion" else ""
            filas.append([g["persona"].get("nombre"), g["persona"].get("ruc") or "", eg.ESTADOS_REEMBOLSO[g["tipo"]][0], _fecha(fecha),
                          (g["pago"] or {}).get("operacion", ""), _fecha((g["en_banco"] or {}).get("fecha")), e.get("numero"),
                          _fecha(e.get("fecha_documento")), e.get("concepto"), e.get("categoria"), e["proveedor"].get("nombre", ""),
                          " ".join(x for x in (e.get("tipo_doc"), e.get("numero_doc")) if x), e["a_pagar"],
                          ", ".join(e.get("etiquetas") or []), " ; ".join(e.get("archivos") or [])])
            colores.append(VERDE if g["tipo"] == "hecho" else AMBAR)
    wb = _hoja("Reembolsos", f"{len(filas)} gasto(s) · una fila por gasto; los de una misma transferencia comparten su N.º de operación",
               cols, filas, ["Reembolso S/"], 1)
    for n, color in enumerate(colores, 5):
        c = wb.active.cell(row=n, column=3)
        c.font = _f(color=color)
    return wb
