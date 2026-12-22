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
            # Recordatorios al socio: nunca salen solos; el equipo los revisa y aprueba (decisión del usuario,
            # 2026-12-22). `dias_antes` = cuántos días antes del vencimiento se proponen.
            "dias_antes": 3}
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


# ── Recordatorios al socio: el equipo los revisa y aprueba (nunca salen solos) ───

def _fecha_pe(f: str) -> str:
    return f"{f[8:10]}/{f[5:7]}/{f[:4]}" if len(f or "") == 10 else ""


def _correo_recordatorio(socio: dict, pago: dict, cuotas: list[dict]) -> tuple[str, str]:
    """Un correo por fraccionamiento con las cuotas que toca recordar. El tono sube con el atraso (hasta 7 días,
    hasta 30, más de 30). `cuotas` trae `dias` (días de atraso; negativo = faltan)."""
    from html import escape
    from webapp import mailer
    nombre = escape(f"{(socio.get('nombres') or '').strip()} {(socio.get('apellidos') or '').strip()}".strip() or "asociado(a)")
    todas = pago.get("cuotas") or []
    n_total = len(todas)
    vencidas = [c for c in cuotas if c["dias"] > 0]
    atraso = max((c["dias"] for c in vencidas), default=0)
    plan = descripcion_plan(pago)
    if not vencidas:
        asunto = (f"Recordatorio: tu cuota {cuotas[0]['numero']} de {n_total} vence el {_fecha_pe(cuotas[0]['fecha_venc'])}"
                  if len(cuotas) == 1 else f"Recordatorio: tienes {len(cuotas)} cuotas por vencer")
        intro = "Te recordamos que se acerca el vencimiento de tu fraccionamiento."
        cierre = "Si ya realizaste el pago, puedes ignorar este mensaje."
    elif atraso <= 7:
        asunto = "Recordatorio de pago de tu fraccionamiento"
        intro = "Te recordamos que tienes una cuota de tu fraccionamiento pendiente de pago." if len(vencidas) == 1 \
            else f"Te recordamos que tienes {len(vencidas)} cuotas de tu fraccionamiento pendientes de pago."
        cierre = "Te agradecemos regularizar el pago a la brevedad."
    elif atraso <= 30:
        asunto = "Aviso: cuota vencida de tu fraccionamiento" if len(vencidas) == 1 else "Aviso: cuotas vencidas de tu fraccionamiento"
        intro = ("Te comunicamos que una cuota de tu fraccionamiento ya venció." if len(vencidas) == 1
                 else f"Te comunicamos que {len(vencidas)} cuotas de tu fraccionamiento ya vencieron.")
        cierre = "Te pedimos realizar el pago a la brevedad para mantener tu condición de asociado(a) al día."
    else:
        asunto = "Importante: cuotas vencidas de tu fraccionamiento"
        intro = ("Te informamos que tu fraccionamiento tiene cuotas con más de 30 días de atraso." if len(vencidas) > 1
                 else "Te informamos que tu fraccionamiento tiene una cuota con más de 30 días de atraso.")
        cierre = ("Te pedimos ponerte en contacto con nosotros para regularizar tu situación y mantener tu condición "
                  "de asociado(a) de IPIDET.")
    filas = "".join(
        f'<tr><td style="padding:6px 12px 6px 0">Cuota {c["numero"]} de {n_total}</td>'
        f'<td style="padding:6px 12px 6px 0">vence {_fecha_pe(c["fecha_venc"])}'
        f'{" (vencida)" if c["dias"] > 0 else ""}</td>'
        f'<td style="padding:6px 0;text-align:right"><strong>S/ {float(c["monto"]):,.2f}</strong></td></tr>' for c in cuotas)
    total = sum(float(c["monto"]) for c in cuotas)
    if len(cuotas) > 1:
        filas += (f'<tr><td colspan="2" style="padding:8px 12px 6px 0;border-top:1px solid #e2e8f0">Total</td>'
                  f'<td style="padding:8px 0 6px;border-top:1px solid #e2e8f0;text-align:right"><strong>S/ {total:,.2f}</strong></td></tr>')
    pagadas = sum(1 for c in todas if c.get("estado") == "pagado")
    base = mailer._url_publica()
    enlace = (f'<p style="margin:20px 0"><a href="{base}/web/cuenta#cuotas" style="background:#1e3a5f;color:#fff;padding:10px 18px;'
              f'border-radius:8px;text-decoration:none">Ver y pagar mis cuotas</a></p>') if base else ""
    org = catalogos.get_organizacion()
    html = mailer._base_html(f"""
      <h2 style="margin:0 0 16px;color:#1e3a5f;font-size:20px">{escape(asunto)}</h2>
      <p style="color:#475569;line-height:1.6">Estimado(a) <strong>{nombre}</strong>,</p>
      <p style="color:#475569;line-height:1.6">{intro} Fraccionamiento de tu {escape(plan)}:</p>
      <table style="border-collapse:collapse;margin:12px 0;color:#1e293b;font-size:14px">{filas}</table>
      <p style="color:#64748b;font-size:13px">Llevas {pagadas} de {n_total} cuotas pagadas.</p>
      <p style="color:#475569;line-height:1.6">Puedes pagarlas por depósito o transferencia a la cuenta de IPIDET e informar el pago desde tu cuenta en la página web.</p>
      {enlace}
      <p style="color:#475569;line-height:1.6">{cierre} Si ya pagaste, escríbenos a {escape(org.get('email') or '')} y lo revisamos.</p>
      <p style="color:#475569;line-height:1.6;margin-top:24px">Cordialmente,<br><strong>Equipo IPIDET</strong></p>
    """)
    return asunto, html


