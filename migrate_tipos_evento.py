"""
migrate_tipos_evento.py — Pone el «Tipo de evento» a los eventos que aún no lo tienen.

Antes la página web adivinaba el tipo por el título en cada visita. Ahora el tipo se elige en la ficha
del evento (catálogo «tipos_evento» de /configuracion). Este script hace esa lectura del título UNA vez,
solo para los eventos sin tipo, y nunca pisa uno elegido a mano. Idempotente.

  python migrate_tipos_evento.py --probar   # solo cuenta y muestra
  python migrate_tipos_evento.py            # aplica
"""
import sys

from config import catalogos
from config.mongo_client import db

PROBAR = "--probar" in sys.argv


def tipo_por_titulo(titulo: str) -> str:
    s = (titulo or "").strip().lower()
    if s.startswith("conversatorio"):
        return "Conversatorio"
    if s.startswith(("presentación", "presentacion")):
        return "Presentación"
    if "foro" in s:
        return "Foro"
    return ""


def main() -> None:
    validos = set(catalogos.get_catalogo("tipos_evento"))
    cuenta: dict[str, int] = {}
    for ev in db.eventos_ipidet.find({"tipo_evento": {"$exists": False}}, {"titulo": 1}):
        t = tipo_por_titulo(ev.get("titulo", ""))
        if t and t not in validos:
            t = ""
        cuenta[t or "(sin tipo)"] = cuenta.get(t or "(sin tipo)", 0) + 1
        if not PROBAR:
            db.eventos_ipidet.update_one({"_id": ev["_id"], "tipo_evento": {"$exists": False}},
                                         {"$set": {"tipo_evento": t}})
    print(("Se pondría" if PROBAR else "Se puso") + " el tipo a:", cuenta or "ningún evento (ya todos tienen tipo)")


if __name__ == "__main__":
    main()
