"""Pone a cada comprobante sin método de pago el de los pagos que salda, solo por FK (`payment_id`; una cuota o un
parcial por su número). Nada por nombre ni monto: lo que no tiene pagos ligados con método queda igual.
Idempotente. Uso: python migrate_medio_comprobantes.py [--probar]"""
import sys

from webapp import db as pdb


def main(probar: bool) -> None:
    docs = list(pdb.comprobantes_col.find(
        {"tipo": {"$ne": "nota_credito"}, "medio_pago": {"$in": [None, ""]}, "items.payment_id": {"$nin": [None, ""]}},
        {"items": 1, "medio_pago": 1}))
    pdb.medios_por_fk(docs)
    con = [d for d in docs if d["medio_efectivo"]]
    print(f"Comprobantes sin método con pagos ligados: {len(docs)} · se completan: {len(con)} · quedan sin método: {len(docs) - len(con)}")
    if probar:
        print("(--probar: no se escribió nada)")
        return
    for d in con:
        pdb.comprobantes_col.update_one({"_id": d["_id"], "medio_pago": {"$in": [None, ""]}},
                                        {"$set": {"medio_pago": d["medio_efectivo"]}})
    print("Listo.")


if __name__ == "__main__":
    main("--probar" in sys.argv)
