"""
Estado de los servicios de los que depende la plataforma (Salud → Servicios): servidor, base de datos, correo, SUNAT,
dominio, certificados, pagos con tarjeta y tareas automáticas.

Solo lee. Nunca envía un correo, emite un comprobante ni cobra para «probar»: lo que no se puede saber sin eso sale de lo que
ya quedó guardado. Una revisión que falla no tumba a las demás. Ninguna muestra claves ni datos de personas.
"""
import base64
import json
import logging
import os
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx

from config import catalogos, settings
from config.mongo_client import db
from webapp import tiempos

log = logging.getLogger(__name__)
_ARRANQUE = time.time()
_TTL, _ESPERA = 300, 12          # segundos que vale lo revisado · lo más que se espera a un servicio
_MB = 1024 * 1024
TOPE_MONGO_MB = 512              # Atlas gratuito (M0)
TOPE_CONSULTAS = 1000            # RUC y DNI al mes, plan gratuito de APISPERU
TOPE_BREVO_DIA = 300             # plan gratuito
HORAS_RENDER, TOPE_ANCHO_GB = 750, 5   # por mes, plan gratuito
_cache: dict = {}
_candado = threading.Lock()


# ── Utilidades ──

def _t(estado: str, resumen: str, medidas: list | None = None, nota: str = "", enlace: str = "") -> dict:
    """estado: ok | aviso | error | sin_datos. medidas: [(nombre, valor, porcentaje usado o None)]"""
    return {"estado": estado, "resumen": resumen, "medidas": medidas or [], "nota": nota, "enlace": enlace}


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _utc(f: datetime) -> datetime:
    return f if f.tzinfo else f.replace(tzinfo=timezone.utc)


def _dia(f: datetime) -> str:
    return (_utc(f) - timedelta(hours=5)).strftime("%d/%m/%Y")   # hora de Perú


def _hace(f: datetime | None) -> str:
    if not f:
        return "nunca"
    m = int((_ahora() - _utc(f)).total_seconds() // 60)
    return "hace un momento" if m < 2 else f"hace {m} min" if m < 120 else f"hace {m // 60} h" if m < 2880 else f"hace {m // 1440} días"


def _pct(usado: float, tope: float) -> int:
    return round(100 * usado / tope) if tope else 0


def _por_uso(pct: int) -> str:
    return "error" if pct >= 95 else "aviso" if pct >= 80 else "ok"


def _peor(*estados: str) -> str:
    return max(estados, key=["ok", "sin_datos", "aviso", "error"].index)


def _mes() -> datetime:
    """Primer instante del mes, en hora de Perú."""
    return (_ahora() - timedelta(hours=5)).replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=5)


# ── Hosting: Render ──

def _leer_numero(ruta: str) -> float | None:
    try:
        with open(ruta) as f:
            return float(f.read().strip())
    except (OSError, ValueError):   # «max» = sin límite; en Windows no existe
        return None


