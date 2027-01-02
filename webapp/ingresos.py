"""Depósitos de ingresos: el N.º de operación del banco en los comprobantes (decisión del usuario, 2026-12-20).

Igual que el «pago de egresos» (una operación del banco que junta varios egresos), un **depósito** es una operación
del estado de cuenta que junta lo que entró por ella:

- **Varios comprobantes en un depósito:** p. ej. Niubiz abona en una sola operación varias ventas con tarjeta, menos
  su comisión (`comision`: abono = total − comisión).
- **Un comprobante en varios depósitos:** el cliente transfiere en partes; cada parte dice cuánto va en ese depósito.
  Una factura al crédito se deposita por cuota (`cuota`).

Colección `ingresos_depositos`: numero, fecha, operacion (+ operacion_n, única entre vigentes), partes
[{comprobante_id, cuota, monto}], total, comision, abono, cuenta, medio, origen (comprobantes | banco), estado
(vigente | anulado), movimiento_id, historial. El N.º de operación de un ingreso se escribe solo aquí (Comprobantes);
Cobranzas lo lee del comprobante de cada pago (FK). Nada se deduce: todo va por FK y por el N.º de operación (R8).
Nunca escribe estados de pagos (R3). Una cuota al crédito queda cobrada sola cuando su abono está conciliado en Bancos
(`bancos.cobrar_creditos` → `db.cobrar_segun_banco`).
"""
import re
from datetime import date, datetime, timezone

from bson import ObjectId

from config.mongo_client import db
from webapp import bancos_bcp, forma_pago

depositos_col = db.ingresos_depositos
TOLERANCIA = 0.005


def asegurar_indices() -> None:
    for campos in ([("operacion_n", 1)], [("partes.comprobante_id", 1)], [("numero", 1)]):
        try:
            depositos_col.create_index(campos)
        except Exception:   # noqa: BLE001 — un índice que no se crea no impide trabajar
            pass


def _oid(x):
    try:
        return ObjectId(str(x))
    except Exception:
        return None


def _ahora():
    return datetime.now(timezone.utc)


def _monto(valor, nombre: str, minimo: float = 0.0) -> float:
    try:
        v = round(float(str(valor if valor not in (None, "") else 0).replace(",", "")), 2)
    except ValueError:
        raise ValueError(f"{nombre}: escribe un número.")
    if v < minimo:
        raise ValueError(f"{nombre}: no puede ser menor que {minimo:,.2f}.")
    return v


