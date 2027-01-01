"""Elegir el año en el Inicio, Cobranzas y el padrón: al empezar un año nuevo, los anteriores siguen a la vista."""
import unittest
from unittest import mock

import tests  # noqa: F401  (base temporal)

from config import catalogos
from config.mongo_client import db
from webapp import inicio
from webapp import db as pdb


class ElegirAnio(unittest.TestCase):
    def setUp(self):
        for col in ("members", "payments", "productos"):
            db[col].delete_many({})
        pid = str(db.productos.insert_one({"nombre": "Cuota", "tipo": "cuota_anual", "precio": 100.0, "activo": True}).inserted_id)
        for i in range(1, 4):
            db.members.insert_one({"member_id": f"IPIDET-910{i}", "apellidos": f"PRUEBA{i}", "nombres": "Ana", "estado": "activo", "emails": []})
        for mid, per, estado in (("1", "2025", "debe"), ("1", "2026", "pagado"), ("2", "2025", "pagado"), ("2", "2026", "debe"), ("3", "2027", "pagado")):
            db.payments.insert_one({"member_id": f"IPIDET-910{mid}", "periodo": per, "estado": estado, "producto_id": pid})
        catalogos.invalidar()
        inicio._cache.clear()
        p = mock.patch.object(catalogos, "get_periodo_actual", lambda: "2027")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(catalogos.invalidar)
        self.addCleanup(inicio._cache.clear)

    def test_cobranzas_muestra_todos_los_anios_y_filtra_cada_uno(self):
        filas, total = pdb.get_payments_grouped()
        self.assertEqual((total, list(filas[0]["pagos"])), (3, ["2025", "2026", "2027"]))
        ids = lambda **f: [x["member_id"] for x in pdb.get_payments_grouped(**f)[0]]
        self.assertEqual(ids(estados={"2025": "debe"}), ["IPIDET-9101"])
        self.assertEqual(ids(estados={"2025": "pagado", "2026": "debe"}), ["IPIDET-9102"])

    def test_inicio_por_anio(self):
        c = {a: inicio.calcular(anio=a)["cobranza"] for a in ("2025", "2026", "2027")}
        self.assertEqual({a: (x["periodo"], x["pagados"], x["cobrables"]) for a, x in c.items()},
                         {"2025": ("2025", 1, 2), "2026": ("2026", 1, 2), "2027": ("2027", 1, 1)})
        self.assertEqual((c["2027"]["sin_cobro"], c["2027"]["faltan"]), (2, None))   # 1 de 1 no es «todos al día»
        self.assertEqual(inicio.calcular()["anio"], "2027")
        self.assertEqual(inicio.calcular(anio="1999")["anio"], "2027")              # un año inventado no rompe nada
        self.assertEqual(inicio.calcular()["anios"], ["2025", "2026", "2027"])

    def test_padron_cuota_del_anio(self):
        self.assertEqual([m["member_id"] for m in pdb.get_members(pago="debe", anio="2025")[0]], ["IPIDET-9101"])
        self.assertEqual([m["member_id"] for m in pdb.get_members(pago="pagado")[0]], ["IPIDET-9103"])
        self.assertEqual([m["member_id"] for m in pdb.get_members_export(pago="debe", anio="2026")], ["IPIDET-9102"])


if __name__ == "__main__":
    unittest.main()