def _memoria() -> tuple[float, float] | None:
    """(MB usados, MB permitidos) del servidor; None si el sistema no lo dice."""
    usado = _leer_numero("/sys/fs/cgroup/memory.current") or _leer_numero("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    tope = _leer_numero("/sys/fs/cgroup/memory.max") or _leer_numero("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    try:
        with open("/proc/self/status") as f:   # lo que ocupa la plataforma, sin la caché de archivos del sistema
            usado = next(float(x.split()[1]) * 1024 for x in f if x.startswith("VmRSS"))
    except (OSError, StopIteration, ValueError):
        pass
    return (usado / _MB, (tope if tope and tope < 64 * 1024 * _MB else 512 * _MB) / _MB) if usado else None


def _render(ruta: str, **params):
    r = httpx.get("https://api.render.com/v1" + ruta, params=params, timeout=10,
                  headers={"Authorization": f"Bearer {os.getenv('RENDER_API_KEY', '')}", "Accept": "application/json"})
    if r.status_code == 401:
        raise PermissionError("Render no aceptó la clave (RENDER_API_KEY). Crea una nueva en Render → Account Settings → API Keys.")
    r.raise_for_status()
    return r.json()


def _hosting() -> dict:
    en_render = bool(os.getenv("RENDER"))
    mem = _memoria()
    medidas, estado = [], "ok"
    if mem:
        pct = _pct(*mem)
        estado = _por_uso(pct)
        medidas.append(("Memoria", f"{mem[0]:.0f} de {mem[1]:.0f} MB", pct))
    horas = (time.time() - _ARRANQUE) / 3600
    medidas.append(("Encendido desde", f"hace {horas:.0f} h" if horas >= 1 else f"hace {horas * 60:.0f} min", None))
    if os.getenv("RENDER_GIT_COMMIT"):
        medidas.append(("Versión publicada", os.environ["RENDER_GIT_COMMIT"][:7], None))
    enlace = "https://dashboard.render.com"
    if not os.getenv("RENDER_API_KEY"):
        return _t(estado, "En marcha" if en_render else "Corriendo en esta computadora", medidas,
                  "Para ver también el plan, las publicaciones y el ancho de banda falta la clave de Render (RENDER_API_KEY).", enlace)
    servicios = [s.get("service") or {} for s in _render("/services", limit=20)]
    propio = os.getenv("RENDER_SERVICE_ID")
    s = next((x for x in servicios if x.get("id") == propio), None) or next((x for x in servicios if x.get("type") == "web_service"), None)
    if not s:
        return _t("aviso", "La clave de Render no muestra ningún servicio", medidas, "", enlace)
    enlace = s.get("dashboardUrl") or enlace
    if s.get("suspended") == "suspended":
        return _t("error", "Render suspendió el servicio", medidas, "Revisa el panel de Render: suele ser por pasar el tope del plan.", enlace)
    plan = (s.get("serviceDetails") or {}).get("plan") or ""
    medidas.append(("Plan", "Gratuito" if plan == "free" else plan.capitalize() or "—", None))
    nota = ""
    deploys = [d.get("deploy") or {} for d in _render(f"/services/{s['id']}/deploys", limit=5)]
    if deploys:
        u = deploys[0]
        fecha = datetime.fromisoformat((u.get("finishedAt") or u.get("createdAt")).replace("Z", "+00:00")) if u.get("finishedAt") or u.get("createdAt") else None
        bien = u.get("status") == "live"
        en_curso = "in_progress" in (u.get("status") or "") or u.get("status") in ("created", "queued")
        medidas.append(("Última publicación", ("Correcta" if bien else "En curso" if en_curso else "Falló") + (f", {_hace(fecha)}" if fecha else ""), None))
        if not bien and not en_curso:
            estado, nota = "error", "La última publicación falló: sigue en línea la versión anterior."
    try:
        filas = _render("/metrics/bandwidth", resource=s["id"], startTime=_mes().strftime("%Y-%m-%dT%H:%M:%SZ"), endTime=_ahora().strftime("%Y-%m-%dT%H:%M:%SZ"))
        unidad = {"GB": 1, "MB": 1 / 1024, "bytes": 1 / 1024 ** 3}.get((filas[0].get("unit") or "GB") if filas else "GB")
        if filas and unidad:
            gb = sum(float(v.get("value") or 0) for f in filas for v in f.get("values") or []) * unidad
            pct = _pct(gb, TOPE_ANCHO_GB) if plan == "free" else None
            medidas.append(("Ancho de banda del mes", f"{gb:.2f} GB" + (f" de {TOPE_ANCHO_GB}" if pct is not None else ""), pct))
            estado = _peor(estado, _por_uso(pct or 0))
    except httpx.HTTPError as e:
        log.info("ancho de banda de Render: %s", e)
    return _t(estado, "En marcha", medidas, nota, enlace)


# ── Base de datos: MongoDB Atlas ──

def _velocidad() -> dict:
    """Lo que esperan las personas: cuánto tarda el servidor en armar cada pantalla desde que se encendió."""
    antes = time.perf_counter()
    db.command("ping")
    base = time.perf_counter() - antes
    seg = lambda s: f"{s:.1f} s".replace(".", ",") if s >= 1 else f"{s * 1000:.0f} ms"  # noqa: E731
    habitual, pausas = tiempos.habitual(), tiempos.pausas()
    medidas = [("Respuesta habitual", seg(habitual), None)] if habitual is not None else []
    medidas += [("Ida y vuelta a la base", seg(base), None),
                ("Pausas del servidor (24 h)", f"{len(pausas)}, la mayor de {seg(max(pausas))}" if pausas else "Ninguna", None)]
    medidas += [(ruta, f"{seg(s)} · {n} veces", None) for ruta, s, n in tiempos.mas_lentas(5) if s >= 0.5]
    lento = habitual is not None and habitual > 2
    return _t("aviso" if lento or len(pausas) > 20 else "ok", "Más lento de lo normal" if lento else "Responde bien", medidas,
              "Las pantallas de la lista son las que más tardan desde el último arranque." if len(medidas) > 3 else "")


def _mongo() -> dict:
    t0 = time.perf_counter()
    db.command("ping")
    ms = (time.perf_counter() - t0) * 1000
    st = db.command("dbStats")
    usado = (st.get("dataSize", 0) + st.get("indexSize", 0)) / _MB   # lo que Atlas cuenta para el tope gratuito
    pct = _pct(usado, TOPE_MONGO_MB)
    pesos = []
    for c in db.list_collection_names():
        try:
            f = next(db[c].aggregate([{"$collStats": {"storageStats": {}}}]))["storageStats"]
            pesos.append((c, f.get("size", 0) / _MB))
        except Exception:   # noqa: BLE001 — una vista o una colección recién borrada
            continue
    mayor = sorted(pesos, key=lambda x: -x[1])[:3]
    return _t(_peor(_por_uso(pct), "aviso" if ms > 1500 else "ok"), "Responde", [
        ("Espacio", f"{usado:.0f} de {TOPE_MONGO_MB} MB", pct), ("Tarda en responder", f"{ms:.0f} ms", None), ("Registros", f"{st.get('objects', 0):,}", None)],
        "Lo que más pesa: " + ", ".join(f"{_COLECCION.get(c, c)} ({p:.0f} MB)" for c, p in mayor) + "." if mayor and mayor[0][1] >= 1 else "",
        "https://cloud.mongodb.com")


_COLECCION = {"web_imagenes": "imágenes de la página web", "correos": "correos recibidos", "comprobantes": "comprobantes", "publico": "Público",
              "eventos_ipidet": "eventos", "correos_archivos": "archivos de correos", "comunicaciones": "envíos", "members_fotos": "fotos de socios"}


# ── Correo: Brevo, Gmail ──

def _brevo(ruta: str, **params) -> dict:
    r = httpx.get("https://api.brevo.com/v3" + ruta, params=params, timeout=10, headers={"api-key": settings.BREVO_API_KEY, "accept": "application/json"})
    if r.status_code == 401:
        raise PermissionError("Brevo no aceptó la clave o no reconoce la dirección de este servidor.")
    r.raise_for_status()
    return r.json()


def cupo_de_brevo() -> dict:
    """{restantes, diario} de hoy, o {} si no se puede saber. Lo usa Comunicaciones antes de enviar."""
    if not settings.BREVO_API_KEY:
        return {}
    with _candado:
        hit = _cache.get("cupo")
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    try:
        plan = next((p for p in _brevo("/account").get("plan") or [] if p.get("type") != "sms" and p.get("creditsType") == "sendLimit"), None)
        res = {"restantes": int(plan.get("credits") or 0), "diario": TOPE_BREVO_DIA if plan.get("type") == "free" else None, "gratis": plan.get("type") == "free"} if plan else {}
    except Exception as e:   # noqa: BLE001 — sin el dato, se envía igual que antes
        log.info("cupo de Brevo: %s", e)
        return {}
    with _candado:
        _cache["cupo"] = (time.time(), res)
    return res


def _correo_masivo() -> dict:
    if not settings.BREVO_API_KEY:
        return _t("error", "Falta la clave de Brevo", nota="Sin ella no salen los correos de la plataforma (BREVO_API_KEY en Render).")
    r = _brevo("/smtp/statistics/aggregatedReport", days=30)
    cupo = cupo_de_brevo()
    pedidos, entregados = int(r.get("requests") or 0), int(r.get("delivered") or 0)
    malos = int(r.get("hardBounces") or 0) + int(r.get("invalid") or 0) + int(r.get("blocked") or 0)
    medidas, estado = [], "ok"
    if cupo:
        usados = (cupo["diario"] - cupo["restantes"]) if cupo.get("diario") else None
        medidas.append(("Quedan hoy", f"{cupo['restantes']:,}" + (f" de {cupo['diario']}" if cupo.get("diario") else ""), _pct(max(usados, 0), cupo["diario"]) if usados is not None else None))
        estado = "aviso" if cupo["restantes"] < 30 else "ok"
    medidas += [("Enviados en 30 días", f"{pedidos:,}", None), ("Llegaron", f"{_pct(entregados, pedidos)} %" if pedidos else "—", None),
                ("No llegaron", f"{malos:,}", None), ("Marcados como spam", f"{int(r.get('spamReports') or 0):,}", None)]
    nota = "Queda poco o nada del cupo de hoy: un envío grande conviene repartirlo en varios días." if estado == "aviso" else ""
    if pedidos >= 50 and malos / pedidos > 0.05:
        estado, nota = _peor(estado, "aviso"), "Rebotan más del 5 %: revisa Comunicaciones → Correos que rebotan."
    if int(r.get("spamReports") or 0) > max(3, pedidos * 0.003):
        estado, nota = _peor(estado, "aviso"), "Hay más quejas de spam de lo normal: escribe solo a quien lo espera."
    return _t(estado, "Enviando", medidas, nota, "https://app.brevo.com")


def _buzones() -> dict:
    cfg = catalogos.get_agente_config()
    estado_agente = db.config.find_one({"_id": "agente_correo_estado"}) or {}
    cuentas = list(db.config.find({"_id": {"$regex": "^agente_correo_cuenta:"}}))
    ultima = estado_agente.get("ultima_revision")
    if not cfg.get("activo"):
        return _t("sin_datos", "El agente de correos está apagado", nota="Se enciende en Cola de emails → Configuración.", enlace="/inbox/configuracion")
    errores = [c for c in cuentas if c.get("ultimo_error")]
    medidas = [("Última lectura", _hace(ultima) if isinstance(ultima, datetime) else "—", None), ("Buzones conectados", str(len(cuentas) - len(errores)), None)]
    tarde = isinstance(ultima, datetime) and _ahora() - _utc(ultima) > timedelta(minutes=3 * int(cfg.get("intervalo_min") or 20) + 15)
    if errores:
        return _t("error", "Un buzón no se pudo leer", medidas, "Suele ser la contraseña de aplicación de Gmail, que venció o se cambió.", "/inbox/configuracion")
    return _t("aviso" if tarde else "ok", "Hace rato que no lee los buzones" if tarde else "Leyendo los buzones", medidas, "", "/inbox/configuracion")


# ── SUNAT ──

def _vence_token(token: str) -> datetime | None:
    """Vencimiento escrito dentro del propio token (JWT): se lee aquí, sin llamar a nadie."""
    try:
        cuerpo = token.split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(cuerpo + "=" * (-len(cuerpo) % 4))).get("exp")
        return datetime.fromtimestamp(int(exp), timezone.utc) if exp else None
    except (IndexError, ValueError, TypeError, AttributeError):
        return None


