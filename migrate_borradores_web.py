"""Prepara el borrador de comprobante de los pagos web confirmados que aún no lo tienen (idempotente).

Desde 2026-12-23 todo pago confirmado de la página web deja su borrador al confirmarse (`ordenes.borrador_automatico`).
Esto lo hace con los que se confirmaron antes. Nunca emite ni prepara otro si el pago ya tiene comprobante.

    python migrate_borradores_web.py --probar   # solo cuenta
    python migrate_borradores_web.py
"""
import sys

from webapp.sitio import ordenes


def main(probar: bool) -> None:
    q = {"estado": "confirmada", "monto": {"$gt": 0}, "comprobante_id": {"$in": [None, ""]}}
    pendientes = [str(o["_id"]) for o in ordenes.ordenes_col.find(q, {"_id": 1})]
    if probar:
        print(f"Pagos web confirmados sin borrador: {len(pendientes)}")
        return
    hechos = sum(1 for oid in pendientes if ordenes.borrador_automatico(oid))
    print(f"Pagos web sin borrador: {len(pendientes)} · borradores preparados: {hechos} · "
          f"sin preparar (ya tenían comprobante u otro motivo; ver el registro): {len(pendientes) - hechos}")


if __name__ == "__main__":
    main("--probar" in sys.argv)
