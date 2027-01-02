"""Lector del estado de cuenta corriente del BCP en PDF (el que se descarga mes a mes).

Devuelve los datos tal como vienen, validados: si el resumen del mes, los movimientos y los saldos no cuadran,
no se acepta (mejor no cargar nada que cargar algo mal). Formato verificado con un estado de cuenta real (oct. 2026);
los ejemplos de abajo son inventados (el repositorio es público: nunca cuentas, DNI ni montos reales):

- Algunos PDF traen 5 bytes («$BOP$») antes de «%PDF»: se ignoran.
- Cabecera: período «DEL dd/mm/aaaa AL dd/mm/aaaa», moneda («SOLES»/«DOLARES») y código de cuenta («191-1234567-0-00»).
- Resumen: A saldo anterior + B abonos efectivo + C otros abonos − D cheques − E otros cargos + F intereses
  acreedores − G intereses deudores = H saldo final (y el saldo promedio).
- Movimiento: «dd-mm [dd-mm] DESCRIPCION MED SUC-AGE NUM_OP [HORA ORIGEN] TIPO MONTO[-]»; «-» al final = cargo.
  Una línea sin fecha que sigue a un movimiento es una referencia adicional (p. ej. «IMP.OP.$ 35.00»).
- La columna SALDO sale aparte, en el mismo orden: se usa para validar el saldo corrido.
"""
import re
from datetime import date, datetime, timedelta, timezone

MEDIOS = ("VEN", "CAJ", "POS", "TLC", "INT", "BPT", "BPI")
_MOV = re.compile(
    r"^(?P<fp>\d{2}-\d{2})\s+(?:(?P<fv>\d{2}-\d{2})\s+)?(?P<desc>.+?)\s+(?:[^\x00-\x7F]\s+)?(?P<med>" + "|".join(MEDIOS) + r")\s+"
    r"(?P<resto>.*?)\s*(?P<monto>\d[\d,]*\.\d{2}|\.\d{2})(?P<signo>-)?\s*$")
_IMPORTE = re.compile(r"^\s*(-?\d[\d,]*\.\d{2}|\.\d{2})-?\s*$")
_CUENTA = re.compile(r"\b(\d{3}-\d{7,8}-\d-\d{2})\b")
_PERIODO = re.compile(r"(\d{2}/\d{2}/\d{4})\s*\n\s*(\d{2}/\d{2}/\d{4})")


class ErrorEstado(ValueError):
    pass


def _num(txt: str) -> float:
    t = txt.strip().replace(",", "")
    neg = t.endswith("-") or t.startswith("-")
    t = t.strip("-")
    v = float(t if not t.startswith(".") else "0" + t)
    return round(-v if neg else v, 2)


def _iso(ddmmyyyy: str) -> str:
    d, m, y = ddmmyyyy.split("/")
    return f"{y}-{m}-{d}"


def fecha_real(fecha: str, hoy: date | None = None) -> str:
    """El BCP descarga en enero los movimientos de diciembre con el año nuevo («31/12/2027» el 1 de enero de 2027). Un
    movimiento no puede ser del futuro: si pasa de hoy por más de una semana (margen por feriados), es del año anterior."""
    d = date.fromisoformat(fecha)
    hoy = hoy or datetime.now(timezone(timedelta(hours=-5))).date()
    if d <= hoy + timedelta(days=7):
        return fecha
    try:
        antes = d.replace(year=d.year - 1)
    except ValueError:      # 29 de febrero
        return fecha
    return antes.isoformat() if antes <= hoy else fecha


def _texto(raw: bytes) -> list[str]:
    try:
        import pymupdf   # requirements.txt: sin ella Render daba «Internal Server Error» al cargar (2026-12-13)
    except ImportError:
        raise ErrorEstado("El servidor no tiene instalado el lector de PDF (pymupdf). Avísale a quien mantiene la plataforma.")
    i = raw.find(b"%PDF")
    if i < 0 or i > 1024:
        raise ErrorEstado("El archivo no es un PDF.")
    try:
        doc = pymupdf.open(stream=raw[i:], filetype="pdf")
    except Exception:
        raise ErrorEstado("No se pudo abrir el PDF.")
    return [p.get_text() for p in doc]


def _fecha_mov(ddmm: str, desde: str, hasta: str) -> str:
    """«05-10» con el año del período; si el período cruza de año (dic → ene), el mes decide cuál."""
    d, m = int(ddmm[:2]), int(ddmm[3:5])
    y_desde, y_hasta = int(desde[:4]), int(hasta[:4])
    anio = y_hasta if (y_desde == y_hasta or m <= int(hasta[5:7])) else y_desde
    try:
        return date(anio, m, d).isoformat()
    except ValueError:
        raise ErrorEstado(f"Fecha no válida en un movimiento: {ddmm}")