def _sunat() -> dict:
    if not settings.APISPERU_TOKEN:
        return _t("error", "Falta la clave de APISPERU", nota="Sin ella no se emite desde la plataforma (APISPERU_TOKEN en Render).")
    mes = (_ahora() - timedelta(hours=5)).strftime("%Y-%m")
    emitidos = db.comprobantes.count_documents({"sunat_estado": "emitido", "fecha_emision": {"$regex": f"^{mes}"}})
    atascados = db.comprobantes.count_documents({"sunat_estado": {"$in": ["error", "por_verificar", "enviando"]}, "estado": {"$ne": "anulado"}})
    medidas, estado, nota = [("Emitidos este mes", str(emitidos), None), ("Por resolver", str(atascados), None)], "aviso" if atascados else "ok", ""
    if atascados:
        nota = "Hay comprobantes que SUNAT no confirmó. Están en Comprobantes, filtro SUNAT."
    vence = _vence_token(settings.APISPERU_TOKEN)
    if vence:
        faltan = (vence - _ahora()).days
        medidas.append(("La clave vence", _dia(vence) if faltan < 3650 else "No vence", None))
        if faltan < 30:
            estado, nota = "error" if faltan < 0 else "aviso", "La clave de APISPERU ya venció." if faltan < 0 else f"La clave de APISPERU vence en {faltan} días: renuévala antes."
    return _t(estado, "Emisión de comprobantes", medidas, nota, "/comprobantes")


