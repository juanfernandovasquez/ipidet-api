"""Ubicación → categoría → cuota, por llaves y sin adivinar (2026-12-24). Idempotente; --probar solo cuenta.

1. Ubicación con su nombre oficial: un departamento escrito sin tilde o en minúsculas pasa a su nombre de la lista.
2. Categoría guardada que contradice la ubicación (p. ej. «ordinario» viviendo en La Libertad) se quita: venía del
   formulario de la ficha, que ponía «ordinario» por defecto al guardar cualquier cambio. Queda «Según la ubicación».
3. Cuotas sin dinero ni documento con el producto que no corresponde a la ubicación → el que corresponde
   (`db.ajustar_cuotas_a_ubicacion`, deja constancia en la ficha). Lo pagado no se toca: solo se cuenta.
4. Pagos sin producto: el producto de la línea de comprobante que los salda (FK `payment_id`), o, si no tienen dinero
   ni documento, el de la ubicación.
5. Solicitudes de pago de la página web con el monto anterior se cierran (`ordenes.cerrar_cuotas_ya_pagadas`).

Uso: python migrate_cuota_ubicacion.py [--probar]"""
import sys
from collections import Counter

from config import catalogos
from webapp import db as pdb


def main(probar: bool) -> None:
    cuenta = Counter()
    socios = list(pdb.members_col.find({}, {"member_id": 1, "ubicacion": 1, "tipo_socio": 1}))

    for m in socios:   # 1
        dep = pdb.departamento_de(m.get("ubicacion"))
        if dep and dep != m.get("ubicacion"):
            cuenta["ubicación con su nombre oficial"] += 1
            if not probar:
                pdb.members_col.update_one({"_id": m["_id"]}, {"$set": {"ubicacion": dep}})
                m["ubicacion"] = dep

    for m in socios:   # 2
        sede = pdb.sede_de(m.get("ubicacion"))
        esperado = {"Lima": "ordinario", "Extranjero": "ordinario", "Provincia": "filial"}.get(sede)
        if m.get("tipo_socio") in ("ordinario", "filial") and esperado and m["tipo_socio"] != esperado:
            cuenta["categoría que contradecía la ubicación (se quita)"] += 1
            if not probar:
                pdb.members_col.update_one({"_id": m["_id"]}, {"$unset": {"tipo_socio": ""}})
                pdb.add_comentario(m["member_id"], f"Se quitó la categoría «{m['tipo_socio']}»: no corresponde a su "
                                                   f"ubicación ({m.get('ubicacion')}). Queda según la ubicación ({esperado}).")

    prods = {str(p["_id"]): p for p in pdb.productos_col.find({"tipo": {"$in": list(catalogos.TIPOS_CUOTA)}},
                                                              {"tipo": 1, "periodo": 1, "nombre": 1})}
    ubic = {m["member_id"]: m.get("ubicacion") for m in socios}
    a_cargo = pdb.pagos_a_cargo_de_empresa()
    afectados = set()
    for p in pdb.payments_col.find({}):   # 3 y 4 (cuenta)
        pr = prods.get(str(p.get("producto_id") or ""))
        if p.get("producto_id") and not pr:
            continue
        tipo = pdb._tipo_cuota(ubic.get(p["member_id"]))
        if pr and pr["tipo"] == tipo:
            continue
        if not p.get("producto_id"):
            # 4: el producto con que lo salda su comprobante (FK), si es una cuota anual del mismo período
            linea = next((i for c in pdb.comprobantes_col.find(
                {"items.payment_id": str(p["_id"]), "estado": {"$nin": ["anulado"]}}, {"items": 1})
                for i in c.get("items") or [] if i.get("payment_id") == str(p["_id"])
                and str(i.get("producto_id") or "") in prods
                and prods[str(i["producto_id"])].get("periodo") == p.get("periodo")), None)
            if linea:
                cuenta["pago sin producto: el de su comprobante"] += 1
                if not probar:
                    pdb.payments_col.update_one({"_id": p["_id"], "producto_id": {"$in": [None, ""]}},
                                                {"$set": {"producto_id": str(linea["producto_id"])}})
                continue
        if pdb.motivo_no_ajustar_cuota(p, a_cargo):
            clave = "deuda" if p.get("estado") in catalogos.ESTADOS_CON_DEUDA else "pagado o con documento"
            cuenta[f"cuota que no corresponde y no se cambia sola ({clave}; {p.get('periodo')})"] += 1
            continue
        if pdb._producto_cuota_id(str(p.get("periodo") or ""), tipo):
            cuenta[f"cuota sin dinero que se ajusta a la ubicación ({p.get('estado')}; {p.get('periodo')})"] += 1
            afectados.add(p["member_id"])

    if not probar:
        for mid in sorted(afectados):   # 3
            pdb.ajustar_cuotas_a_ubicacion(mid, "migración: cuota según la ubicación")
        from webapp.sitio import ordenes
        cerradas = sum(ordenes.cerrar_cuotas_ya_pagadas(mid) for mid in sorted(afectados))   # 5
        cuenta["solicitudes de la página web cerradas por cambio de monto"] = cerradas
        catalogos.invalidar()

    for k, v in sorted(cuenta.items()):
        print(f"{v:5d}  {k}")
    if not cuenta:
        print("Nada que corregir.")
    if probar:
        print("(--probar: no se escribió nada)")


if __name__ == "__main__":
    main("--probar" in sys.argv)
