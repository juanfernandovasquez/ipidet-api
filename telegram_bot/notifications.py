"""Telegram del administrador: enviar un mensaje (_send) y leer mensajes por polling en local (get_updates).
Los avisos del agente de correos viven en webapp/agente_correo.py."""
import requests
from config.settings import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"


def _send(text: str, reply_markup: dict = None) -> dict | None:
    import json
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
    }
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    try:
        r = requests.post(f"{_BASE}/sendMessage", data=payload, timeout=10)
        result = r.json()
        if result.get("ok"):
            return result
        # Markdown falló — reintentar sin formato para no perder la notificación
        print(f"  [TG] Markdown error: {result.get('description')} — reintentando sin formato")
        payload.pop("parse_mode")
        # Limpiar símbolos de markdown del texto para que se lea bien en plain text
        plain = text.replace("*", "").replace("_", "").replace("`", "").replace("[", "").replace("]", "")
        payload["text"] = plain
        r2 = requests.post(f"{_BASE}/sendMessage", data=payload, timeout=10)
        result2 = r2.json()
        if not result2.get("ok"):
            print(f"  [TG] Error al enviar incluso sin formato: {result2.get('description')}")
        return result2
    except Exception as e:
        print(f"  [TG] Error de conexión: {e}")
        return None


def get_updates() -> list:
    from knowledge_base.db import get_telegram_offset, save_telegram_offset
    last_id = get_telegram_offset()
    params = {"timeout": 0, "allowed_updates": ["callback_query", "message"]}
    if last_id is not None:
        params["offset"] = last_id + 1
    try:
        r = requests.get(f"{_BASE}/getUpdates", params=params, timeout=15)
        data = r.json()
        updates = data.get("result", [])
        if updates:
            save_telegram_offset(updates[-1]["update_id"])
        return updates
    except Exception as e:
        print(f"Telegram polling error: {e}")
        return []
