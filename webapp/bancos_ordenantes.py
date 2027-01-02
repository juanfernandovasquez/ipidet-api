"""Quién hizo cada abono: las descargas «Pagos recibidos» de Telecrédito (BCP).

El estado de cuenta dice «TRANSF.BCO.BBVA»; Telecrédito dice además quién transfirió. Tiene tres pestañas y cada una se
descarga en su propio Excel (pedido del usuario, 2026-12-29):
- **Pago a proveedores:** nombre, RUC o DNI y, a veces, el N.º de la factura que pagan.
- **Transferencias** (desde otra cuenta BCP): nombre.
- **Interbancarias:** nombre, banco de origen y N.º de operación del banco de origen.

Cada fila se guarda en `bancos_ordenantes` y se une a SU abono (`bancos_movimientos.ordenante`): por el N.º de operación o
el N.º de documento, o por mismo día, monto y lo que dice la descripción, solo si no hay otra posibilidad. Si dos personas
transfirieron lo mismo el mismo día desde el mismo banco, no se elige: queda sin unir. Esto dice quién pagó; nunca liga
el abono con un comprobante."""
import io
import re
import warnings
import zipfile
from datetime import date, datetime, timezone

from config.mongo_client import db
from webapp import bancos_bcp, cruce

ordenantes_col = db["bancos_ordenantes"]
movimientos_col = db["bancos_movimientos"]
TOLERANCIA = 0.005
DIAS = 3    # el BCP puede fechar distinto un feriado o un fin de semana
TIPOS = {"proveedores": "Pago a proveedores", "transferencias": "Transferencias", "interbancarias": "Interbancarias"}


def asegurar_indices() -> None:
    try:
        ordenantes_col.create_index([("clave", 1)], unique=True)
    except Exception as e:
        print(f"[bancos] índice de ordenantes: {e}")


# ── Leer el Excel ────────────────────────────────────────────────────────────

def _texto(v) -> str:
    return " ".join(str(v if v is not None else "").split())


def leer(raw: bytes) -> dict:
    """{tipo, filas: [{fecha, monto, moneda, nombre, ruc, dni, documento, banco, operacion}]}. La pestaña se reconoce por
    sus columnas, no por el nombre del archivo."""
    if not raw.startswith(b"PK"):
        raise ValueError("no es un Excel (.xlsx).")
    try:
        from openpyxl import load_workbook
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ws = load_workbook(io.BytesIO(raw), data_only=True).worksheets[0]
        filas = [tuple(r) for r in ws.iter_rows(values_only=True)]
    except (zipfile.BadZipFile, KeyError, ValueError, OSError, IndexError):
        raise ValueError("no se pudo leer el Excel.")
    ini = next((i for i, f in enumerate(filas[:12]) if any(cruce.normal(x).startswith("ORDENANTE") for x in f)), None)
    if ini is None:
        raise ValueError("no tiene la columna «Ordenante».")
    cols = [cruce.normal(x) for x in filas[ini]]
    def col(*nombres):
        return next((cols.index(n) for n in nombres if n in cols), None)
    c_nombre = col("ORDENANTE", "ORDENANTE NOMBRE O RAZON SOCIAL")
    c_fecha, c_monto = col("FECHA DE ABONO", "FECHA DE PAGO"), col("MONTO ABONADO")
    c_moneda = col("MONTO ABONADO MONEDA", "TIPO MONEDA")
    c_tipo_doc, c_num = col("ORDENANTE RUC DNI"), col("ORDENANTE NUMERO")
    c_doc, c_estado = col("N DE DOCUMENTO", "NO DE DOCUMENTO"), col("ESTADO")
    c_banco, c_op = col("BANCO ORIGEN"), col("NUMERO OPERACION")
    if None in (c_nombre, c_fecha, c_monto):
        raise ValueError("faltan las columnas de ordenante, fecha o monto.")
    tipo = "interbancarias" if c_banco is not None else "proveedores" if c_num is not None else "transferencias"
    res = []
    for f in filas[ini + 1:]:
        v = lambda c: _texto(f[c]) if c is not None and c < len(f) else ""  # noqa: E731
        if not v(c_nombre) or not v(c_fecha):
            continue
        if v(c_estado) and not v(c_estado).lower().startswith("procesad"):   # rechazado o en proceso: no es un abono
            continue
        cruda = f[c_fecha]
        try:
            fecha = (cruda.date().isoformat() if isinstance(cruda, datetime)
                     else datetime.strptime(v(c_fecha)[:10], "%d/%m/%Y").date().isoformat())
            fecha = bancos_bcp.fecha_real(fecha)   # en enero el banco puede poner el año nuevo a los de diciembre
            monto = round(float(v(c_monto).replace(",", "")), 2)
        except ValueError:
            raise ValueError(f"tiene una fila con fecha o monto no válidos: {v(c_fecha)}.")
        numero = re.sub(r"\D", "", v(c_num))
        res.append({"tipo": tipo, "fecha": fecha, "monto": monto, "moneda": "USD" if "$" in v(c_moneda) or "US" in v(c_moneda).upper() else "PEN",
                    "nombre": v(c_nombre), "ruc": numero if len(numero) == 11 else "",
                    "dni": numero if len(numero) == 8 and "DNI" in v(c_tipo_doc).upper() else "",
                    "documento": v(c_doc), "banco": v(c_banco), "operacion": v(c_op)})
    return {"tipo": tipo, "filas": res}


