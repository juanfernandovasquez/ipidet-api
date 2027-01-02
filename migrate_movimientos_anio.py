"""Devuelve a su año los movimientos que el BCP descargó con el año equivocado (en enero de 2027 puso «31/12/2027» a los de
diciembre de 2026). Un movimiento con fecha futura no existe: pasa al mismo día del año anterior. Si ya estaba allí de otra
descarga, el repetido se quita y queda copiado en `bancos_movimientos_eliminados`. Idempotente.

    python migrate_movimientos_anio.py --probar"""
import sys
from datetime import datetime, timezone

from config.mongo_client import db
from webapp import bancos, bancos_bcp


def corregir(probar: bool) -> dict:
    col, estados = bancos.movimientos_col, bancos.estados_col
    res = {"movidos": [], "repetidos": [], "revisar": [], "meses": []}
    for e in list(estados.find({"previo": True})):
        movs = [m for m in col.find({"estado_id": e["_id"]}).sort("orden", 1) if bancos_bcp.fecha_real(m["fecha"]) != m["fecha"]]
        if not movs:
            continue
        for periodo in sorted({bancos_bcp.fecha_real(m["fecha"])[:7] for m in movs}):
            suyos = [m for m in movs if bancos_bcp.fecha_real(m["fecha"])[:7] == periodo]
            destino = estados.find_one({"cuenta": e["cuenta"], "periodo": periodo})
            if not destino or not destino.get("previo"):
                res["revisar"].append(f"{len(suyos)} movimientos de {periodo}: ese mes no tiene movimientos previos o ya tiene su estado de cuenta")
                continue
            orden = (col.find_one({"estado_id": destino["_id"]}, sort=[("orden", -1)]) or {}).get("orden", -1)
            for m in suyos:
                fecha = bancos_bcp.fecha_real(m["fecha"])
                clave = m["clave"].replace(f"previo|{m['fecha']}|", f"previo|{fecha}|", 1)
                if col.find_one({"cuenta": m["cuenta"], "clave": clave}, {"_id": 1}):
                    if (m.get("conciliacion") or {}).get("vinculos"):
                        res["revisar"].append(f"{m['fecha']} {m['monto']}: repetido y ligado a un registro")
                        continue
                    res["repetidos"].append((fecha, m["monto"]))
                    if not probar:
                        db.bancos_movimientos_eliminados.insert_one({**m, "eliminado_at": datetime.now(timezone.utc),
                                                                     "motivo": f"Año equivocado en la descarga; ya estaba el {fecha}"})
                        col.delete_one({"_id": m["_id"]})
                    continue
                orden += 1
                res["movidos"].append((fecha, m["monto"]))
                if not probar:
                    col.update_one({"_id": m["_id"]}, {"$set": {"fecha": fecha, "clave": clave, "estado_id": destino["_id"], "orden": orden},
                                                       "$push": {"fechas_anteriores": m["fecha"]}})
            if not probar:
                cargas = [{**c, "desde": bancos_bcp.fecha_real(c["desde"]), "hasta": bancos_bcp.fecha_real(c["hasta"])}
                          for c in e.get("cargas_previas") or [] if bancos_bcp.fecha_real(c["hasta"])[:7] == periodo]
                estados.update_one({"_id": destino["_id"]}, {"$push": {"cargas_previas": {"$each": cargas}}})
                bancos._recalcular_previo(destino["_id"])
                res["meses"].append(destino["_id"])
        if not probar:
            if col.count_documents({"estado_id": e["_id"]}):
                bancos._recalcular_previo(e["_id"])
            else:
                estados.delete_one({"_id": e["_id"]})
    if res["meses"]:
        bancos.bancos_ordenantes.unir()
        for eid in res["meses"]:
            bancos.auto_conciliar(eid)
    return res


if __name__ == "__main__":
    probar = "--probar" in sys.argv
    r = corregir(probar)
    for t in ("movidos", "repetidos"):
        print(f"{t}{' (se harían)' if probar else ''}: {len(r[t])}")
        for fecha, monto in r[t]:
            print(f"  {fecha}  {monto:>10.2f}")
    for x in r["revisar"]:
        print("  Revisar a mano:", x)
