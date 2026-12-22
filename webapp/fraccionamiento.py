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
_DEFECTO = {"max_cuotas": 3, "min_cuotas": 2, "tipos_producto": ["cuota_anual"], "frecuencia_meses": 1,
            # Recordatorios automáticos al socio: apagados hasta que el equipo los encienda (envían correos)
            "recordatorios_auto": False, "dias_antes": 3}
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
    if pago.get("en_acuerdo"):
        return "Este año se paga dentro de un acuerdo de pago de varios años."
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
    if len(actuales) + len(montos_nuevos) > r["max_cuotas"] and not pago.get("acuerdo"):
        raise Invalido(f"Un fraccionamiento tiene como máximo {r['max_cuotas']} cuotas.")
    suma = round(sum(float(c.get("monto") or 0) for c in actuales) + sum(montos_nuevos), 2)
    total = round(float(pago.get("monto_objetivo") or 0) or pdb.monto_a_cobrar(pago), 2)
    if suma - total >= TOLERANCIA:
        raise Invalido(f"Las cuotas sumarían S/ {suma:,.2f} y el pago vale S/ {total:,.2f}.")


def anios_del_acuerdo(pago: dict) -> list[str]:
    """Años que cubre un acuerdo de pago de varios años ([] si es un fraccionamiento de un solo año)."""
    return [str(x.get("periodo")) for x in (pago.get("acuerdo") or {}).get("cubre") or [] if x.get("periodo")]


def descripcion_plan(pago: dict) -> str:
    """«cuota anual 2026» o, en un acuerdo de varios años, «cuotas 2023, 2024 y 2025»."""
    anios = anios_del_acuerdo(pago)
    if len(anios) > 1:
        return "cuotas " + ", ".join(anios[:-1]) + " y " + anios[-1]
    return f"cuota anual {pago.get('periodo') or ''}".strip()


def es_cuota_de_fraccionamiento(orden: dict) -> bool:
    return orden.get("tipo") == "cuota" and orden.get("cuota_numero") not in (None, "", 0)


def medio_permitido_web(orden: dict, metodo: dict | None = None, tarjeta: bool = False) -> bool:
    """Una cuota de fraccionamiento se paga solo por depósito o transferencia (cuenta bancaria o recaudadora)."""
    if not es_cuota_de_fraccionamiento(orden):
        return True
    if tarjeta:
        return False
    return (metodo or {}).get("tipo") == "deposito"


def guardar_reglas(cambios: dict) -> dict:
    limpio = {}
    if "recordatorios_auto" in cambios:
        limpio["recordatorios_auto"] = bool(cambios["recordatorios_auto"])
    if "dias_antes" in cambios:
        try:
            limpio["dias_antes"] = max(1, min(15, int(cambios["dias_antes"])))
        except (TypeError, ValueError):
            raise Invalido("Los días de aviso deben ser un número de 1 a 15.")
    if limpio:
        db.config.update_one({"_id": _CONFIG}, {"$set": limpio}, upsert=True)
    return reglas()


# ── Tablero: lo que toca hacer hoy con las cuotas ─────────────────────────────

def tablero() -> dict:
    """Cuotas por vencer en 7 días, vencidas, cobradas sin comprobante, con comprobante por emitir y emitidas que aún
    no aparecen en el banco. Pocas consultas: pagos con cuotas, sus comprobantes y una marca del banco."""
    from datetime import timedelta
    from bson import ObjectId
    from webapp import bancos, db as pdb
    hoy = date.today()
    h, en7 = hoy.isoformat(), (hoy + timedelta(days=7)).isoformat()
    res = {"por_vencer": 0, "vencidas": 0, "sin_comprobante": 0, "por_emitir": 0, "sin_conciliar": 0}
    comp_ids = set()
    for p in pdb.payments_col.find({"cuotas.0": {"$exists": True}}, {"cuotas": 1}):
        for c in p.get("cuotas") or []:
            if c.get("estado") == "pagado":
                if c.get("comprobante_id") and ObjectId.is_valid(str(c["comprobante_id"])):
                    comp_ids.add(ObjectId(str(c["comprobante_id"])))
                else:
                    res["sin_comprobante"] += 1
            elif c.get("fecha_venc"):
                if c["fecha_venc"] < h:
                    res["vencidas"] += 1
                elif c["fecha_venc"] <= en7:
                    res["por_vencer"] += 1
    comps = list(pdb.comprobantes_col.find({"_id": {"$in": list(comp_ids)}}, {"estado": 1, "items": 1, "orden_id": 1}))
    res["por_emitir"] = sum(1 for c in comps if c.get("estado") == "pre_registrado")
    emitidos = [c for c in comps if c.get("estado") == "emitido"]
    bancos.marcar_en_banco(emitidos, "comprobante")
    res["sin_conciliar"] = sum(1 for c in emitidos if not c.get("en_banco"))
    return res


# ── Recordatorios automáticos (correo al socio) ───────────────────────────────

