"""Pone al día las facturas al crédito que ya estaban conciliadas en Bancos y seguían «por cobrar». Idempotente.

    python migrate_creditos_segun_banco.py --probar"""
import sys
from unittest import mock

from webapp import bancos, db as pdb


def poner_al_dia(probar: bool) -> list[str]:
    cambiadas = []
    for c in pdb.comprobantes_col.find({"tipo": "factura", "cuotas_credito.estado": {"$ne": "pagado"},
                                        "estado": {"$nin": ["anulado", "pre_registrado"]}, "anulado_por_nc": {"$ne": True}},
                                       {"numero": 1}):
        cid = str(c["_id"])
        if probar:
            with mock.patch.object(pdb, "cobrar_segun_banco", side_effect=lambda _, cubiertas: bool(cubiertas)):
                n = bancos.cobrar_creditos([cid])
        else:
            n = bancos.cobrar_creditos([cid])
        if n:
            cambiadas.append(c["numero"])
    return cambiadas


if __name__ == "__main__":
    probar = "--probar" in sys.argv
    r = poner_al_dia(probar)
    print(f"{'Se pondrian' if probar else 'Puestas'} al dia: {len(r)}", ", ".join(r))
