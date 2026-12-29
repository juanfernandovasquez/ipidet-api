"""Ligar en Bancos el abono de una factura al crédito la deja cobrada; quitarlo la devuelve a pendiente."""
import unittest

from bson import ObjectId

from tests import db, limpiar

from webapp import bancos, db as pdb, ingresos  # noqa: E402
import migrate_creditos_segun_banco as migrar  # noqa: E402


class CreditoYBanco(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.pago = str(db.payments.insert_one({"member_id": "IPIDET-0001", "periodo": "2026", "estado": "debe"}).inserted_id)
        self.n = 0

    def factura(self, montos, **extra):
        return str(db.comprobantes.insert_one({
            "numero": "E001-9", "tipo": "factura", "estado": "emitido", "monto_total": sum(montos), "fecha_emision": "2026-03-01",
            "empresa": "EMPRESA INVENTADA SAC", "estado_credito": "pendiente", "fecha_vencimiento": "2026-05-30",
            "cuotas_credito": [{"numero": i, "monto": m, "fecha_venc": f"2026-0{3 + i}-30", "estado": "pendiente", "fecha_pago": ""}
                               for i, m in enumerate(montos, 1)],
            "items": [{"member_id": "IPIDET-0001", "monto": sum(montos), "payment_id": self.pago, "tipo_pago": "principal"}],
            **extra}).inserted_id)

    def mov(self, monto, operacion, fecha="2026-03-11"):
        self.n += 1
        return str(db.bancos_movimientos.insert_one({
            "estado_id": "x", "orden": self.n, "monto": monto, "fecha": fecha, "operacion": operacion, "descripcion": "ABONO",
            "conciliacion": {"estado": "pendiente"}, "clave": str(self.n)}).inserted_id)

    def ver(self, cid):
        c = db.comprobantes.find_one({"_id": ObjectId(cid)})
        p = db.payments.find_one({"_id": ObjectId(self.pago)})
        return c["estado_credito"], [q["estado"] for q in c["cuotas_credito"]], p["estado"], p.get("fecha_pago")

    def test_ligar_la_factura_la_cobra_y_quitarla_la_devuelve(self):
        for operacion in ("111222", "SUC"):   # con y sin N.º de operación (sin él no se forma depósito)
            with self.subTest(operacion):
                self.setUp()
                f, m = self.factura([780.0], fecha_pago="2026-04-30"), self.mov(780.0, operacion)
                bancos.conciliar(m, [{"tipo": "comprobante", "id": f}], usuario="prueba")
                self.assertEqual(self.ver(f), ("cobrado", ["pagado"], "pagado", "2026-03-11"))
                self.assertEqual(db.comprobantes.find_one()["fecha_pago"], "2026-03-11")   # la del banco, no la del vencimiento
                bancos.desconciliar(m, "prueba")
                self.assertEqual(self.ver(f)[:3], ("pendiente", ["pendiente"], "debe"))

    def test_registrar_la_operacion_en_comprobantes_tambien(self):
        f = self.factura([780.0])
        self.mov(780.0, "111222")
        ingresos.registrar([{"comprobante_id": f, "cuota": 1}], "2026-03-11", "111222", "prueba")
        self.assertEqual(self.ver(f)[0], "pendiente")   # aún no está ligado con el banco
        self.assertEqual(bancos.ligar_operacion("111222", "2026-03-11"), 1)
        self.assertEqual(self.ver(f)[:3], ("cobrado", ["pagado"], "pagado"))

    def test_varias_cuotas_y_pagos_en_partes(self):
        f = self.factura([500.0, 280.0])
        for op, cuota, monto, fecha, esperado in (("111111", 1, 300, "2026-03-11", ["pendiente", "pendiente"]),
                                                  ("222222", 1, 200, "2026-03-12", ["pagado", "pendiente"]),
                                                  ("333333", 2, 280, "2026-03-13", ["pagado", "pagado"])):
            self.mov(float(monto), op, fecha)
            ingresos.registrar([{"comprobante_id": f, "cuota": cuota, "monto": monto}], fecha, op, "prueba")
            self.assertEqual(bancos.ligar_operacion(op, fecha), 1)
            self.assertEqual(self.ver(f)[1], esperado)
        self.assertEqual(self.ver(f), ("cobrado", ["pagado", "pagado"], "pagado", "2026-03-13"))

    def test_lo_cobrado_a_mano_no_se_toca(self):
        f, m = self.factura([780.0]), self.mov(780.0, "111222")
        pdb.cobrar_cuota_credito(f, 1, "2026-03-09")
        bancos.conciliar(m, [{"tipo": "comprobante", "id": f}], usuario="prueba")
        self.assertEqual(self.ver(f)[3], "2026-03-09")
        bancos.desconciliar(m, "prueba")
        self.assertEqual(self.ver(f)[:3], ("cobrado", ["pagado"], "pagado"))

    def test_migracion(self):
        f, m = self.factura([780.0]), self.mov(780.0, "111222")
        bancos.conciliar(m, [{"tipo": "comprobante", "id": f}], usuario="prueba")
        db.comprobantes.update_one({}, {"$set": {"estado_credito": "pendiente", "cuotas_credito.0.estado": "pendiente"},
                                        "$unset": {"cuotas_credito.0.por_banco": ""}})   # como quedaba antes
        self.assertEqual(migrar.poner_al_dia(True), ["E001-9"])
        self.assertEqual(self.ver(f)[0], "pendiente")
        self.assertEqual(migrar.poner_al_dia(False), ["E001-9"])
        self.assertEqual(self.ver(f)[0], "cobrado")
        self.assertEqual(migrar.poner_al_dia(False), [])


if __name__ == "__main__":
    unittest.main()
