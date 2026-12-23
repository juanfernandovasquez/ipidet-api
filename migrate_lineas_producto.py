"""Pone `producto_id` a las líneas de comprobantes que saldan un pago y no lo tenían (idempotente).

El producto sale del pago que la línea salda (`payments.producto_id`, FK: R8). Es un vínculo interno: no cambia
número, montos, código SUNAT ni nada de lo que vio SUNAT. Lo nuevo ya lo trae solo (`db.completar_lineas`).

    python migrate_lineas_producto.py --probar   # solo cuenta
    python migrate_lineas_producto.py
"""
import sys

from bson import ObjectId

from webapp import db as pdb


def main(probar: bool) -> None:
    q = {"items": {"$elemMatch": {"producto_id": {"$in": [None, ""]}, "payment_id": {"$nin": [None, ""]}}}}
    docs = list(pdb.comprobantes_col.find(q, {"items": 1}))
    pids = {it["payment_id"] for d in docs for it in d["items"]
            if not it.get("producto_id") and ObjectId.is_valid(str(it.get("payment_id") or ""))}
    prod = {str(p["_id"]): str(p.get("producto_id") or "") for p in pdb.payments_col.find(
        {"_id": {"$in": [ObjectId(x) for x in pids]}}, {"producto_id": 1})}
    lineas = comps = 0
    for d in docs:
        cambio = False
        for it in d["items"]:
            pid = prod.get(str(it.get("payment_id") or ""))
            if not it.get("producto_id") and pid:
                it["producto_id"], cambio, lineas = pid, True, lineas + 1
        if cambio:
            comps += 1
            if not probar:
                pdb.comprobantes_col.update_one({"_id": d["_id"]}, {"$set": {"items": d["items"]}})
    print(f"Líneas {'por completar' if probar else 'completadas'} con su producto: {lineas} (en {comps} comprobantes)")


if __name__ == "__main__":
    main("--probar" in sys.argv)