def _consultas() -> dict:
    if not settings.APISPERU_DNIRUC_TOKEN:
        return _t("sin_datos", "La consulta de RUC y DNI no está activada", nota="Falta APISPERU_DNIRUC_TOKEN en Render.")
    uso = (db.config.find_one({"_id": "consultas_documento_uso"}) or {})
    mes = (_ahora() - timedelta(hours=5)).strftime("%Y-%m")
    n = int((uso.get("meses") or {}).get(mes) or 0)
    desde = uso.get("desde")
    pct = _pct(n, TOPE_CONSULTAS)
    vence = _vence_token(settings.APISPERU_DNIRUC_TOKEN)
    medidas = [("Consultas del mes", f"{n} de {TOPE_CONSULTAS}", pct)] + ([("La clave vence", _dia(vence), None)] if vence else [])
    estado, nota = _por_uso(pct), ""
    if isinstance(desde, datetime) and desde.strftime("%Y-%m") == mes:
        nota = f"Se cuentan desde el {_dia(desde)}."
    elif not desde:
        nota = "Se empieza a contar con la próxima consulta."
    if vence and (vence - _ahora()).days < 30:
        estado, nota = "aviso", "La clave está por vencer: renuévala en APISPERU."
    return _t(estado, "Nombres por RUC y DNI", medidas, nota)