def _resto(resto: str) -> dict:
    """«111-023 257749 19:03 BMO481 1013» → sucursal, operación, hora, origen, tipo (algunos faltan)."""
    toks = resto.split()
    r = {"sucursal": "", "operacion": "", "hora": "", "origen": "", "tipo_op": ""}
    if toks and re.fullmatch(r"\d{4}", toks[-1]):
        r["tipo_op"] = toks.pop()
    if toks and (re.fullmatch(r"\d{3}-\d{3}", toks[0]) or toks[0] == "-"):
        r["sucursal"] = "" if toks[0] == "-" else toks[0]
        toks.pop(0)
    if toks:
        r["operacion"] = toks.pop(0)
    for t in toks:
        if re.fullmatch(r"\d{2}:\d{2}", t):
            r["hora"] = t
        elif not r["origen"]:
            r["origen"] = t
    return r


def leer(raw: bytes) -> dict:
    """{banco, cuenta, moneda, desde, hasta, resumen{...}, movimientos[{fecha, fecha_valor, descripcion, medio,
    sucursal, operacion, hora, origen, tipo_op, monto (+abono/−cargo), saldo, referencia}]}. Lanza ErrorEstado."""
    paginas = _texto(raw)
    todo = "\n".join(paginas)
    if "ESTADO DE CUENTA" not in todo.upper():
        raise ErrorEstado("No parece un estado de cuenta del BCP.")
    m = _PERIODO.search(todo)
    if not m:
        raise ErrorEstado("No se encontró el período (DEL … AL …).")
    desde, hasta = _iso(m.group(1)), _iso(m.group(2))
    cuenta = _CUENTA.search(todo)
    if not cuenta:
        raise ErrorEstado("No se encontró el código de cuenta.")
    moneda = "USD" if re.search(r"\bD[OÓ]LARES\b", todo.upper()) else "PEN"

    # Resumen (página 1): los nueve importes que siguen a las dos fechas del período repetidas
    p1 = paginas[0].splitlines()
    idx = [i for i, l in enumerate(p1) if l.strip() == m.group(1)]
    resumen_vals = []
    for i in idx[1:]:
        vals = []
        for l in p1[i + 2:i + 2 + 12]:
            if _IMPORTE.match(l):
                vals.append(_num(l))
            elif vals:
                break
        if len(vals) >= 8:
            resumen_vals = vals
            break
    if len(resumen_vals) < 8:
        raise ErrorEstado("No se pudo leer el resumen del mes (saldo anterior, abonos, cargos, saldo final).")
    a, b, c, d_, e, f, g, h = resumen_vals[:8]
    resumen = {"saldo_anterior": a, "abonos_efectivo": b, "abonos_otros": c, "cargos_cheques": d_,
               "cargos_otros": e, "intereses_acreedores": f, "intereses_deudores": g, "saldo_final": h,
               "saldo_promedio": resumen_vals[8] if len(resumen_vals) > 8 else None}

    # Movimientos y columna de saldos, página por página
    movimientos, saldos = [], []
    for pag in paginas:
        lineas = pag.splitlines()
        en_saldos = False
        recien = False   # la línea anterior fue un movimiento: solo entonces puede venir su referencia
        for l in lineas:
            mm = _MOV.match(l)
            if mm:
                recien = True
                monto = _num(mm.group("monto") + ("-" if mm.group("signo") else ""))
                movimientos.append({
                    "fecha": _fecha_mov(mm.group("fp"), desde, hasta),
                    "fecha_valor": _fecha_mov(mm.group("fv"), desde, hasta) if mm.group("fv") else "",
                    "descripcion": re.sub(r"\s+", " ", mm.group("desc")).strip(),
                    "medio": mm.group("med"), **_resto(mm.group("resto")), "monto": monto, "saldo": None,
                    "referencia": ""})
                continue
            if recien and l.strip() and re.match(r"^\s{6,}\S", l) and not _IMPORTE.match(l) and len(l.strip()) < 80 \
                    and re.search(r"[A-Z]", l) and not l.strip().startswith("---"):
                # Referencia adicional del movimiento de la línea anterior (p. ej. «IMP.OP.$ 35.00»)
                movimientos[-1]["referencia"] = re.sub(r"\s+", " ", l).strip()[:120]
            if l.strip():
                recien = False
            if l.strip() == "REFERENCIAS ADICIONALES":
                en_saldos = True
                continue
            if en_saldos:
                if l.strip().startswith("---"):
                    en_saldos = False
                elif _IMPORTE.match(l):
                    saldos.append(_num(l))
    if not movimientos:
        raise ErrorEstado("El estado de cuenta no tiene movimientos legibles.")

    # Validaciones: el resumen cuadra, los movimientos suman lo del resumen y el saldo corrido es el del banco
    if round(a + b + c - d_ - e + f - g, 2) != h:
        raise ErrorEstado("El resumen del estado de cuenta no cuadra (A + B + C − D − E + F − G ≠ H).")
    abonos = round(sum(x["monto"] for x in movimientos if x["monto"] > 0), 2)
    cargos = round(-sum(x["monto"] for x in movimientos if x["monto"] < 0), 2)
    if abonos != round(b + c + f, 2) or cargos != round(d_ + e + g, 2):
        raise ErrorEstado(f"Los movimientos leídos (abonos {abonos:,.2f}, cargos {cargos:,.2f}) no suman lo del resumen "
                          f"(abonos {b + c + f:,.2f}, cargos {d_ + e + g:,.2f}). Revisa que el PDF esté completo.")
    corrido = a
    for i, x in enumerate(movimientos):
        corrido = round(corrido + x["monto"], 2)
        x["saldo"] = corrido
        if i < len(saldos) and len(saldos) == len(movimientos) and saldos[i] != corrido:
            raise ErrorEstado(f"El saldo del movimiento del {x['fecha']} ({x['descripcion']}) no coincide con el del banco.")
    if corrido != h:
        raise ErrorEstado("El saldo final calculado no coincide con el del banco.")
    return {"banco": "BCP", "cuenta": cuenta.group(1), "moneda": moneda, "desde": desde, "hasta": hasta,
            "resumen": resumen, "movimientos": movimientos, "abonos": abonos, "cargos": cargos,
            "saldos_verificados": len(saldos) == len(movimientos)}