def _correo_recordatorio(socio: dict, pago: dict, cuotas: list[dict]) -> tuple[str, str]:
    """Un solo correo por socio y fraccionamiento, con todas las cuotas que toca avisar hoy."""
    from html import escape
    from webapp import mailer
    from config import catalogos as _cat
    nombre = escape(f"{(socio.get('nombres') or '').strip()} {(socio.get('apellidos') or '').strip()}".strip() or "asociado(a)")
    n_total = len(pago.get("cuotas") or [])
    hoy = date.today().isoformat()
    fecha = lambda f: f"{f[8:10]}/{f[5:7]}/{f[:4]}" if len(f or "") == 10 else ""  # noqa: E731
    vencidas = [c for c in cuotas if (c.get("fecha_venc") or "") < hoy]
    if len(cuotas) == 1:
        c = cuotas[0]
        asunto = (f"Tu cuota {c['numero']} de {n_total} venció el {fecha(c['fecha_venc'])}" if vencidas
                  else f"Tu cuota {c['numero']} de {n_total} vence el {fecha(c['fecha_venc'])}")
    else:
        asunto = f"Tienes {len(cuotas)} cuotas de tu fraccionamiento " + ("vencidas" if len(vencidas) == len(cuotas) else "por pagar")
    texto = ("Te recordamos que tienes cuotas de tu fraccionamiento vencidas y pendientes de pago." if vencidas
             else "Te recordamos que se acerca el vencimiento de una cuota de tu fraccionamiento.")
    filas = "".join(
        f'<tr><td style="padding:6px 12px 6px 0">Cuota {c["numero"]} de {n_total}</td>'
        f'<td style="padding:6px 12px 6px 0">vence {fecha(c.get("fecha_venc"))}{" (vencida)" if c in vencidas else ""}</td>'
        f'<td style="padding:6px 0;text-align:right"><strong>S/ {float(c.get("monto") or 0):,.2f}</strong></td></tr>' for c in cuotas)
    base = mailer._url_publica()
    enlace = (f'<p style="margin:20px 0"><a href="{base}/web/cuenta#cuotas" style="background:#1e3a5f;color:#fff;padding:10px 18px;'
              f'border-radius:8px;text-decoration:none">Ver y pagar mis cuotas</a></p>') if base else ""
    org = _cat.get_organizacion()
    html = mailer._base_html(f"""
      <h2 style="margin:0 0 16px;color:#1e3a5f;font-size:20px">{escape(asunto)}</h2>
      <p style="color:#475569;line-height:1.6">Estimado(a) <strong>{nombre}</strong>,</p>
      <p style="color:#475569;line-height:1.6">{texto} {escape(descripcion_plan(pago)).capitalize()}:</p>
      <table style="border-collapse:collapse;margin:12px 0;color:#1e293b;font-size:14px">{filas}</table>
      <p style="color:#475569;line-height:1.6">Puedes pagarlas por depósito o transferencia a la cuenta de IPIDET e informar el pago desde tu cuenta en la página web.</p>
      {enlace}
      <p style="color:#475569;line-height:1.6">Si ya las pagaste, escríbenos a {escape(org.get('email') or '')} y lo revisamos.</p>
      <p style="color:#475569;line-height:1.6;margin-top:24px">Cordialmente,<br><strong>Equipo IPIDET</strong></p>
    """)
    return asunto, html


def recordatorios_de_hoy() -> list[dict]:
    """Lo que toca avisar hoy: cada cuota pendiente recibe como máximo un aviso «por vencer» (dias_antes antes) y uno
    «vencida» (desde el día siguiente al vencimiento). Nunca a una deuda a cargo de su empresa."""
    from datetime import timedelta
    from webapp import db as pdb
    r = reglas()
    hoy = date.today()
    antes = (hoy + timedelta(days=int(r["dias_antes"]))).isoformat()
    a_cargo = pdb.pagos_a_cargo_de_empresa()
    out = []
    for p in pdb.payments_col.find({"estado": "fraccionamiento", "cuotas.0": {"$exists": True}}):
        if pdb.a_cargo_de_empresa(p, a_cargo):
            continue
        for c in p.get("cuotas") or []:
            if c.get("estado") == "pagado" or not c.get("fecha_venc"):
                continue
            avisos = c.get("avisos") or []
            if c["fecha_venc"] < hoy.isoformat() and "vencida" not in avisos:
                out.append({"pago": p, "cuota": c, "tipo": "vencida"})
            elif hoy.isoformat() <= c["fecha_venc"] <= antes and "antes" not in avisos:
                out.append({"pago": p, "cuota": c, "tipo": "antes"})
    return out


async def enviar_recordatorios_auto() -> dict:
    """Ciclo diario: envía los recordatorios de hoy si están encendidos. Marca cada aviso en la cuota (`avisos`)."""
    from webapp import db as pdb, mailer
    if not reglas()["recordatorios_auto"]:
        return {"enviados": 0, "apagado": True}
    enviados = fallidos = 0
    por_pago: dict = {}
    for x in recordatorios_de_hoy():
        por_pago.setdefault(x["pago"]["_id"], {"pago": x["pago"], "items": []})["items"].append(x)
    for grupo in por_pago.values():
        p = grupo["pago"]
        s = pdb.members_col.find_one({"member_id": p.get("member_id")}, {"nombres": 1, "apellidos": 1, "emails": 1}) or {}
        email = next((e["email"] for e in s.get("emails") or [] if e.get("estado") == "habilitado" and e.get("principal")), "")             or next((e["email"] for e in s.get("emails") or [] if e.get("estado") == "habilitado"), "")
        if not email:
            continue
        asunto, html = _correo_recordatorio(s, p, [x["cuota"] for x in grupo["items"]])
        try:
            await mailer.send_email(email, asunto, html)
        except Exception as e:   # noqa: BLE001 — un correo que falla no detiene a los demás
            fallidos += 1
            print(f"[fraccionamiento] recordatorio a {p.get('member_id')}: {e}")
            continue
        for x in grupo["items"]:
            pdb.payments_col.update_one({"_id": p["_id"]}, {"$addToSet": {"cuotas.$[el].avisos": x["tipo"]}},
                                        array_filters=[{"el.numero": x["cuota"]["numero"]}])
        enviados += 1
    return {"enviados": enviados, "fallidos": fallidos}