# ── Dominio y página web ──

def dominio() -> str:
    web = (catalogos.get_organizacion().get("web") or "").strip().lower()
    host = web.split("://")[-1].split("/")[0].split(":")[0].removeprefix("www.")
    return host if "." in host else ""


def _dominio() -> dict:
    d = dominio()
    if not d:
        return _t("sin_datos", "Sin dominio en IPIDET y consejo", enlace="/organizacion")
    r = httpx.get(f"https://rdap.org/domain/{d}", timeout=15, follow_redirects=True, headers={"Accept": "application/rdap+json"})
    r.raise_for_status()
    j = r.json()
    vence = next((datetime.fromisoformat(e["eventDate"].replace("Z", "+00:00")) for e in j.get("events") or []
                  if e.get("eventAction") == "expiration" and e.get("eventDate")), None)
    registrador = next((next((x[3] for x in (e.get("vcardArray") or [0, []])[1] if x[0] == "fn"), "") for e in j.get("entities") or []
                        if "registrar" in (e.get("roles") or [])), "")
    dns = sorted({(n.get("ldhName") or "").lower() for n in j.get("nameservers") or []} - {""})
    medidas = ([("Vence", _dia(vence), None)] if vence else []) + ([("Comprado en", registrador, None)] if registrador else []) + ([("Administra las direcciones", dns[0], None)] if dns else [])
    if not vence:
        return _t("sin_datos", d, medidas, "El registro no dice cuándo vence.")
    faltan = (vence - _ahora()).days
    return _t("error" if faltan < 15 else "aviso" if faltan < 60 else "ok", d, medidas,
              f"Vence en {faltan} días. Renuévalo: sin él dejan de funcionar la página web y los correos de IPIDET." if faltan < 60 else "")


def _certificado(host: str) -> datetime:
    with socket.create_connection((host, 443), timeout=8) as s, ssl.create_default_context().wrap_socket(s, server_hostname=host) as t:
        return datetime.fromtimestamp(ssl.cert_time_to_seconds(t.getpeercert()["notAfter"]), timezone.utc)


def _sitio(host: str, que: str) -> dict:
    if not host:
        return _t("sin_datos", "Sin dirección configurada")
    vence = _certificado(host)
    t0 = time.perf_counter()
    r = httpx.get(f"https://{host}/", timeout=10, follow_redirects=True)
    seg = time.perf_counter() - t0
    faltan = (vence - _ahora()).days
    medidas = [("Tarda en abrir", f"{seg:.1f} s", None), ("Certificado vence", _dia(vence), None)]
    if r.status_code >= 500:
        return _t("error", f"{host} responde con error", medidas, "", f"https://{host}")
    estado = "error" if faltan < 7 else "aviso" if faltan < 20 or seg > 6 else "ok"
    return _t(estado, que, medidas, "El certificado se renueva solo; si no cambia en unos días, revísalo en el hosting." if faltan < 20 else "", f"https://{host}")


