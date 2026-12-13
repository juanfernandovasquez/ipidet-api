"""Pasa «Reembolsar a» (texto libre) a un vínculo con Proveedores (decisión del usuario, 2026-12-13). Idempotente.

Por cada nombre distinto (sin tildes ni mayúsculas) busca un proveedor con ese nombre o crea uno de tipo «persona»
(con el CCI que se había escrito en sus egresos, si había uno solo). Cada egreso queda con `reembolsar_a_id`; el texto
anterior queda en su historial y se borran `reembolsar_a` y `cci_tercero`.

    python migrate_reembolsos_proveedores.py --probar
    python migrate_reembolsos_proveedores.py
"""
import re
import sys
import unicodedata
from datetime import datetime, timezone

from config.mongo_client import db


def clave(nombre: str) -> str:
    t = unicodedata.normalize("NFKD", nombre or "").encode("ascii", "ignore").decode()
    return " ".join(t.lower().split())


def main(probar: bool) -> None:
    egresos = list(db.egresos.find({"reembolsar_a": {"$nin": ["", None]}}, {"numero": 1, "reembolsar_a": 1, "cci_tercero": 1}))
    grupos: dict = {}
    for e in egresos:
        grupos.setdefault(clave(e["reembolsar_a"]), []).append(e)
    provs = {clave(p["nombre"]): p for p in db.proveedores.find({}, {"nombre": 1, "tipo": 1})}
    for k, lista in sorted(grupos.items()):
        nombre = max((e["reembolsar_a"].strip() for e in lista), key=len)
        ccis = {re.sub(r"\D", "", e.get("cci_tercero") or "") for e in lista} - {""}
        p = provs.get(k)
        accion = f"ya está en Proveedores («{p['nombre']}»)" if p else "se registra como proveedor (persona)" + (f" con CCI ****{next(iter(ccis))[-4:]}" if len(ccis) == 1 else "")
        print(f"{nombre}: {len(lista)} egreso(s) — {accion}" + (f" · {len(ccis)} CCI distintos: revisar a mano" if len(ccis) > 1 else ""))
        if probar:
            continue
        if not p:
            ahora = datetime.now(timezone.utc)
            doc = {"nombre": nombre, "ruc": "", "tipo": "persona", "banco": "", "cuenta": "", "cci": next(iter(ccis)) if len(ccis) == 1 else "",
                   "email": "", "notas": "Creado al ligar «Reembolsar a» con Proveedores.", "created_at": ahora, "updated_at": ahora}
            doc["_id"] = db.proveedores.insert_one(doc).inserted_id
            p = doc
        elif p.get("tipo") != "persona":
            db.proveedores.update_one({"_id": p["_id"], "tipo": {"$exists": False}}, {"$set": {"tipo": "persona"}})
        for e in lista:
            db.egresos.update_one({"_id": e["_id"]}, {
                "$set": {"reembolsar_a_id": str(p["_id"])}, "$unset": {"reembolsar_a": "", "cci_tercero": ""},
                "$push": {"historial": {"fecha": datetime.now(timezone.utc), "accion": "reembolso ligado a Proveedores",
                                        "usuario": "migración", "detalle": f"Antes: «{e['reembolsar_a']}»"}}})
    sueltos = db.egresos.count_documents({"cci_tercero": {"$nin": ["", None]}, "reembolsar_a_id": {"$exists": False}})
    if sueltos:
        print(f"Aviso: {sueltos} egreso(s) con CCI de tercero sin persona: revisar a mano.")
    print("(prueba: no se escribió nada)" if probar else "Listo.")


if __name__ == "__main__":
    main("--probar" in sys.argv)
