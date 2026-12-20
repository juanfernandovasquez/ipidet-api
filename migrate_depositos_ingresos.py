"""Forma los depósitos de ingresos de los abonos del banco que ya estaban conciliados con comprobantes o con pagos que
tienen comprobante (webapp/ingresos.py). Así cada comprobante muestra su N.º de operación. Idempotente: un abono ya
ligado a un depósito no se toca; uno sin N.º de operación o con algo sin comprobante queda como estaba.

    python migrate_depositos_ingresos.py --probar   # solo cuenta
    python migrate_depositos_ingresos.py
"""
import sys

from webapp import bancos


def main(probar: bool) -> None:
    hechos, saltados = 0, []
    for m in bancos.movimientos_col.find({"monto": {"$gt": 0}, "conciliacion.estado": "conciliado"}).sort("fecha", 1):
        c = m.get("conciliacion") or {}
        vinc = c.get("vinculos") or []
        if not vinc or any(v["tipo"] == "deposito" for v in vinc):
            continue
        from webapp import ingresos
        if not ingresos.operacion_valida(m.get("operacion")):
            saltados.append(f"{m['fecha']} {m['monto']:,.2f}: el banco no trae N.º de operación")
            continue
        regs = [bancos.registro(v["tipo"], v["id"], v.get("numero")) for v in vinc]
        if any(r is None for r in regs):
            saltados.append(f"{m['fecha']} {m['monto']:,.2f}: algo ligado ya no existe")
            continue
        partes = [bancos._comprobante_de(r) for r in regs]
        if any(p is None for p in partes):
            saltados.append(f"{m['fecha']} {m['monto']:,.2f}: algo ligado no tiene comprobante")
            continue
        print(f"{m['fecha']} op. {m['operacion']} S/ {m['monto']:,.2f} → depósito con {len(regs)} registro(s)"
              + (f", comisión ({c.get('categoria')})" if c.get("categoria") else ""))
        if not probar:
            bancos.deposito_desde_banco(m, regs, c.get("categoria") or "", c.get("usuario") or "migración",
                                        c.get("origen") or "manual")
        hechos += 1
    print(("Se formarían" if probar else "Formados"), hechos, "depósito(s).")
    for s in saltados:
        print("  sin cambio:", s)


if __name__ == "__main__":
    main("--probar" in sys.argv)