def _pagina_web() -> dict:
    return _sitio(dominio(), "Página web en línea")


def _archivo() -> dict:
    return _sitio(settings.WC_STORE_URL.split("://")[-1].split("/")[0], "Documentos antiguos en línea")


# ── Cobros, reuniones, avisos y archivos ──

def _niubiz() -> dict:
    from webapp.sitio import niubiz
    if not niubiz.configurado():
        return _t("sin_datos", "El pago con tarjeta no está activado")
    u = db.web_ordenes.find_one({"pasarela.transaccion": {"$nin": [None, ""]}}, {"confirmada_at": 1, "updated_at": 1, "created_at": 1}, sort=[("_id", -1)]) or {}
    n = db.web_ordenes.count_documents({"pasarela.transaccion": {"$nin": [None, ""]}, "created_at": {"$gte": _mes().replace(tzinfo=None)}})
    f = u.get("confirmada_at") or u.get("updated_at") or u.get("created_at")
    real = niubiz.ambiente() == "produccion"
    return _t("ok" if real else "aviso", "Cobrando con tarjeta" if real else "En modo de prueba: no cobra de verdad",
              [("Último pago aprobado", _hace(f) if isinstance(f, datetime) else "—", None), ("Pagos del mes", str(n), None)], "", "/sitio/pagos")


def _zoom() -> dict:
    if not (os.getenv("ZOOM_ACCOUNT_ID") and os.getenv("ZOOM_CLIENT_ID") and os.getenv("ZOOM_CLIENT_SECRET")):
        return _t("sin_datos", "Zoom no está conectado")
    from webapp import zoom_client
    zoom_client._get_token()
    u = db.eventos_ipidet.find_one({"zoom_synced_at": {"$ne": None}}, {"zoom_synced_at": 1}, sort=[("zoom_synced_at", -1)]) or {}
    f = u.get("zoom_synced_at")
    return _t("ok", "Conectado", [("Última lista de asistentes", _hace(f) if isinstance(f, datetime) else str(f or "—")[:10], None)], "", "/eventos")


def _telegram() -> dict:
    from webapp import agente_correo
    e = agente_correo.estado_webhook()
    if not e.get("configurado"):
        return _t("aviso" if os.getenv("RENDER") else "sin_datos", "Los botones de Telegram no están conectados", nota="Se conectan en Cola de emails → Configuración.", enlace="/inbox/configuracion")
    return _t("ok", "Conectado", [("Mensajes en espera", str(e.get("pendientes") or 0), None)], "", "/inbox/configuracion")


def _drive() -> dict:
    from webapp import drive
    if not drive.disponible():
        return _t("sin_datos", "Google Drive no está conectado", nota="Sin él, el documento de un egreso se pega como enlace.")
    uso = drive._servicio().about().get(fields="storageQuota").execute().get("storageQuota") or {}
    usado, tope = int(uso.get("usage") or 0) / 1024 ** 3, int(uso.get("limit") or 0) / 1024 ** 3
    pct = _pct(usado, tope) if tope else None
    return _t(_por_uso(pct or 0), "Conectado", [("Espacio", f"{usado:.1f} GB" + (f" de {tope:.0f}" if tope else ""), pct)], "", "https://drive.google.com")


def _ia() -> dict:
    from webapp import agente_db
    if not settings.ANTHROPIC_API_KEY:
        return _t("error", "Falta la clave de Claude", nota="Sin ella no hay borradores de correo (ANTHROPIC_API_KEY en Render).")
    uso = agente_db.resumen_uso(30)
    saldo = db.correos.find_one({"estado": "error", "error": {"$regex": "credit|saldo|billing", "$options": "i"}}, {"_id": 1})
    return _t("error" if saldo else "ok", "Sin saldo en la cuenta de Claude" if saldo else "Respondiendo",
              [("Gasto en 30 días", f"US$ {uso['costo_usd']:.2f}", None), ("Correos leídos", str(uso["analizados"]), None)],
              "Recarga saldo para que vuelva a preparar borradores." if saldo else "", "https://platform.claude.com")