# ── Guardar y unir cada fila con su abono ────────────────────────────────────

def guardar(filas: list[dict], archivo: str, usuario: str) -> int:
    """Agrega las filas que no estaban (las fechas de dos descargas pueden cruzarse). Devuelve cuántas son nuevas."""
    vistos: dict = {}
    nuevas = 0
    for f in filas:
        base = "|".join([f["tipo"], f["fecha"], f"{f['monto']:.2f}", f["moneda"], cruce.normal(f["nombre"]), f["documento"], f["operacion"]])
        vistos[base] = vistos.get(base, 0) + 1
        r = ordenantes_col.update_one({"clave": f"{base}|{vistos[base]}"}, {"$setOnInsert": {
            **f, "movimiento_id": None, "archivo": (archivo or "")[:160], "cargado_por": usuario or "equipo",
            "created_at": datetime.now(timezone.utc)}}, upsert=True)
        nuevas += bool(r.upserted_id)
    return nuevas


def _dias(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _por_numero(f: dict, m: dict) -> bool:
    """El mismo N.º de operación, o el N.º de documento escrito en la descripción del abono."""
    op = bancos_bcp.normal_operacion(f["operacion"])
    if re.search(r"\d", op) and op == bancos_bcp.normal_operacion(m.get("operacion")):
        return True
    doc = cruce._pegado(f["documento"]).lstrip("0")
    return len(doc) >= 5 and doc in cruce._pegado(m.get("descripcion"))


def _por_descripcion(f: dict, m: dict) -> bool:
    """Lo que dice la descripción cuadra con la fila: el banco de origen, o el nombre cortado tras «DE …»."""
    desc = (m.get("descripcion") or "").upper().strip()
    if f["tipo"] == "interbancarias":
        letras = cruce.banco_de(desc)
        return bool(letras and cruce._es_banco(f["banco"], letras))
    nombre = cruce._pegado(re.sub(r"^DE\s+", "", desc)) if desc.startswith("DE ") else ""
    return len(nombre) >= 5 and cruce._pegado(f["nombre"]).startswith(nombre)


def _asignar(filas: list, movs: list, compatible) -> list[tuple[dict, dict]]:
    """Pares sin duda: a esa fila solo le cabe ese abono y a ese abono solo esa fila (o varias iguales de la misma persona
    para la misma cantidad de abonos)."""
    posibles = {f["_id"]: [m for m in movs if abs(m["monto"] - f["monto"]) < TOLERANCIA and m.get("moneda", "PEN") == f["moneda"]
                           and compatible(f, m)] for f in filas}
    pares, usados = [], set()
    for f in filas:
        suyos = posibles[f["_id"]]
        if not suyos or f["_id"] in usados:
            continue
        ids = {m["_id"] for m in suyos}
        rivales = [g for g in filas if ids & {m["_id"] for m in posibles[g["_id"]]}]
        if (len(rivales) == len(suyos) and len({cruce._pegado(g["nombre"]) for g in rivales}) == 1
                and all({m["_id"] for m in posibles[g["_id"]]} == ids for g in rivales)):
            pares += list(zip(rivales, suyos))
            usados |= {g["_id"] for g in rivales}
    return pares


def unir() -> set:
    """Pone a cada abono quién lo hizo. Devuelve los estados de cuenta en los que hubo cambios. Se puede llamar siempre: al
    subir estos archivos y al cargar el banco (da igual cuál llega primero)."""
    filas = list(ordenantes_col.find({"movimiento_id": None}))
    if not filas:
        return set()
    movs = list(movimientos_col.find({"monto": {"$in": sorted({f["monto"] for f in filas})}, "ordenante": {"$exists": False}}))
    tocados = set()
    for compatible in (lambda f, m: f["fecha"] == m["fecha"] and _por_numero(f, m),
                       lambda f, m: _dias(f["fecha"], m["fecha"]) <= DIAS and _por_numero(f, m),
                       lambda f, m: f["fecha"] == m["fecha"] and _por_descripcion(f, m),
                       lambda f, m: _dias(f["fecha"], m["fecha"]) <= DIAS and _por_descripcion(f, m)):
        for f, m in _asignar(filas, movs, compatible):
            movimientos_col.update_one({"_id": m["_id"]}, {"$set": {"ordenante": {
                **{k: f[k] for k in ("tipo", "nombre", "ruc", "dni", "documento", "banco", "operacion")}, "fila_id": str(f["_id"])}}})
            ordenantes_col.update_one({"_id": f["_id"]}, {"$set": {"movimiento_id": str(m["_id"])}})
            tocados.add(m["estado_id"])
            filas = [x for x in filas if x["_id"] != f["_id"]]
            movs = [x for x in movs if x["_id"] != m["_id"]]
    return tocados
