"""Completa el método de pago vacío de un pago (o cuota) ya pagado con el de su comprobante, solo por llave: la línea dice
qué pago salda y ese pago apunta a ese mismo comprobante. Nunca pisa un método ya puesto ni cambia estados o fechas.
Desde noviembre de 2026 (lo anterior no se corrige). Idempotente.

    python migrate_medio_desde_comprobante.py --probar   # solo cuenta
    python migrate_medio_desde_comprobante.py
"""
import sys

from bson import ObjectId

from webapp import db

DESDE = "2026-11-01"


def main(probar: bool) -> dict:
    n = {"pagos": 0, "cuotas": 0}
    for c in db.comprobantes_col.find({"estado": "emitido", "tipo": {"$ne": "nota_credito"}, "fecha_emision": {"$gte": DESDE},
                                       "medio_pago": {"$nin": [None, ""]}}, {"items": 1, "medio_pago": 1, "numero": 1}):
        cid = str(c["_id"])
        for it in c.get("items") or []:
            pid = str(it.get("payment_id") or "")
            if it.get("nc_id") or not ObjectId.is_valid(pid):
                continue
            p = db.payments_col.find_one({"_id": ObjectId(pid)}) or {}
            if it.get("tipo_pago") == "principal":
                if p.get("estado") == "pagado" and p.get("comprobante_id") == cid and not p.get("medio_pago"):
                    n["pagos"] += 1
                    print(f"  {c['numero']} → pago {p['periodo']}: {c['medio_pago']}")
                    if not probar:
                        db.update_payment(pid, estado="pagado", medio=c["medio_pago"])
            elif it.get("tipo_pago") == "cuota":
                q = next((x for x in p.get("cuotas") or [] if x.get("numero") == it.get("cuota_numero")), {})
                if q.get("estado") == "pagado" and q.get("comprobante_id") == cid and not q.get("medio_pago"):
                    n["cuotas"] += 1
                    print(f"  {c['numero']} → cuota {q['numero']} de {p['periodo']}: {c['medio_pago']}")
                    if not probar:
                        db.update_cuota(pid, q["numero"], estado="pagado", fecha_pago=q.get("fecha_pago"), medio_pago=c["medio_pago"])
    return n


if __name__ == "__main__":
    probar = "--probar" in sys.argv
    print(("Se completarían" if probar else "Completados"), main(probar))