def _email_de(socio: dict) -> str:
    emails = socio.get("emails") or []
    return (next((e["email"] for e in emails if e.get("estado") == "habilitado" and e.get("principal")), "")
            or next((e["email"] for e in emails if e.get("estado") == "habilitado"), ""))


def propuestas_recordatorio() -> list[dict]:
    """Lo que se podría recordar hoy, un correo por fraccionamiento: sus cuotas pendientes vencidas o que vencen en
    `dias_antes` días. No envía nada. Cada propuesta trae el correo tal como saldría y cuándo se avisó por última vez,
    para que el equipo decida. Nunca a una deuda a cargo de su empresa."""
    from datetime import timedelta
    from webapp import db as pdb
    hoy = date.today()
    hasta = (hoy + timedelta(days=int(reglas()["dias_antes"]))).isoformat()
    a_cargo = pdb.pagos_a_cargo_de_empresa()
    pagos = [p for p in pdb.payments_col.find({"estado": "fraccionamiento", "cuotas.0": {"$exists": True}})
             if not pdb.a_cargo_de_empresa(p, a_cargo)]
    socios = {s["member_id"]: s for s in pdb.members_col.find(
        {"member_id": {"$in": list({p["member_id"] for p in pagos})}}, {"member_id": 1, "nombres": 1, "apellidos": 1, "emails": 1})}
    out = []
    for p in pagos:
        cuotas = []
        for c in sorted(p.get("cuotas") or [], key=lambda c: c.get("numero") or 0):
            fv = c.get("fecha_venc") or ""
            if c.get("estado") == "pagado" or not fv or fv > hasta:
                continue
            cuotas.append({"numero": c.get("numero"), "monto": float(c.get("monto") or 0), "fecha_venc": fv,
                           "dias": (hoy - date.fromisoformat(fv)).days, "avisado_el": c.get("avisado_el") or ""})
        if not cuotas:
            continue
        s = socios.get(p["member_id"], {})
        asunto, html = _correo_recordatorio(s, p, cuotas)
        out.append({
            "payment_id": str(p["_id"]), "member_id": p["member_id"], "periodo": p.get("periodo"),
            "nombre": f"{s.get('apellidos', '')}, {s.get('nombres', '')}".strip(", "), "email": _email_de(s),
            "plan": descripcion_plan(p), "n_total": len(p.get("cuotas") or []), "cuotas": cuotas,
            "total": round(sum(c["monto"] for c in cuotas), 2), "vencidas": sum(1 for c in cuotas if c["dias"] > 0),
            "ultimo_aviso": max((c["avisado_el"] for c in cuotas), default=""), "asunto": asunto, "html": html,
        })
    return sorted(out, key=lambda x: (-max(c["dias"] for c in x["cuotas"]), x["nombre"]))


async def enviar_recordatorios(payment_ids: list[str], usuario: str) -> list[dict]:
    """Envía SOLO los recordatorios que el equipo aprobó (por fraccionamiento), con el mismo contenido que vio.
    Marca en cada cuota avisada la fecha (`avisado_el`) y deja constancia en el pago (`recordatorios`)."""
    from bson import ObjectId
    from webapp import db as pdb, mailer
    elegidos = set(payment_ids or [])
    hoy = date.today().isoformat()
    res = []
    for x in propuestas_recordatorio():
        if x["payment_id"] not in elegidos:
            continue
        if not x["email"]:
            res.append({"payment_id": x["payment_id"], "nombre": x["nombre"], "ok": False, "msg": "Sin correo habilitado"})
            continue
        try:
            await mailer.send_email(x["email"], x["asunto"], x["html"])
        except Exception as e:   # noqa: BLE001 — un correo que falla no detiene a los demás
            res.append({"payment_id": x["payment_id"], "nombre": x["nombre"], "email": x["email"], "ok": False, "msg": str(e)})
            continue
        pid = ObjectId(x["payment_id"])
        numeros = [c["numero"] for c in x["cuotas"]]
        pdb.payments_col.update_one({"_id": pid}, {"$set": {"cuotas.$[el].avisado_el": hoy}},
                                    array_filters=[{"el.numero": {"$in": numeros}}])
        pdb.payments_col.update_one({"_id": pid}, {"$push": {"recordatorios": {
            "fecha": hoy, "usuario": usuario, "email": x["email"], "cuotas": numeros, "asunto": x["asunto"]}}})
        res.append({"payment_id": x["payment_id"], "nombre": x["nombre"], "email": x["email"], "ok": True})
    return res
