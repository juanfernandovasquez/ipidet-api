"""Une los movimientos previos que quedaron dos veces porque el BCP les cambió la fecha entre dos descargas.
Conserva el que ya estaba (con su conciliación) y le pone la fecha nueva; el duplicado, solo si sigue pendiente, se quita
y queda copiado en `bancos_movimientos_eliminados`. Idempotente.

    python migrate_movimientos_corridos.py --probar"""
import sys
from datetime import datetime, timezone

from config.mongo_client import db
from webapp import bancos


def unir(probar: bool) -> list[tuple]:
    col, hechos = bancos.movimientos_col, []
    grupos: dict = {}
    for m in col.find({"previo": True}).sort("created_at", 1):
        op = str(m.get("operacion") or "").lstrip("0")
        if len(op) >= bancos._DIGITOS_PROPIOS:
            grupos.setdefault((m["cuenta"], m["descripcion"], m["monto"], op), []).append(m)
    for ms in grupos.values():
        if len(ms) != 2 or ms[0]["fecha"] == ms[1]["fecha"] or bancos._dias(ms[0]["fecha"], ms[1]["fecha"]) > bancos.DIAS_CORRIDO:
            continue
        antes, dup = ms
        if (dup.get("conciliacion") or {}).get("estado") != "pendiente":
            print("  Revisar a mano, los dos están conciliados:", antes["fecha"], dup["fecha"], antes["monto"])
            continue
        hechos.append((antes["fecha"], dup["fecha"], antes["monto"]))
        if probar:
            continue
        db.bancos_movimientos_eliminados.insert_one({**dup, "eliminado_at": datetime.now(timezone.utc), "motivo": f"Duplicado de {antes['_id']}"})
        col.delete_one({"_id": dup["_id"]})
        col.update_one({"_id": antes["_id"]}, {"$set": {k: dup[k] for k in ("fecha", "clave", "estado_id", "orden")},
                                               "$push": {"fechas_anteriores": antes["fecha"]}})
        for e in {antes["estado_id"], dup["estado_id"]}:
            bancos._recalcular_previo(e)
    return hechos


if __name__ == "__main__":
    probar = "--probar" in sys.argv
    hechos = unir(probar)
    for a, b, monto in hechos:
        print(f"  {monto:>10.2f}  {a} pasa a {b}")
    print(f"{'Se unirían' if probar else 'Unidos'}: {len(hechos)}, S/ {sum(h[2] for h in hechos):.2f}")