def _fecha(valor: str) -> str:
    valor = (valor or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", valor):
        raise ValueError("Escribe la fecha del depósito.")
    date.fromisoformat(valor)
    return valor


# ── Lo que vale cada comprobante y lo que ya se depositó ─────────────────────

def base_de(comp: dict, cuota=None) -> float:
    """Lo que se puede depositar de un comprobante (o de una de sus cuotas al crédito): su monto menos las notas."""
    if cuota not in (None, ""):
        c = next((c for c in forma_pago.cuotas_de(comp) if int(c["numero"]) == int(cuota)), None)
        if not c:
            raise ValueError(f"El comprobante no tiene la cuota {cuota}.")
        return round(float(c["monto"]), 2)
    return round(float(comp.get("monto_total") or 0) - float(comp.get("monto_acreditado") or 0), 2)


def depositado(comprobante_id: str, cuota=None, excluir_deposito=None) -> float:
    total = 0.0
    q = {"estado": "vigente", "partes.comprobante_id": str(comprobante_id)}
    if excluir_deposito:
        q["_id"] = {"$ne": excluir_deposito}
    for d in depositos_col.find(q, {"partes": 1}):
        for p in d.get("partes") or []:
            if p["comprobante_id"] == str(comprobante_id) and (cuota in (None, "") or str(p.get("cuota")) == str(cuota)):
                total += float(p["monto"])
    return round(total, 2)


def por_depositar(comp: dict, cuota=None) -> float:
    return round(base_de(comp, cuota) - depositado(str(comp["_id"]), cuota), 2)


def _validar_comprobante(comp: dict | None, cuota) -> dict:
    if not comp:
        raise ValueError("El comprobante ya no existe.")
    if comp.get("tipo") == "nota_credito":
        raise ValueError("Una nota de crédito no se deposita.")
    if comp.get("estado") in ("anulado", "pre_registrado") or comp.get("anulado_por_nc"):
        raise ValueError(f"{comp.get('numero') or 'El borrador'}: solo se deposita un comprobante emitido y vigente.")
    if forma_pago.cuotas_de(comp) and comp.get("tipo") == "factura" and cuota in (None, ""):
        raise ValueError("Es una factura al crédito: elige qué cuota se depositó.")
    return comp


# ── Lo que dice la constancia de pago ────────────────────────────────────────

def limpiar_constancias(filas, total, fecha: str = "") -> list[dict]:
    """[{operacion, operacion_n, fecha, monto}] de las constancias que mandó quien pagó, anotadas al hacer el comprobante
    (el banco se revisa días después). No es un depósito: un N.º de otro banco puede no ser el del estado de cuenta. Si al
    cargar el banco aparece esa operación por ese monto, el abono se liga solo (`bancos._por_constancia`)."""
    out, suma = [], 0.0
    filas = [f for f in (filas or []) if isinstance(f, dict) and str(f.get("operacion") or "").strip()][:10]
    for f in filas:
        op = str(f["operacion"]).strip()[:40]
        op_n = operacion_valida(op)
        if not op_n:
            raise ValueError(f"«{op}» no es un N.º de operación: debe tener números.")
        if any(x["operacion_n"] == op_n for x in out):
            raise ValueError(f"La operación {op} está escrita dos veces.")
        if len(filas) > 1 and f.get("monto") in (None, ""):
            raise ValueError(f"Escribe cuánto se pagó con la operación {op}.")
        monto = _monto(f.get("monto") if f.get("monto") not in (None, "") else total, f"Operación {op}", 0.01)
        suma += monto
        dia = str(f.get("fecha") or fecha or "").strip()[:10]
        out.append({"operacion": op, "operacion_n": op_n, "monto": monto, "fecha": _fecha(dia) if dia else ""})
    if suma - float(total or 0) >= TOLERANCIA:
        raise ValueError(f"Las constancias suman S/ {suma:,.2f} y el comprobante es por S/ {float(total or 0):,.2f}.")
    return out


def constancia_repetida(filas: list[dict], comprobante_id: str = "") -> str:
    """Aviso (no impide guardar) si esa operación, por esas fechas, ya está anotada en otro comprobante o en su depósito."""
    from webapp import db as pdb
    for f in filas or []:
        campos = {"numero": 1, "empresa": 1, "destinatario_nombre": 1}
        otro = next((c for c in pdb.comprobantes_col.find(
            {"constancias.operacion_n": f["operacion_n"], "estado": {"$ne": "anulado"}, "_id": {"$ne": _oid(comprobante_id)}},
            {**campos, "constancias": 1, "fecha_pago": 1, "fecha_emision": 1})
            if any(x.get("operacion_n") == f["operacion_n"] and bancos_bcp.fechas_cercanas(
                f.get("fecha"), x.get("fecha") or c.get("fecha_pago") or c.get("fecha_emision")) for x in c["constancias"])), None)
        if not otro:
            dep = vigente_de(f["operacion_n"], f.get("fecha"))
            ajenos = [p["comprobante_id"] for p in (dep or {}).get("partes") or []]
            if ajenos and str(comprobante_id) not in ajenos:
                otro = pdb.comprobantes_col.find_one({"_id": _oid(ajenos[0])}, campos)
        if otro:
            quien = f"{otro.get('numero') or 'un borrador'} ({otro.get('empresa') or otro.get('destinatario_nombre') or 'sin nombre'})"
            return (f"La operación {f['operacion']} ya está anotada en {quien}. Si un solo depósito pagó los dos, está bien; "
                    "si no, revisa que no sea la misma constancia.")
    return ""


def ligar_constancias(comprobante_id: str) -> int:
    """Al quedar emitido un comprobante: si su abono ya estaba en Bancos, se liga en el acto (solo por llave). Nunca
    lanza: el comprobante ya quedó guardado o emitido, y el abono se vuelve a intentar al cargar el banco."""
    from webapp import bancos, db as pdb
    c = pdb.comprobantes_col.find_one({"_id": _oid(comprobante_id)}, {"constancias": 1, "estado": 1}) or {}
    if c.get("estado") != "emitido":
        return 0
    try:
        return sum(bancos.ligar_operacion(x["operacion"], x.get("fecha") or "") for x in c.get("constancias") or [])
    except Exception as e:   # noqa: BLE001
        print(f"[bancos] constancia de {comprobante_id}: {type(e).__name__}: {e}")
        return 0


# ── Registrar, editar, quitar ────────────────────────────────────────────────

def _hist(accion: str, usuario: str, detalle: str = "") -> dict:
    return {"fecha": _ahora(), "accion": accion, "usuario": usuario or "equipo", "detalle": detalle[:300]}


def _recalcular(dep: dict) -> dict:
    total = round(sum(float(p["monto"]) for p in dep.get("partes") or []), 2)
    comision = round(float(dep.get("comision") or 0), 2)
    return {"total": total, "abono": round(total - comision, 2)}


def _soltar_del_banco(dep: dict, motivo: str) -> bool:
    """Si el depósito estaba conciliado, la conciliación vuelve a pendiente (ya no cuadraría): se vuelve a ligar en
    Bancos, sola si la operación y el monto coinciden."""
    from webapp import bancos
    mov = db.bancos_movimientos.find_one({"claves": f"deposito:{dep['_id']}"}, {"_id": 1})
    if not mov:
        return False
    bancos.desconciliar(str(mov["_id"]), f"Comprobantes: {motivo}")
    return True


def operacion_valida(operacion) -> str:
    """El N.º de operación normalizado, solo si tiene números: el estado de cuenta a veces trae un texto suelto
    («SUC» de «TRANSF.BCO.BBVA SUC») que no es una operación y juntaría abonos distintos."""
    op_n = bancos_bcp.normal_operacion(operacion)
    return op_n if re.search(r"\d", op_n) else ""


def vigente_de(operacion_n: str, fecha: str = "", excepto=None) -> dict | None:
    """El depósito vigente de esa operación, por esas fechas (`bancos_bcp.fechas_cercanas`)."""
    if not operacion_n:
        return None
    return bancos_bcp.la_mas_cercana(depositos_col.find({"operacion_n": operacion_n, "estado": "vigente", "_id": {"$ne": excepto}}), fecha)


def registrar(partes: list[dict], fecha: str, operacion: str, usuario: str, comision=None, cuenta: str = "",
              medio: str = "", origen: str = "comprobantes", movimiento_id: str = "") -> tuple[dict, bool]:
    """Pone uno o varios comprobantes (o cuotas) en el depósito de esa operación del banco. Si la operación ya es un
    depósito vigente, se suman a él (toman su fecha). `partes` = [{comprobante_id, cuota, monto}] (monto vacío = lo
    que falta depositar). `comision` None = no se toca. Devuelve (depósito, se soltó del banco)."""
    from webapp import db as pdb
    op = (operacion or "").strip()[:40]
    op_n = operacion_valida(op)
    if not op_n:
        raise ValueError("Escribe el N.º de operación del banco (con sus números, como sale en el estado de cuenta).")
    existente = vigente_de(op_n, fecha)
    fecha = existente["fecha"] if existente else _fecha(fecha)
    nuevas = []
    for p in partes:
        comp = _validar_comprobante(pdb.comprobantes_col.find_one({"_id": _oid(p.get("comprobante_id"))}), p.get("cuota"))
        cid = str(comp["_id"])
        cuota = int(p["cuota"]) if p.get("cuota") not in (None, "") else None
        if existente and any(x["comprobante_id"] == cid and x.get("cuota") == cuota for x in existente.get("partes") or []):
            raise ValueError(f"{comp.get('numero')} ya está en el depósito N.º {existente['numero']} (operación {existente['operacion']}): "
                             "corrige el monto ahí.")
        falta = por_depositar(comp, cuota)
        monto = falta if p.get("monto") in (None, "") else _monto(p["monto"], "Monto", 0.01)
        if monto <= 0 or falta < TOLERANCIA:
            raise ValueError(f"{comp.get('numero')}" + (f" cuota {cuota}" if cuota else "") + " ya está depositado completo.")
        if monto - falta >= TOLERANCIA:
            raise ValueError(f"{comp.get('numero')}" + (f" cuota {cuota}" if cuota else "")
                             + f": falta depositar S/ {falta:,.2f}; no se puede poner S/ {monto:,.2f}.")
        nuevas.append({"comprobante_id": cid, "cuota": cuota, "monto": monto, "numero": comp.get("numero") or ""})
    if not nuevas:
        raise ValueError("Elige al menos un comprobante.")
    if origen != "banco":
        _cabe_en_el_banco(op, fecha, existente, nuevas, comision)
    if existente:
        partes_todas = (existente.get("partes") or []) + nuevas
        cambios = {"partes": partes_todas}
        if comision is not None:
            cambios["comision"] = _monto(comision, "Comisión")
        dep = {**existente, **cambios}
        cambios.update(_recalcular(dep))
        if cambios["abono"] < 0:
            raise ValueError("La comisión no puede ser mayor que lo depositado.")
        depositos_col.update_one({"_id": existente["_id"]}, {"$set": cambios, "$push": {"historial": _hist(
            "Se sumaron comprobantes", usuario, ", ".join(n["numero"] for n in nuevas))}})
        dep = depositos_col.find_one({"_id": existente["_id"]})
        return dep, _soltar_del_banco(dep, f"se sumaron comprobantes al depósito N.º {dep['numero']}")
    ultimo = depositos_col.find_one(sort=[("numero", -1)])
    doc = {"numero": int((ultimo or {}).get("numero") or 0) + 1, "fecha": fecha, "operacion": op, "operacion_n": op_n,
           "partes": nuevas, "comision": _monto(comision, "Comisión") if comision not in (None, "") else 0.0,
           "cuenta": (cuenta or "").strip()[:60], "medio": (medio or "").strip()[:60], "origen": origen,
           "estado": "vigente", "movimiento_id": movimiento_id or "", "usuario": usuario or "equipo",
           "created_at": _ahora(), "historial": [_hist("Registrado", usuario)]}
    doc.update(_recalcular(doc))
    if doc["abono"] < 0:
        raise ValueError("La comisión no puede ser mayor que lo depositado.")
    doc["_id"] = depositos_col.insert_one(doc).inserted_id
    return doc, False


def _cabe_en_el_banco(op: str, fecha: str, existente: dict | None, nuevas: list[dict], comision) -> None:
    """Si el abono de esa operación ya está en un estado de cuenta, el depósito no puede pasar de lo que entró al banco
    (así no se suma por error un comprobante al depósito de otro cliente)."""
    from webapp import bancos
    abonos = bancos.abonos_de_operacion(op, fecha)
    if len(abonos) != 1:
        return
    banco = round(abonos[0]["monto"], 2)
    antes = (existente.get("partes") or []) if existente else []
    total = round(sum(float(p["monto"]) for p in antes + nuevas), 2)
    com = _monto(comision, "Comisión") if comision not in (None, "") else float((existente or {}).get("comision") or 0)
    if total - com - banco >= TOLERANCIA:
        ya = ", ".join(f"{p.get('numero') or '?'} (S/ {float(p['monto']):,.2f})" for p in antes)
        raise ValueError(f"En el banco, la operación {abonos[0].get('operacion')} del {abonos[0]['fecha']} es un abono de "
                         f"S/ {banco:,.2f}" + (f" y ya tiene {ya}" if ya else "")
                         + f". Con esto sumaría S/ {total - com:,.2f}. Revisa el N.º de operación o el monto"
                         + " (si la diferencia es comisión, escríbela en «Comisión»).")


def deshacer_de_banco(deposito_id: str, movimiento_id: str, usuario: str) -> bool:
    """Al quitar en Bancos la conciliación de un abono, el depósito que se formó al ligarlo se anula, solo si salió de
    ese abono y nadie lo cambió después (lo registrado en Comprobantes se queda)."""
    dep = depositos_col.find_one({"_id": _oid(deposito_id), "estado": "vigente"})
    if (not dep or dep.get("origen") != "banco" or dep.get("movimiento_id") != movimiento_id
            or len(dep.get("historial") or []) > 1):
        return False
    depositos_col.update_one({"_id": dep["_id"]}, {"$set": {"estado": "anulado"}, "$push": {"historial": _hist(
        "Anulado: se quitó la conciliación del abono en Bancos", usuario)}})
    return True


def editar(deposito_id: str, datos: dict, usuario: str) -> tuple[dict, bool]:
    """Corrige fecha, N.º de operación, comisión, cuenta, medio y el monto de cada parte."""
    dep = depositos_col.find_one({"_id": _oid(deposito_id), "estado": "vigente"})
    if not dep:
        raise ValueError("Ese depósito ya no existe.")
    from webapp import db as pdb
    op = (datos.get("operacion") or dep["operacion"]).strip()[:40]
    op_n = operacion_valida(op)
    if not op_n:
        raise ValueError("Escribe el N.º de operación del banco.")
    otro = vigente_de(op_n, _fecha(datos.get("fecha") or dep["fecha"]), excepto=dep["_id"])
    if otro:
        raise ValueError(f"La operación {op} ya es el depósito N.º {otro['numero']}.")
    partes = []
    montos = {f"{m.get('comprobante_id')}|{m.get('cuota') or ''}": m.get("monto") for m in datos.get("partes") or []}
    for p in dep.get("partes") or []:
        clave = f"{p['comprobante_id']}|{p.get('cuota') or ''}"
        monto = float(p["monto"]) if clave not in montos else _monto(montos[clave], "Monto", 0.01)
        if clave in montos:
            comp = pdb.comprobantes_col.find_one({"_id": _oid(p["comprobante_id"])})
            libre = round(base_de(comp, p.get("cuota")) - depositado(p["comprobante_id"], p.get("cuota"), dep["_id"]), 2)
            if monto - libre >= TOLERANCIA:
                raise ValueError(f"{p.get('numero')}: como máximo S/ {libre:,.2f} en este depósito.")
        partes.append({**p, "monto": monto})
    cambios = {"fecha": _fecha(datos.get("fecha") or dep["fecha"]), "operacion": op, "operacion_n": op_n, "partes": partes,
               "comision": _monto(datos.get("comision", dep.get("comision")), "Comisión"),
               "cuenta": (datos.get("cuenta", dep.get("cuenta")) or "").strip()[:60],
               "medio": (datos.get("medio", dep.get("medio")) or "").strip()[:60]}
    cambios.update(_recalcular({**dep, **cambios}))
    if cambios["abono"] < 0:
        raise ValueError("La comisión no puede ser mayor que lo depositado.")
    soltar = op_n != dep.get("operacion_n") or abs(cambios["abono"] - float(dep.get("abono") or 0)) >= TOLERANCIA
    depositos_col.update_one({"_id": dep["_id"]}, {"$set": cambios, "$push": {"historial": _hist("Corregido", usuario)}})
    dep = depositos_col.find_one({"_id": dep["_id"]})
    soltado = _soltar_del_banco(dep, f"se corrigió el depósito N.º {dep['numero']}") if soltar else False
    from webapp import bancos
    bancos.cobrar_creditos({p["comprobante_id"] for p in partes})   # cambió cuánto va a cada cuota
    return dep, soltado


def quitar(deposito_id: str, comprobante_id: str, cuota, usuario: str) -> tuple[dict, bool]:
    """Saca un comprobante (o una cuota) del depósito. Sin partes, el depósito se anula."""
    dep = depositos_col.find_one({"_id": _oid(deposito_id), "estado": "vigente"})
    if not dep:
        raise ValueError("Ese depósito ya no existe.")
    cuota = int(cuota) if cuota not in (None, "") else None
    partes = [p for p in dep.get("partes") or [] if not (p["comprobante_id"] == str(comprobante_id) and p.get("cuota") == cuota)]
    if len(partes) == len(dep.get("partes") or []):
        raise ValueError("Ese comprobante no está en el depósito.")
    soltado = _soltar_del_banco(dep, f"se quitó un comprobante del depósito N.º {dep['numero']}")
    if not partes:
        depositos_col.update_one({"_id": dep["_id"]}, {"$set": {"estado": "anulado", "partes": []},
                                                       "$push": {"historial": _hist("Anulado (sin comprobantes)", usuario)}})
    else:
        cambios = {"partes": partes}
        cambios.update(_recalcular({**dep, **cambios}))
        depositos_col.update_one({"_id": dep["_id"]}, {"$set": cambios,
                                                       "$push": {"historial": _hist("Se quitó un comprobante", usuario)}})
    return depositos_col.find_one({"_id": dep["_id"]}), soltado


# ── Lectura para las pantallas ───────────────────────────────────────────────

def de_comprobantes(ids: list[str]) -> dict[str, list[dict]]:
    """{comprobante_id: [{id, numero, operacion, fecha, monto, cuota, comision, abono, n_comprobantes, en_banco}]}
    para una lista, en dos consultas (depósitos y movimientos del banco que los ligan)."""
    ids = [str(i) for i in ids if i]
    if not ids:
        return {}
    deps = list(depositos_col.find({"estado": "vigente", "partes.comprobante_id": {"$in": ids}}))
    movs = {}
    if deps:
        for m in db.bancos_movimientos.find({"claves": {"$in": [f"deposito:{d['_id']}" for d in deps]}},
                                            {"fecha": 1, "claves": 1}):
            for k in m.get("claves") or []:
                if k.startswith("deposito:"):
                    movs[k[9:]] = m["fecha"]
    out: dict[str, list[dict]] = {}
    for d in deps:
        n = len({p["comprobante_id"] for p in d.get("partes") or []})
        for p in d.get("partes") or []:
            if p["comprobante_id"] in ids:
                out.setdefault(p["comprobante_id"], []).append({
                    "id": str(d["_id"]), "numero": d["numero"], "operacion": d["operacion"], "fecha": d["fecha"],
                    "monto": p["monto"], "cuota": p.get("cuota"), "comision": d.get("comision") or 0,
                    "abono": d.get("abono") or 0, "total": d.get("total") or 0, "n_comprobantes": n,
                    "en_banco": movs.get(str(d["_id"]), "")})
    for lista in out.values():
        lista.sort(key=lambda x: x["fecha"])
    return out


def deposito_de(comprobante_id: str, cache: dict | None = None) -> dict | None:
    """El primer depósito vigente en el que está un comprobante (para no ligarlo suelto en Bancos)."""
    k = ("deposito_de", str(comprobante_id))
    if cache is not None and k in cache:
        return cache[k]
    d = depositos_col.find_one({"estado": "vigente", "partes.comprobante_id": str(comprobante_id)}, {"numero": 1, "operacion": 1})
    if cache is not None:
        cache[k] = d
    return d


def resumen(dep: dict) -> dict:
    from webapp import db as pdb
    ids = [_oid(p["comprobante_id"]) for p in dep.get("partes") or []]
    comps = {str(c["_id"]): c for c in pdb.comprobantes_col.find({"_id": {"$in": ids}},
                                                                {"numero": 1, "empresa": 1, "destinatario_nombre": 1})}
    return {"id": str(dep["_id"]), "numero": dep["numero"], "operacion": dep["operacion"], "fecha": dep["fecha"],
            "total": dep.get("total") or 0, "comision": dep.get("comision") or 0, "abono": dep.get("abono") or 0,
            "cuenta": dep.get("cuenta") or "", "medio": dep.get("medio") or "",
            "partes": [{"comprobante_id": p["comprobante_id"], "cuota": p.get("cuota"), "monto": p["monto"],
                        "numero": (comps.get(p["comprobante_id"]) or {}).get("numero") or p.get("numero") or "",
                        "cliente": (comps.get(p["comprobante_id"]) or {}).get("empresa")
                                   or (comps.get(p["comprobante_id"]) or {}).get("destinatario_nombre") or ""}
                       for p in dep.get("partes") or []]}


def por_operacion(operacion: str, fecha: str = "") -> dict | None:
    d = vigente_de(bancos_bcp.normal_operacion(operacion), fecha)
    return resumen(d) if d else None


def de_otra_fecha(operacion: str, fecha: str) -> dict | None:
    """Un depósito con ese número, pero de otra época: {numero, fecha}. Se avisa por si la fecha está mal escrita."""
    op_n = bancos_bcp.normal_operacion(operacion)
    d = depositos_col.find_one({"operacion_n": op_n, "estado": "vigente"}, {"numero": 1, "fecha": 1}, sort=[("fecha", -1)]) if op_n else None
    return {"numero": d["numero"], "fecha": d["fecha"]} if d and not bancos_bcp.fechas_cercanas(d["fecha"], fecha) else None
