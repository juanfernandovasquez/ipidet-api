"""Pasa al nombre del catálogo el medio de pago de los pagos hechos en la página web (idempotente).

Los pagos con tarjeta quedaban como «Niubiz (tarjeta)», un texto fijo que no está en el catálogo `medios_pago`, y las
listas de medios (constructor de comprobantes, Cobranzas) no lo reconocían. Desde 2026-12-23 el medio sale del
catálogo (`sitio.pagos.medio_de_catalogo`); esto corrige lo guardado antes en pedidos web, Cobranzas y Comprobantes.
No cambia estados ni montos.

    python migrate_medios_web.py --probar   # solo cuenta
    python migrate_medios_web.py
"""
import sys

from webapp import db as pdb
from webapp.sitio import pagos

ANTIGUOS = ["Niubiz (tarjeta)"]


def main(probar: bool) -> None:
    nuevo = pagos.medio_de_catalogo("tarjeta")
    ordenes, pagos_col, comps = pdb._db.web_ordenes, pdb.payments_col, pdb.comprobantes_col
    viejo = {"$in": ANTIGUOS}
    cuentas = {
        "pedidos web": ordenes.count_documents({"$or": [{"medio_pago": viejo}, {"metodo.nombre": viejo}]}),
        "pagos de Cobranzas": pagos_col.count_documents({"$or": [{"medio_pago": viejo}, {"cuotas.medio_pago": viejo},
                                                                 {"pagos_parciales.medio": viejo}]}),
        "comprobantes": comps.count_documents({"medio_pago": viejo}),
    }
    if not probar:
        ordenes.update_many({"medio_pago": viejo}, {"$set": {"medio_pago": nuevo}})
        ordenes.update_many({"metodo.nombre": viejo}, {"$set": {"metodo.nombre": nuevo}})
        pagos_col.update_many({"medio_pago": viejo}, {"$set": {"medio_pago": nuevo}})
        pagos_col.update_many({"cuotas.medio_pago": viejo}, {"$set": {"cuotas.$[c].medio_pago": nuevo}},
                              array_filters=[{"c.medio_pago": viejo}])
        pagos_col.update_many({"pagos_parciales.medio": viejo}, {"$set": {"pagos_parciales.$[p].medio": nuevo}},
                              array_filters=[{"p.medio": viejo}])
        comps.update_many({"medio_pago": viejo}, {"$set": {"medio_pago": nuevo}})
    print(("Por pasar" if probar else "Pasados") + f" a «{nuevo}»: "
          + " · ".join(f"{k}: {v}" for k, v in cuentas.items()))


if __name__ == "__main__":
    main("--probar" in sys.argv)