# ── Pistas que el propio banco deja en la descripción ────────────────────────
def normal_operacion(valor) -> str:
    """El N.º de operación del banco, para comparar: sin espacios ni signos, en mayúsculas y sin ceros a la izquierda
    («00410601» y «410601» son la misma operación). Es la llave entre el estado de cuenta y la plataforma.
    Un número de más de 6 dígitos se compara por sus **últimos 6**: la descarga de movimientos del BCP trae 7
    («7639843») y el estado de cuenta en PDF solo los últimos 6 («639843») — verificado con agosto 2026."""
    t = re.sub(r"[^0-9A-Z]", "", str(valor or "").upper())
    if t.isdigit() and len(t) > 6:
        t = t[-6:]
    return t.lstrip("0")


# Los 6 dígitos se repiten con el tiempo (con varios años cargados, una operación de 2025 puede terminar igual que una de
# 2026): es la misma operación solo si el número coincide y las fechas son cercanas.
DIAS_MISMA_OPERACION = 45
DIAS_LLAVE = 120   # al ligar con el banco también coincide el monto exacto: se tolera una fecha registrada con más desfase


def fechas_cercanas(a, b, dias: int = DIAS_MISMA_OPERACION) -> bool:
    """¿Dos registros con el mismo N.º de operación pueden ser la misma? Sin una de las fechas no se descarta."""
    try:
        return abs((date.fromisoformat(str(a)[:10]) - date.fromisoformat(str(b)[:10])).days) <= dias
    except ValueError:
        return True


def la_mas_cercana(docs, fecha) -> dict | None:
    """De varios registros con la misma operación, el que es de esas fechas (None si todos son de otra época)."""
    def dias(d):
        try:
            return abs((date.fromisoformat(d["fecha"][:10]) - date.fromisoformat(str(fecha)[:10])).days)
        except (ValueError, KeyError, TypeError):
            return 0
    return min((d for d in docs if fechas_cercanas(d.get("fecha"), fecha)), key=dias, default=None)


