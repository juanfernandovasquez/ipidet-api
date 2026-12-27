"""Rebotes de lo que sale por Brevo (Comunicaciones, comprobantes, avisos). El servidor se los pregunta a la API de Brevo
una vez al día con la misma clave con que envía: no depende de configurar un webhook (pedido del usuario, 2026-12-27).

- Dirección que no existe (rebote definitivo o dirección inválida) → «rebotado», igual que con Gmail (db.registrar_rebote).
- Buzón lleno, rechazo temporal o bloqueo por spam → solo se anota: ni se inhabilita ni cambia el principal.
- Cada rebote se aplica una sola vez (`brevo_rebotes`): lo que el equipo restaura no se vuelve a marcar al día siguiente.
"""
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
from pymongo.errors import DuplicateKeyError

from config.mongo_client import db
from config.settings import BREVO_API_KEY
from webapp import db as pdb

logger = logging.getLogger("brevo_rebotes")

vistos_col = db["brevo_rebotes"]      # _id = llave de cada rebote ya aplicado
_MARCA = "brevo_rebotes_revision"
_DIAS_MAX = 90                        # lo más atrás que Brevo permite consultar
_PAGINA_EVENTOS, _PAGINA_BLOQUEADOS = 500, 100
_EVENTOS = {"hardBounces": "hard", "invalid": "hard", "softBounces": "soft"}
# Rechazo por el contenido o la reputación del envío: no dice nada de si la dirección existe.
_POR_SPAM = re.compile(r"spam|blacklist|blocklist|block list|reputation|policy|dmarc|\bspf\b|rate.?limit", re.I)


def _get(ruta: str, **params) -> dict:
    for intento in range(4):
        r = httpx.get("https://api.brevo.com/v3" + ruta, params=params, timeout=30,
                      headers={"api-key": BREVO_API_KEY, "accept": "application/json"})
        if r.status_code != 429:
            break
        time.sleep(2 * (intento + 1))
    if r.status_code >= 400:
        try:
            codigo = r.json().get("code")
        except ValueError:
            codigo = ""
        if codigo == "document_not_found":       # así responde Brevo cuando no hay nada
            return {}
        raise RuntimeError(f"Brevo respondió {r.status_code}")
    return r.json() if r.content else {}


def _paginas(ruta: str, clave: str, tamano: int, **params):
    desde = 0
    while True:
        filas = _get(ruta, limit=tamano, offset=desde, **params).get(clave) or []
        yield from filas
        if len(filas) < tamano:
            return
        desde += tamano


def _leer(dias: int) -> list[dict]:
    """Todo lo que Brevo sabe de esos días, sin escribir nada: [{llave, email, tipo, motivo}]."""
    res, motivos = [], {}
    for evento, tipo in _EVENTOS.items():
        for e in _paginas("/smtp/statistics/events", "events", _PAGINA_EVENTOS, event=evento, days=dias):
            email, motivo = (e.get("email") or "").strip().lower(), (e.get("reason") or "").strip()
            if not email:
                continue
            t = "soft" if tipo == "hard" and _POR_SPAM.search(motivo) else tipo
            if tipo == "hard":
                motivos[email] = (t, motivo)
            res.append({"llave": f"{evento}|{email}|{e.get('messageId') or e.get('date')}", "email": email, "tipo": t,
                        "motivo": motivo})
    for c in _paginas("/smtp/blockedContacts", "contacts", _PAGINA_BLOQUEADOS):
        email = (c.get("email") or "").strip().lower()
        if not email or (c.get("reason") or {}).get("code") != "hardBounce":     # quien se dio de baja no es un rebote
            continue
        if email in motivos:      # es el mismo rebote, ya leído con su motivo
            continue
        res.append({"llave": f"bloqueado|{email}|{c.get('blockedAt')}", "email": email, "tipo": "hard", "bloqueado": True,
                    "motivo": "Brevo dejó de enviarle: la dirección rebotó"})
    return res


