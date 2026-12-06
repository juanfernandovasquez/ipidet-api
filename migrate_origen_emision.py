"""Marca dónde se emitió cada comprobante (`origen_emision`: plataforma | sol). Idempotente: solo toca los que no
lo tienen y nunca cambia montos, estados ni pagos.

- plataforma: lo envió la plataforma a SUNAT (tiene estado SUNAT o XML de APISPERU) o es una nota emitida por aquí.
- sol: serie del portal SOL (empieza con E: E001, EB01) o nota registrada a mano o por XML.
- El resto queda sin definir y se lista para revisarlo (por ejemplo, un número de la serie de la plataforma
  registrado a mano sin haberse enviado a SUNAT).

    python migrate_origen_emision.py --probar
    python migrate_origen_emision.py
"""
import sys

from config.mongo_client import db


def clasificar(c: dict) -> str:
    if c.get("sunat_estado") in ("emitido", "anulado_sunat", "error", "por_verificar") or c.get("sunat_xml"):
        return "plataforma"
    if c.get("tipo") == "nota_credito" and c.get("origen") == "sunat":
        return "plataforma"
    serie = (c.get("numero") or "").strip().upper().split("-", 1)[0]
    if serie.startswith("E") and len(serie) == 4:
        return "sol"
    if c.get("tipo") == "nota_credito" and c.get("origen") in ("xml", "manual") and serie[:1] not in ("B", "F"):
        return "sol"
    return ""


def main(probar: bool) -> None:
    q = {"tipo": {"$in": ["boleta", "factura", "nota_credito"]}, "estado": {"$ne": "pre_registrado"},
         "$or": [{"origen_emision": {"$exists": False}}, {"origen_emision": None}, {"origen_emision": ""}]}
    cuenta = {"plataforma": 0, "sol": 0, "": 0}
    revisar = []
    for c in db.comprobantes.find(q, {"numero": 1, "tipo": 1, "estado": 1, "sunat_estado": 1, "sunat_xml": 1,
                                      "origen": 1, "empresa": 1, "destinatario_nombre": 1, "monto_total": 1}):
        origen = clasificar(c)
        cuenta[origen] += 1
        if origen and not probar:
            db.comprobantes.update_one({"_id": c["_id"]}, {"$set": {"origen_emision": origen}})
        if not origen:
            revisar.append(c)
    accion = "se marcarían" if probar else "marcados"
    print(f"Plataforma: {cuenta['plataforma']} {accion}. Portal SOL: {cuenta['sol']} {accion}.")
    print(f"Sin definir (revisar a mano): {cuenta['']}")
    for c in revisar:
        print(f"  {c.get('numero') or '(sin número)':<16} {c.get('tipo'):<12} {c.get('estado'):<10} "
              f"{c.get('empresa') or c.get('destinatario_nombre') or ''}  S/ {c.get('monto_total')}")


if __name__ == "__main__":
    main("--probar" in sys.argv)