def leer_movimientos(raw: bytes) -> dict:
    """Excel «Últimos movimientos» de la Banca por Internet del BCP (se descarga por rangos durante el mes).
    Cabecera: «Cuenta | 193-… - NOMBRE», «Moneda | Soles», saldos al descargar (Saldo contable) y la tabla
    «Fecha | Fecha valuta | Descripción operación | Monto | Sucursal - agencia | Nº operación | Usuario».
    No trae el saldo de cada movimiento. El N.º de operación trae 7 dígitos (el PDF muestra los últimos 6); el ITF
    y otros cargos vienen con «0000000». Devuelve {banco, cuenta, moneda, saldo_contable, movimientos[...]}."""
    import io
    import zipfile
    if not raw.startswith(b"PK"):
        raise ErrorEstado("Sube el Excel (.xlsx) de movimientos que descargas del BCP.")
    try:
        from openpyxl import load_workbook
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ws = load_workbook(io.BytesIO(raw), data_only=True).worksheets[0]   # read_only lee mal este archivo (sin dimensiones)
        filas = [tuple(r) for r in ws.iter_rows(values_only=True)]
    except (zipfile.BadZipFile, KeyError, ValueError, OSError):
        raise ErrorEstado("No se pudo leer el Excel: descárgalo de nuevo del BCP.")
    texto = lambda v: str(v if v is not None else "").strip()  # noqa: E731
    cel = lambda f, i: f[i] if f is not None and i is not None and i < len(f) else None  # noqa: E731  (filas de largo variable)
    cab = {texto(cel(f, 0)).lower(): f for f in filas[:12] if f and texto(cel(f, 0))}
    m = _CUENTA.search(texto(cel(cab.get("cuenta"), 1)))
    if not m:
        raise ErrorEstado("No es la descarga de movimientos del BCP: falta la línea «Cuenta».")
    moneda = texto(cel(cab.get("moneda"), 1)).lower()
    moneda = "USD" if moneda.startswith("d") else "PEN"
    saldo = None
    for i, f in enumerate(filas[:12]):
        if f and "Saldo contable (A+B)" in [texto(x) for x in f] and i + 1 < len(filas):
            j = [texto(x) for x in f].index("Saldo contable (A+B)")
            try:
                saldo = round(float(cel(filas[i + 1], j)), 2)
            except (TypeError, ValueError):
                saldo = None
    ini = next((i for i, f in enumerate(filas) if f and texto(cel(f, 0)) == "Fecha"), None)
    if ini is None:
        raise ErrorEstado("No se encontró la tabla de movimientos (columna «Fecha»).")
    cols = [texto(x).lower() for x in filas[ini]]
    def col(*nombres):
        return next((cols.index(n) for n in nombres if n in cols), None)
    c_fecha, c_desc, c_monto = col("fecha"), col("descripción operación", "descripcion operacion"), col("monto")
    c_suc, c_op, c_usr = col("sucursal - agencia"), col("nº operación", "n° operación", "no operación"), col("usuario")
    if None in (c_fecha, c_desc, c_monto, c_op):
        raise ErrorEstado("La tabla no tiene las columnas Fecha, Descripción operación, Monto y Nº operación.")
    movs, corregidas = [], 0
    for f in filas[ini + 1:]:
        if not f or not texto(cel(f, c_fecha)):
            continue
        try:
            fecha = _iso(texto(cel(f, c_fecha)))
            real = fecha_real(fecha)
            corregidas += real != fecha
            fecha = real
            monto = round(float(str(cel(f, c_monto)).replace(",", "")), 2)
        except (ValueError, IndexError, TypeError):
            raise ErrorEstado(f"Fila con fecha o monto no válidos: {texto(cel(f, c_fecha))}.")
        op = texto(cel(f, c_op))
        movs.append({"fecha": fecha, "descripcion": " ".join(texto(cel(f, c_desc)).split()), "monto": monto,
                     "sucursal": texto(cel(f, c_suc)), "operacion": "" if not op.strip("0") else op,
                     "usuario": texto(cel(f, c_usr))})
    if not movs:
        raise ErrorEstado("El Excel no trae movimientos.")
    movs.reverse()   # el BCP los lista del más reciente al más antiguo
    return {"banco": "BCP", "cuenta": m.group(1), "moneda": moneda, "saldo_contable": saldo, "movimientos": movs, "anio_corregido": corregidas}


def dni_depositante(descripcion: str) -> str:
    """«EFECTIVO00000012345678» → «12345678» (depósito en ventanilla con el DNI de quien depositó)."""
    m = re.match(r"EFECTIVO0*(\d{8})$", (descripcion or "").replace(" ", ""))
    return m.group(1) if m else ""


def cuenta_destino(descripcion: str) -> list[str]:
    """«A 191 1234567 0» (pago Telecrédito a una cuenta BCP) → ["191", "1234567"] para buscarla en el proveedor."""
    m = re.match(r"A\s+(\d{3})\s+(\d{5,10})\s+\d", descripcion or "")
    return [m.group(1), m.group(2)] if m else []
