"""Separa el requisito «Formulario firmado por dos asociados» en «Solicitud» y «2 firmas» (idempotente).

La mayoría entrega la solicitud llena sin las firmas (las consigue IPIDET): en un solo requisito eso no se ve.
1. Catálogo `requisitos_admision`: «formulario» pasa a «solicitud» + «firmas», en su lugar. Pone nombres cortos
   (título de columna en Postulantes) a los que no tienen. Lo demás del catálogo no se toca.
2. Postulaciones con `requisitos.formulario`: si estaba cumplido, quedan cumplidas solicitud y firmas (mismo
   sustento); si no, «firmas» queda pendiente con su sustento. Luego se quita `formulario`.

    python migrate_requisitos_admision.py --probar
    python migrate_requisitos_admision.py
"""
import sys

from config import catalogos
from webapp import db as pdb

NUEVOS = [
    {"id": "solicitud", "label": "Solicitud de admisión completa, en papel membretado", "corto": "Solicitud"},
    {"id": "firmas", "label": "Solicitud firmada por dos asociados con 5 años o más", "corto": "2 firmas"},
]
CORTOS = {"egresado": "Título", "cv": "CV", "entrevista": "Entrevista"}


def main(probar: bool) -> None:
    actual = catalogos.get_catalogo("requisitos_admision")
    ids = [r.get("id") for r in actual]
    nuevo = []
    for r in actual:
        if r.get("id") == "formulario":
            nuevo += [n for n in NUEVOS if n["id"] not in ids]
            continue
        fila = dict(r)
        if not fila.get("corto") and fila.get("id") in CORTOS:
            fila["corto"] = CORTOS[fila["id"]]
        nuevo.append(fila)
    if nuevo != actual:
        print("Catálogo:", " · ".join(f"{r['id']} ({r.get('corto', '')})" for r in nuevo))
        if not probar:
            catalogos.set_catalogo("requisitos_admision", nuevo)
    else:
        print("Catálogo: ya estaba al día")

    n = 0
    for d in pdb.postulantes_col.find({"requisitos.formulario": {"$exists": True}}, {"requisitos": 1}):
        f = (d.get("requisitos") or {}).get("formulario") or {}
        req = d.get("requisitos") or {}
        cambios = {}
        if f.get("hecho"):
            if "solicitud" not in req:
                cambios["requisitos.solicitud"] = {**f, "nota": "Entregada con las firmas (" + (f.get("nota") or "")[:200] + ")"}
            if "firmas" not in req:
                cambios["requisitos.firmas"] = dict(f)
        elif "firmas" not in req:
            cambios["requisitos.firmas"] = dict(f)
        n += 1
        if not probar:
            pdb.postulantes_col.update_one({"_id": d["_id"]}, {"$set": cambios, "$unset": {"requisitos.formulario": ""}}
                                           if cambios else {"$unset": {"requisitos.formulario": ""}})
    print(f"Postulaciones con «formulario» pasadas a solicitud/firmas: {n}")
    print("(prueba: no se escribió nada)" if probar else "Listo.")


if __name__ == "__main__":
    main("--probar" in sys.argv)
