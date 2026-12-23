"""Vincula cada comprobante con su empresa por el RUC (idempotente).

La empresa se identifica por su RUC, como una persona por su DNI (decisión del usuario, 2026-12-23). Antes se buscaba
por el nombre exacto y muchos comprobantes con RUC quedaban sin `empresa_id`. Para cada comprobante con RUC válido:
si la empresa está en Empresas se vincula; si no, se crea «por revisar» con la razón social del comprobante
(`db.empresa_por_ruc`). Solo cambia el vínculo interno: número, montos, cliente y RUC quedan como están (SUNAT).

    python migrate_empresas_ruc.py --probar   # solo cuenta
    python migrate_empresas_ruc.py
"""
import re
import sys

from bson import ObjectId

from webapp import db as pdb


def main(probar: bool) -> None:
    por_ruc = {c["ruc"]: str(c["_id"]) for c in pdb.companies_col.find({"ruc": {"$gt": ""}}, {"ruc": 1})}
    vinculados = creadas = invalidos = 0
    nuevas = set()
    for c in pdb.comprobantes_col.find({"ruc_empresa": {"$gt": ""}}, {"ruc_empresa": 1, "empresa": 1, "empresa_id": 1}):
        ruc = re.sub(r"\D", "", c.get("ruc_empresa") or "")
        if not pdb.ruc_valido(ruc):
            invalidos += 1
            continue
        eid = por_ruc.get(ruc)
        if eid and c.get("empresa_id") == eid:
            continue
        if not eid:
            if ruc not in nuevas:
                nuevas.add(ruc)
                creadas += 1
            if probar:
                vinculados += 1
                continue
            e = pdb.empresa_por_ruc(ruc, c.get("empresa") or "")
            if not e:
                continue
            eid = por_ruc[ruc] = str(e["_id"])
        vinculados += 1
        if not probar:
            pdb.comprobantes_col.update_one({"_id": ObjectId(c["_id"])}, {"$set": {"empresa_id": eid}})
    v, c = ("por vincular", "por crear") if probar else ("vinculados", "creadas")
    print(f"Comprobantes {v} por RUC: {vinculados} · empresas {c}: {creadas} · "
          f"sin RUC de empresa (boletas con DNI u otro número; se dejan): {invalidos}")


if __name__ == "__main__":
    main("--probar" in sys.argv)
