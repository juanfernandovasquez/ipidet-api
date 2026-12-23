"""Vincula los pagos de Cobranzas con la empresa que los pagó (idempotente).

Antes el vínculo se buscaba por el nombre y muchos pagos quedaban con `empresa_pagadora` (texto) pero sin
`empresa_id`. Desde 2026-12-23 la empresa se identifica solo por FK o RUC (`db.empresa_de`): nada por nombre. Esto
completa lo anterior solo por el comprobante que salda el pago (`comprobante_id` → su `empresa_id` o su RUC); lo
que no tiene esa llave se deja para que el equipo elija la empresa en Cobranzas. Antes limpia el nombre de una
persona copiado desde una boleta (una boleta nunca dice qué empresa pagó).
No cambia estados ni montos (R3).

    python migrate_pagos_empresa.py --probar   # solo cuenta
    python migrate_pagos_empresa.py
"""
import sys

from bson import ObjectId

from webapp import db as pdb


def main(probar: bool) -> None:
    # 1) Boletas: su cliente es una persona. La sincronización antigua copiaba ese nombre como «empresa pagadora».
    #    Se limpia solo cuando el texto es exactamente el cliente de la boleta que salda el pago (FK).
    limpiados = 0
    for p in pdb.payments_col.find({"empresa_pagadora": {"$nin": [None, ""]}, "empresa_id": {"$in": [None, ""]},
                                    "comprobante_id": {"$nin": [None, ""]}}, {"empresa_pagadora": 1, "comprobante_id": 1}):
        if not ObjectId.is_valid(str(p["comprobante_id"])):
            continue
        c = pdb.comprobantes_col.find_one({"_id": ObjectId(p["comprobante_id"])}, {"tipo": 1, "empresa": 1}) or {}
        if c.get("tipo") == "boleta" and (c.get("empresa") or "").strip().upper() == p["empresa_pagadora"].strip().upper():
            limpiados += 1
            if not probar:
                pdb.payments_col.update_one({"_id": p["_id"]}, {"$set": {"empresa_pagadora": None, "empresa_id": None}})
    print(f"Pagos con el cliente de una boleta como «empresa pagadora» · {'por limpiar' if probar else 'limpiados'}: {limpiados}")
    # 2) Vínculo con la empresa
    q = {"empresa_pagadora": {"$nin": [None, ""]}, "empresa_id": {"$in": [None, ""]}}
    por_comp = sin = 0
    for p in pdb.payments_col.find(q, {"empresa_pagadora": 1, "comprobante_id": 1}):
        eid = ""
        if ObjectId.is_valid(str(p.get("comprobante_id") or "")):
            c = pdb.comprobantes_col.find_one({"_id": ObjectId(p["comprobante_id"]), "estado": {"$ne": "anulado"}},
                                              {"empresa_id": 1, "ruc_empresa": 1})
            e = pdb.empresa_de(empresa_id=(c or {}).get("empresa_id") or "", ruc=(c or {}).get("ruc_empresa") or "",
                               campos={"_id": 1}) if c else None
            if e:
                eid, por_comp = str(e["_id"]), por_comp + 1
        if not eid:
            sin += 1
            continue
        if not probar:
            pdb.payments_col.update_one({"_id": p["_id"]}, {"$set": {"empresa_id": eid}})
    print(f"Pagos con empresa pagadora sin vínculo · {'por vincular' if probar else 'vinculados'}: por su comprobante "
          f"{por_comp} · sin llave (el equipo elige la empresa en Cobranzas): {sin}")


if __name__ == "__main__":
    main("--probar" in sys.argv)