def _tareas() -> dict:
    ahora = _ahora()
    atascados = db.comunicaciones_programadas.count_documents({"estado": "enviando", "fecha_envio": {"$lt": (ahora - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")}})
    tarde = db.comunicaciones_programadas.count_documents({"estado": "pendiente", "fecha_envio": {"$lt": (ahora - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S")}})
    pendientes = db.comunicaciones_programadas.count_documents({"estado": "pendiente"})
    rebotes = (db.config.find_one({"_id": "brevo_rebotes_revision"}) or {}).get("fecha")
    medidas = [("Envíos programados", str(pendientes), None)]
    if isinstance(rebotes, datetime):
        medidas.append(("Revisión de rebotes", _hace(rebotes), None))
    if atascados or tarde:
        return _t("error", "Un envío programado no terminó", medidas, "Mira en Comunicaciones → Enviados a quiénes les llegó antes de repetirlo.", "/comunicaciones/enviados")
    viejo = isinstance(rebotes, datetime) and ahora - _utc(rebotes) > timedelta(days=3)
    return _t("aviso" if viejo else "ok", "Al día" if not viejo else "La revisión de rebotes no corre hace días", medidas, "", "/comunicaciones/enviados")


REVISIONES = [
    ("Lo esencial", [("hosting", "Servidor (Render)", _hosting), ("velocidad", "Velocidad", _velocidad), ("mongo", "Base de datos (MongoDB)", _mongo), ("web", "Página web", _pagina_web), ("dominio", "Dominio", _dominio)]),
    ("Correo", [("brevo", "Envíos (Brevo)", _correo_masivo), ("gmail", "Buzones (Gmail)", _buzones), ("ia", "Borradores (Claude)", _ia), ("telegram", "Telegram", _telegram)]),
    ("Facturación y pagos", [("sunat", "SUNAT (APISPERU)", _sunat), ("consultas", "RUC y DNI (APISPERU)", _consultas), ("niubiz", "Tarjetas (Niubiz)", _niubiz)]),
    ("Otros", [("zoom", "Zoom", _zoom), ("drive", "Google Drive", _drive), ("tareas", "Tareas automáticas", _tareas), ("archivo", "Archivo de WordPress", _archivo)]),
]


def _segura(clave: str, nombre: str, fn) -> dict:
    try:
        r = fn()
    except PermissionError as e:
        r = _t("error", str(e))
    except (httpx.TimeoutException, TimeoutError):
        r = _t("aviso", "Tardó demasiado en responder")
    except Exception as e:   # noqa: BLE001 — una revisión que falla no tumba a las demás; el detalle va al registro, no a la pantalla
        log.warning("servicio %s: %s: %s", clave, type(e).__name__, str(e)[:200])
        r = _t("aviso", "No se pudo revisar", nota="Puede ser algo pasajero. Vuelve a revisar en unos minutos.")
    return {"clave": clave, "nombre": nombre, **r}


def revisar(otra_vez: bool = False) -> dict:
    """{grupos: [(título, [tarjetas])], fecha, conteo}. Se recuerda 5 minutos."""
    with _candado:
        hit = _cache.get("todo")
    if hit and time.time() - hit[0] < (30 if otra_vez else _TTL):
        return hit[1]
    planas = [r for _, filas in REVISIONES for r in filas]
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="salud")
    futuros = {c: pool.submit(_segura, c, n, f) for c, n, f in planas}
    limite, listas = time.time() + 2 * _ESPERA, {}
    for c, n, _ in planas:
        try:
            listas[c] = futuros[c].result(timeout=max(0.1, limite - time.time()))
        except Exception:   # noqa: BLE001 — se agotó la espera
            listas[c] = {"clave": c, "nombre": n, **_t("aviso", "Tardó demasiado en responder")}
    pool.shutdown(wait=False, cancel_futures=True)
    conteo = {e: sum(1 for t in listas.values() if t["estado"] == e) for e in ("ok", "aviso", "error", "sin_datos")}
    res = {"grupos": [(g, [listas[c] for c, _, _ in filas]) for g, filas in REVISIONES], "fecha": _ahora(), "conteo": conteo}
    with _candado:
        _cache["todo"] = (time.time(), res)
    return res
