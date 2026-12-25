"""Reemplaza el estado «N/A» por la «Primera cuota» del socio (decisión del usuario, 2026-12-24). Idempotente.

«N/A» se marcaba a mano en el cobro de un año en que el socio aún no había ingresado. Ahora cada socio guarda
`cuota_desde` (el primer año que paga) y antes de ese año no existe cobro. Por cada socio con cobros «N/A»:
- Su primera cuota es el año siguiente al último «N/A», siempre que no tenga un cobro de otro estado en un año
  anterior o igual (si lo tiene, se lista para revisar y no se toca).
- Los cobros «N/A» sin dinero ni documento se borran (copia en `payments_eliminados`, `db.aplicar_primera_cuota`).
Los socios sin «N/A» quedan sin primera cuota guardada (= desde antes de la plataforma).

Uso: python migrate_primera_cuota.py [--probar]"""
import sys
from collections import defaultdict

from config import catalogos
from webapp import db as pdb

NA = catalogos.ESTADO_NO_APLICA_RETIRADO


def main(probar: bool) -> None:
    na = defaultdict(list)
    for p in pdb.payments_col.find({"estado": NA}, {"member_id": 1, "periodo": 1}):
        na[p["member_id"]].append(str(p["periodo"]))
    hechos, revisar = 0, []
    for mid, pers in sorted(na.items()):
        ultimo = max(pers)
        otros = [p["periodo"] for p in pdb.payments_col.find({"member_id": mid, "estado": {"$ne": NA}, "periodo": {"$lte": ultimo}},
                                                              {"periodo": 1})]
        if otros:
            revisar.append(f"{mid}: N/A en {', '.join(sorted(pers))} pero tiene cobro de {', '.join(sorted(otros))}")
            continue
        desde = str(int(ultimo) + 1)
        m = pdb.members_col.find_one({"member_id": mid}, {"cuota_desde": 1}) or {}
        if m.get("cuota_desde") and m["cuota_desde"] != desde:
            revisar.append(f"{mid}: ya tiene primera cuota {m['cuota_desde']} (por «N/A» sería {desde})")
            continue
        hechos += 1
        print(f"{mid}: primera cuota {desde} · se quita el cobro N/A de {', '.join(sorted(pers))}")
        if not probar:
            pdb.members_col.update_one({"member_id": mid}, {"$set": {"cuota_desde": desde}})
            r = pdb.aplicar_primera_cuota(mid, "migración: primera cuota en vez de N/A")
            if r["con_datos"]:
                revisar.append(f"{mid}: el cobro de {', '.join(r['con_datos'])} tiene datos y no se quitó")
    print(f"\nSocios con primera cuota por sus «N/A»: {hechos}")
    if revisar:
        print("Para revisar:")
        for x in revisar:
            print("  " + x)
    print(f"Cobros «N/A» que quedan: {pdb.payments_col.count_documents({'estado': NA}) if not probar else '(probar)'}")
    if probar:
        print("(--probar: no se escribió nada)")


if __name__ == "__main__":
    main("--probar" in sys.argv)
