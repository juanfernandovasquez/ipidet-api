"""Completa el producto y el código SUNAT de las líneas de los borradores de comprobantes (idempotente).

Los borradores armados fuera del constructor (página web, Cobranzas, Fraccionamientos) se guardaban sin `producto_id`
ni `codigo_sunat`, y la vista previa mostraba «—». Desde 2026-12-23 `db.completar_lineas` los completa al crear o
editar; esto deja igual los borradores que ya existían. Solo por FK (pago → producto, R8) y solo borradores: lo emitido
no se toca. Los borradores de pagos de la página web quedan para emitirse por la plataforma.

    python migrate_borradores_lineas.py --probar   # solo cuenta
    python migrate_borradores_lineas.py
"""
import copy
import sys

from webapp import db as pdb


def main(probar: bool) -> None:
    revisados = cambiados = 0
    for c in pdb.comprobantes_col.find({"estado": "pre_registrado", "items.0": {"$exists": True}}, {"items": 1}):
        revisados += 1
        items = copy.deepcopy(c["items"])
        pdb.completar_lineas(items)
        if items != c["items"]:
            cambiados += 1
            if not probar:
                pdb.comprobantes_col.update_one({"_id": c["_id"], "estado": "pre_registrado"}, {"$set": {"items": items}})
    print(f"Borradores revisados: {revisados} · {'por completar' if probar else 'completados'}: {cambiados}")
    # Lo pagado en la página web se emite por la plataforma (decisión del usuario, 2026-12-23)
    q = {"estado": "pre_registrado", "items.orden_id": {"$exists": True}, "origen_emision": {"$in": ["", None]}}
    n = pdb.comprobantes_col.count_documents(q)
    if n and not probar:
        pdb.comprobantes_col.update_many(q, {"$set": {"origen_emision": "plataforma"}})
    print(f"Borradores de la página web sin «dónde se emite»: {n} · {'por pasar' if probar else 'pasados'} a la plataforma")


if __name__ == "__main__":
    main("--probar" in sys.argv)
