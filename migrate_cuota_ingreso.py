"""Crea los productos de ingreso —«Cuota única de ingreso» (ordinario, S/ 780) y «Cuota única de ingreso — filial»
(S/ 50; decisión del usuario, 2026-12-24), exonerados— y fija en la Convocatoria 2026 el período de la cuota
anual que pagan los admitidos (2027). Idempotente: no toca un producto de ingreso que ya exista ni un período ya fijado.

Tipo «cuota_ingreso»: no es una cuota anual. No entra a Cobranzas, a los períodos de cobro, a los precios de la página
web ni al portal; nunca salda pagos. Solo lo ve en Mi cuenta un postulante «Aprobado» (ver sitio/ordenes.pagar_ingreso).

    python migrate_cuota_ingreso.py --probar
    python migrate_cuota_ingreso.py
"""
import sys
from datetime import datetime, timezone

from config.mongo_client import db

PRODUCTO = {"nombre": "Cuota única de ingreso", "tipo": "cuota_ingreso", "precio": 780.0, "periodo": "",
            "descripcion": "Solo para postulantes admitidos: se paga una vez al ingresar. Nunca se cobra a socios.",
            "activo": True, "wc_product_id": None, "tipo_afectacion": "20"}
FILIAL = {**PRODUCTO, "nombre": "Cuota única de ingreso — filial", "tipo": "cuota_ingreso_filial", "precio": 50.0,
          "descripcion": "Solo para postulantes admitidos como filiales (provincias): se paga una vez al ingresar."}


def main(probar: bool) -> None:
    ya = db.productos.find_one({"tipo": "cuota_ingreso"})
    if ya:
        print(f"Producto de ingreso: ya existe ({ya['nombre']}, S/ {ya.get('precio')}), no se toca.")
    elif probar:
        print("Producto de ingreso: se crearía «Cuota única de ingreso», S/ 780, exonerada.")
    else:
        db.productos.insert_one({**PRODUCTO, "created_at": datetime.now(timezone.utc)})
        print("Producto de ingreso: creado.")
    ya = db.productos.find_one({"tipo": "cuota_ingreso_filial"})
    if ya:
        print(f"Producto de ingreso filial: ya existe ({ya['nombre']}, S/ {ya.get('precio')}), no se toca.")
    elif probar:
        print("Producto de ingreso filial: se crearía «Cuota única de ingreso — filial», S/ 50, exonerada.")
    else:
        db.productos.insert_one({**FILIAL, "created_at": datetime.now(timezone.utc)})
        print("Producto de ingreso filial: creado.")
    c = db.convocatorias.find_one({"anio": "2026"})
    if not c:
        print("No hay Convocatoria 2026.")
    elif c.get("periodo_cuota"):
        print(f"Convocatoria 2026: la cuota anual de los admitidos ya es {c['periodo_cuota']}.")
    elif probar:
        print("Convocatoria 2026: se fijaría la cuota anual 2027 para los admitidos.")
    else:
        db.convocatorias.update_one({"_id": c["_id"]}, {"$set": {"periodo_cuota": "2027"}})
        print("Convocatoria 2026: cuota anual de los admitidos = 2027.")


if __name__ == "__main__":
    main("--probar" in sys.argv)
