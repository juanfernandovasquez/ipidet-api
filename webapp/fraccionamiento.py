"""Fraccionamiento de la cuota anual: un plan de pagos con total fijo (decisiones del usuario, 2026-12-20).

- **Solo Lima:** se fracciona un pago cuyo producto es la cuota anual de Lima (tipo de producto en
  `config.fraccionamiento_config.tipos_producto`, por defecto «cuota_anual»); provincias no.
- **Hasta 3 cuotas** (`max_cuotas`), que suman exactamente lo que vale el pago (`db.monto_a_cobrar`: precio menos
  descuento). No se agregan cuotas sueltas: el plan se arma de una vez.
- **Desde la página web**, el socio solo fracciona el **período actual** (nunca uno pasado, p. ej. 2025). El equipo,
  desde el panel, cualquiera.
- **Cada cuota se paga por depósito o transferencia** (cuenta bancaria o recaudadora); la tarjeta solo para el pago
  completo (`medio_permitido_web`).
- **Un comprobante por cada cuota**, al registrar su cobro (`registrar_cobro`).
- **Al cobrar la última cuota el pago pasa solo a «pagado»** (`db._sync_estado_from_cuotas`).
Nada de esto se escribe en el código como dato: las reglas viven en `config.fraccionamiento_config` (R10).
"""
import calendar
from datetime import date

from config import catalogos
from config.mongo_client import db

_CONFIG = "fraccionamiento_config"
_DEFECTO = {"max_cuotas": 3, "min_cuotas": 2, "tipos_producto": ["cuota_anual"], "frecuencia_meses": 1}
TOLERANCIA = 0.005


class Invalido(ValueError):
    pass


def reglas() -> dict:
    doc = db.config.find_one({"_id": _CONFIG}) or {}
    return {**_DEFECTO, **{k: doc[k] for k in _DEFECTO if k in doc}}


def _producto(pago: dict) -> dict:
    from webapp import db as pdb
    from bson import ObjectId
    pid = str(pago.get("producto_id") or "")
    return (pdb.productos_col.find_one({"_id": ObjectId(pid)}, {"tipo": 1, "nombre": 1}) or {}) if ObjectId.is_valid(pid) else {}


def motivo_no_fraccionable(pago: dict | None, desde_web: bool = False) -> str:
    """Por qué no se puede fraccionar este pago ("" = sí se puede)."""
    from webapp import db as pdb
    if not pago:
        return "El pago no existe."
    r = reglas()
    if _producto(pago).get("tipo") not in r["tipos_producto"]:
        return "Solo se fracciona la cuota anual de Lima."
    if pago.get("cuotas"):
        return "Ya tiene un fraccionamiento."
    if pago.get("pagos_parciales"):
        return "Ya tiene pagos parciales: no se puede fraccionar."
    if pago.get("estado") not in ("debe", "fraccionamiento"):
        return "Solo se fracciona una cuota pendiente de pago."
    if pdb.a_cargo_de_empresa(pago, pdb.pagos_a_cargo_de_empresa()):
        return "Esta cuota la paga su empresa (factura al crédito)."
    if desde_web and str(pago.get("periodo") or "") != catalogos.get_periodo_actual():
        return f"Desde la página web solo se fracciona la cuota {catalogos.get_periodo_actual()}."
    if pdb.monto_a_cobrar(pago) <= 0:
        return "No tiene monto por cobrar."
    return ""


def _mas_meses(d: date, meses: int) -> date:
    m = d.month - 1 + meses
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def calendario(total: float, n: int, primera: date, frecuencia_meses: int = 1) -> list[dict]:
    """n cuotas iguales al céntimo (la última absorbe el redondeo), una cada `frecuencia_meses`."""
    base = round(total / n, 2)
    cuotas = []
    for i in range(n):
        monto = base if i < n - 1 else round(total - base * (n - 1), 2)
        cuotas.append({"monto": monto, "fecha_venc": _mas_meses(primera, i * frecuencia_meses).isoformat()})
    return cuotas


def crear_plan(payment_id: str, n_cuotas: int, fecha_primera: str = "", usuario: str = "", desde_web: bool = False,
               frecuencia_meses: int | None = None, empresa: str | None = None) -> dict:
    """Arma el fraccionamiento de un pago de una sola vez. Devuelve {total, cuotas}."""
    from bson import ObjectId
    from webapp import db as pdb
    pago = pdb.payments_col.find_one({"_id": ObjectId(payment_id)}) if ObjectId.is_valid(str(payment_id)) else None
    motivo = motivo_no_fraccionable(pago, desde_web)
    if motivo:
        raise Invalido(motivo)
    r = reglas()
    try:
        n = int(n_cuotas)
    except (TypeError, ValueError):
        n = 0
    if not r["min_cuotas"] <= n <= r["max_cuotas"]:
        raise Invalido(f"Elige de {r['min_cuotas']} a {r['max_cuotas']} cuotas.")
    try:
        primera = date.fromisoformat(fecha_primera) if fecha_primera else date.today()
    except ValueError:
        raise Invalido("La fecha de la primera cuota no es válida.")
    if desde_web:
        primera = date.today()
    total = round(pdb.monto_a_cobrar(pago), 2)
    cuotas = calendario(total, n, primera, int(frecuencia_meses or r["frecuencia_meses"]))
    if empresa is not None:
        pdb.update_payment(payment_id, estado="debe", empresa=empresa or None)
    pdb.set_monto_objetivo(payment_id, total)
    pdb.add_cuotas_batch(payment_id, cuotas)
    pdb.payments_col.update_one({"_id": pago["_id"]}, {"$set": {"fraccionamiento": {
        "creado_por": usuario or "equipo", "origen": "web" if desde_web else "panel", "n_cuotas": n, "total": total,
        "fecha": date.today().isoformat()}}})
    return {"total": total, "cuotas": cuotas}


def validar_cuotas_nuevas(pago: dict, montos_nuevos: list[float]) -> None:
    """Para agregar cuotas sueltas a un plan (panel): nunca más de `max_cuotas` ni más que lo que vale el pago."""
    from webapp import db as pdb
    r = reglas()
    actuales = pago.get("cuotas") or []
    if len(actuales) + len(montos_nuevos) > r["max_cuotas"]:
        raise Invalido(f"Un fraccionamiento tiene como máximo {r['max_cuotas']} cuotas.")
    suma = round(sum(float(c.get("monto") or 0) for c in actuales) + sum(montos_nuevos), 2)
    total = round(float(pago.get("monto_objetivo") or 0) or pdb.monto_a_cobrar(pago), 2)
    if suma - total >= TOLERANCIA:
        raise Invalido(f"Las cuotas sumarían S/ {suma:,.2f} y el pago vale S/ {total:,.2f}.")


def es_cuota_de_fraccionamiento(orden: dict) -> bool:
    return orden.get("tipo") == "cuota" and orden.get("cuota_numero") not in (None, "", 0)


def medio_permitido_web(orden: dict, metodo: dict | None = None, tarjeta: bool = False) -> bool:
    """Una cuota de fraccionamiento se paga solo por depósito o transferencia (cuenta bancaria o recaudadora)."""
    if not es_cuota_de_fraccionamiento(orden):
        return True
    if tarjeta:
        return False
    return (metodo or {}).get("tipo") == "deposito"
