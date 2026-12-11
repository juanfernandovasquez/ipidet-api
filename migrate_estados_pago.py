"""Pasa los pagos con estados que ya no existen («Pendiente», «Por cobrar», «Revisar», «En revisión») a los que
quedan (decisión del usuario, 2026-12-10). Idempotente: se puede correr varias veces.

- Con cuotas → «fraccionamiento»; con pagos parciales → lo que diga _sync_estado_from_parciales (R3).
- Si no → «debe» (catalogos.ESTADOS_PAGO_RETIRADOS). Una deuda con factura al crédito a una empresa se sigue
  viendo como tal: Cobranzas la calcula de la factura (db.pagos_a_cargo_de_empresa).

    python migrate_estados_pago.py --probar   # solo cuenta
    python migrate_estados_pago.py
"""
import sys

from config import catalogos
from webapp import db as pdb


def main(probar: bool) -> None:
    viejos = list(catalogos.ESTADOS_PAGO_RETIRADOS)
    docs = list(pdb.payments_col.find({"estado": {"$in": viejos}},
                                      {"member_id": 1, "periodo": 1, "estado": 1, "cuotas": 1, "pagos_parciales": 1}))
    for p in docs:
        if p.get("cuotas"):
            nuevo = "fraccionamiento"
        elif p.get("pagos_parciales"):
            nuevo = "(según sus pagos parciales)"
        else:
            nuevo = catalogos.ESTADOS_PAGO_RETIRADOS[p["estado"]]
        print(f"{p['member_id']} {p['periodo']}: {p['estado']} → {nuevo}")
        if probar:
            continue
        if p.get("pagos_parciales"):
            pdb._sync_estado_from_parciales(str(p["_id"]))
        else:
            pdb.payments_col.update_one({"_id": p["_id"], "estado": p["estado"]}, {"$set": {"estado": nuevo}})
    catalogos.invalidar()
    print(f"{len(docs)} pagos" + (" (prueba: no se escribió nada)" if probar else " actualizados."))


if __name__ == "__main__":
    main("--probar" in sys.argv)