def _aplicar(rebotes: list[dict]) -> dict:
    llaves = [r["llave"] for r in rebotes]
    ya = {d["_id"] for d in vistos_col.find({"_id": {"$in": llaves}}, {"_id": 1})}
    # Un bloqueo es la consecuencia de un rebote: si ese rebote ya se aplicó, no es uno nuevo.
    con_hard = {d["email"] for d in vistos_col.find({"tipo": "hard", "email": {"$in": [r["email"] for r in rebotes]}}, {"email": 1})}
    nuevos: dict[str, dict] = {}
    marcar = []
    for r in rebotes:
        if r["llave"] in ya:
            continue
        marcar.append({"_id": r["llave"], "email": r["email"], "tipo": r["tipo"], "visto": datetime.now(timezone.utc)})
        if r.get("bloqueado") and r["email"] in con_hard:
            continue
        if r["email"] not in nuevos or (r["tipo"] == "hard" and nuevos[r["email"]]["tipo"] == "soft"):
            nuevos[r["email"]] = r
    res = {"inhabilitados": [], "anotados": []}
    for email, r in nuevos.items():
        # Lo que ya está inhabilitado (por Gmail o a mano) se queda como está.
        if not pdb.email_en_uso(email):
            continue
        hecho = pdb.registrar_rebote(email, r["tipo"], r["motivo"], origen="brevo", cambiar_principal=r["tipo"] == "hard")
        if r["tipo"] == "hard":
            pdb.marcar_rebote_campana(email)
        if hecho["socios"] or hecho["publico"]:
            res["inhabilitados" if r["tipo"] == "hard" else "anotados"].append(email)
    for d in marcar:
        vistos_col.replace_one({"_id": d["_id"]}, d, upsert=True)
    return res


def ultima_revision() -> dict:
    return db.config.find_one({"_id": _MARCA}) or {}


def revisar() -> dict:
    """Pregunta a Brevo y aplica lo nuevo. Si algo falla al leer, no cambia nada y se reintenta después."""
    if not BREVO_API_KEY:
        return {"error": "Falta la clave de Brevo (BREVO_API_KEY)."}
    ahora = datetime.now(timezone.utc)
    marca = ultima_revision()
    try:
        cuenta = _get("/account").get("companyName") or ""
        ultima = marca.get("fecha")
        if ultima and marca.get("cuenta") == cuenta:
            dias = min(_DIAS_MAX, (ahora - ultima.replace(tzinfo=ultima.tzinfo or timezone.utc)).days + 4)
        else:                       # primera vez, u otra cuenta de Brevo
            dias = _DIAS_MAX
        rebotes = _leer(dias)
        hecho = _aplicar(rebotes)
    except Exception as e:  # noqa: BLE001
        logger.exception("No se pudieron revisar los rebotes de Brevo")
        error = str(e) if isinstance(e, RuntimeError) else "No se pudo consultar a Brevo"
        db.config.update_one({"_id": _MARCA}, {"$set": {"error": error, "intento": ahora}}, upsert=True)
        return {"error": error + ". No se cambió nada más; se reintenta solo."}
    res = {"cuenta": cuenta, "encontrados": len({r["email"] for r in rebotes}),
           "inhabilitados": len(hecho["inhabilitados"]), "anotados": len(hecho["anotados"])}
    db.config.update_one({"_id": _MARCA}, {"$set": {**res, "fecha": ahora, "intento": ahora, "error": ""}}, upsert=True)
    return res


def revisar_si_toca(horas: int = 24) -> dict | None:
    """Una vez al día y solo en el servidor: una computadora local comparte la base, pero puede tener otra cuenta de Brevo."""
    if not (BREVO_API_KEY and os.getenv("RENDER_EXTERNAL_URL")):
        return None
    ahora = datetime.now(timezone.utc)
    vencida = [{"fecha": {"$lt": ahora - timedelta(hours=horas)}}, {"fecha": {"$exists": False}}]
    libre = [{"intento": {"$lt": ahora - timedelta(hours=1)}}, {"intento": {"$exists": False}}]
    try:                            # se reserva de forma atómica: dos procesos no revisan a la vez
        db.config.find_one_and_update({"_id": _MARCA, "$and": [{"$or": vencida}, {"$or": libre}]},
                                      {"$set": {"intento": ahora}}, upsert=True)
    except DuplicateKeyError:       # ya se revisó hoy o lo está haciendo otro proceso
        return None
    return revisar()
