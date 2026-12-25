"""Guarda la categoría de cada socio según su cuota anual (regla del usuario, 2026-12-24): si su cuota es la de S/ 350
(cuota de provincia) es filial; si no, ordinario. Por llave: el producto de sus pagos (`producto_id` → tipo), nunca la
ubicación ni el nombre.

- Se mira la cuota de su año más reciente con algo pagado (pagado, parcial o fraccionamiento); si nunca pagó, la de su
  año más reciente que debe. Lo exonerado o «no aplica» no cuenta: no es una cuota que se cobre.
- No toca a quien tiene una categoría decidida a mano (`categoria_historial`) ni otros tipos (honorario…).
- Pisa un «ordinario» o «filial» guardado que contradiga su cuota: venían del formulario de la ficha, que ponía
  «ordinario» por defecto al guardar.
- Lista a quienes tienen cuotas distintas entre años (para revisarlos) y a quienes no tienen ninguna cuota que contar.

Idempotente. Uso: python migrate_categoria_por_cuota.py [--probar]"""
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

from config import catalogos
from webapp import db as pdb

PAGADO = ("pagado", "parcial", "fraccionamiento")
MOTIVO = "Según su cuota anual (S/ 350 = filial; otra = ordinario)"


def main(probar: bool) -> None:
    prods = {str(p["_id"]): p["tipo"] for p in pdb.productos_col.find({"tipo": {"$in": list(catalogos.TIPOS_CUOTA)}}, {"tipo": 1})}
    pagos = defaultdict(list)
    for p in pdb.payments_col.find({"producto_id": {"$in": list(prods)}}, {"member_id": 1, "periodo": 1, "estado": 1, "producto_id": 1}):
        pagos[p["member_id"]].append((str(p.get("periodo") or ""), p.get("estado"), prods[str(p["producto_id"])]))
    cuenta, revisar = Counter(), []
    for m in pdb.members_col.find({}, {"member_id": 1, "tipo_socio": 1, "categoria_historial": 1}):
        mid, guardada = m["member_id"], (m.get("tipo_socio") or "").strip().lower()
        if guardada not in ("", "ordinario", "filial"):
            cuenta[f"otro tipo ({guardada}): no se toca"] += 1
            continue
        if m.get("categoria_historial"):
            cuenta["categoría decidida a mano: no se toca"] += 1
            continue
        filas = sorted(pagos[mid], reverse=True)
        con_pago = [f for f in filas if f[1] in PAGADO]
        base = con_pago or [f for f in filas if f[1] in catalogos.ESTADOS_CON_DEUDA]
        if not base:
            cuenta["sin ninguna cuota que contar (exonerado, no aplica…): queda sin categoría"] += 1
            continue
        if len({f[2] for f in filas if f[1] in PAGADO + catalogos.ESTADOS_CON_DEUDA}) > 1:
            revisar.append((mid, [f"{f[0]} {f[1]} {f[2]}" for f in filas]))
        periodo, _, tipo = base[0]
        cat = pdb.CUOTA_CATEGORIA[tipo]
        if cat == guardada:
            cuenta[f"ya era {cat}"] += 1
            continue
        cuenta[f"{guardada or 'sin categoría'} → {cat} ({'por lo pagado' if con_pago else 'solo por lo que debe'})"] += 1
        if probar:
            continue
        pdb.members_col.update_one({"_id": m["_id"], "categoria_historial": {"$exists": False}}, {
            "$set": {"tipo_socio": cat},
            "$push": {"categoria_historial": {"de": guardada, "a": cat, "motivo": MOTIVO, "desde": periodo,
                                              "usuario": "migración", "fecha": datetime.now(timezone.utc)}}})
        if guardada:
            pdb.add_comentario(mid, f"Categoría: {guardada} → {cat}. {MOTIVO}: su cuota {periodo} es la de "
                                    f"{'provincia' if cat == 'filial' else 'Lima'}.")
    if not probar:
        catalogos.invalidar()
    for k, v in sorted(cuenta.items()):
        print(f"{v:5d}  {k}")
    if revisar:
        print(f"\nCon cuotas distintas entre años (se usó la del año más reciente con pago; revisar): {len(revisar)}")
        for mid, filas in revisar:
            print(f"  {mid}: {'; '.join(filas)}")
    if probar:
        print("\n(--probar: no se escribió nada)")


if __name__ == "__main__":
    main("--probar" in sys.argv)
