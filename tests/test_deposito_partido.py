"""Una factura pagada en dos depósitos del banco: cada depósito lleva su parte y se liga por su N.º de operación; la
factura figura «en el banco» solo cuando las dos partes están conciliadas."""
import unittest

from tests import db, limpiar

from webapp import bancos, ingresos  # noqa: E402


class DepositoPartido(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.comp = str(db.comprobantes.insert_one({
            "numero": "F001-9", "tipo": "factura", "estado": "emitido", "monto_total": 1000.0, "fecha_emision": "2026-03-10",
            "empresa": "EMPRESA INVENTADA SAC", "socios": [], "items": []}).inserted_id)
        self.n = 0

    def mov(self, monto, fecha, operacion):
        self.n += 1
        doc = {"estado_id": "x", "orden": self.n, "monto": monto, "fecha": fecha, "operacion": operacion,
               "descripcion": "ABONO DE PRUEBA", "conciliacion": {"estado": "pendiente"}, "clave": str(self.n)}
        doc["_id"] = db.bancos_movimientos.insert_one(doc).inserted_id
        return doc

    def en_banco(self):
        doc = db.comprobantes.find_one({"_id": __import__("bson").ObjectId(self.comp)})
        bancos.marcar_en_banco([doc], "comprobante")
        return doc["en_banco"]

    def test_dos_depositos_una_factura(self):
        d1, _ = ingresos.registrar([{"comprobante_id": self.comp, "monto": 600}], "2026-03-11", "111222", "prueba")
        with self.assertRaises(ValueError):   # no se puede depositar más de lo que vale
            ingresos.registrar([{"comprobante_id": self.comp, "monto": 500}], "2026-03-12", "333444", "prueba")
        d2, _ = ingresos.registrar([{"comprobante_id": self.comp, "monto": 400}], "2026-03-12", "333444", "prueba")
        self.assertEqual(ingresos.por_depositar(db.comprobantes.find_one({"numero": "F001-9"})), 0)

        m1, m2 = self.mov(600.0, "2026-03-11", "111222"), self.mov(400.0, "2026-03-12", "333444")
        # Cada abono encuentra su depósito por la operación y el monto exacto (llave), nunca la factura entera
        for m, dep in ((m1, d1), (m2, d2)):
            llaves = [s for s in bancos.sugerencias(m, {}) if s.get("por_llave")]
            self.assertEqual(len(llaves), 1)
            self.assertEqual([v["id"] for v in llaves[0]["vinculos"]], [str(dep["_id"])])
            self.assertLess(abs(llaves[0]["diferencia"]), bancos.TOLERANCIA)

        bancos.conciliar(str(m1["_id"]), [{"tipo": "deposito", "id": str(d1["_id"])}], usuario="prueba")
        self.assertIsNone(self.en_banco())          # falta la segunda parte
        bancos.conciliar(str(m2["_id"]), [{"tipo": "deposito", "id": str(d2["_id"])}], usuario="prueba")
        self.assertEqual(self.en_banco()["fecha"], "2026-03-12")   # la fecha del último depósito

    def test_al_registrar_se_liga_solo_y_no_se_suma_a_otro(self):
        """El abono ya está en el banco: registrar el depósito en Comprobantes lo liga en el acto, y no deja sumar a esa
        operación un comprobante que no cabe en lo que entró al banco."""
        m1, m2 = self.mov(600.0, "2026-03-11", "7111222"), self.mov(400.0, "2026-03-12", "7333444")
        d1, _ = ingresos.registrar([{"comprobante_id": self.comp, "monto": 600}], "2026-03-11", "111222", "prueba")
        self.assertEqual(bancos.ligar_operacion(d1["operacion"], d1["fecha"]), 1)
        self.assertEqual(db.bancos_movimientos.find_one({"_id": m1["_id"]})["conciliacion"]["estado"], "conciliado")
        otro = str(db.comprobantes.insert_one({"numero": "F001-10", "tipo": "factura", "estado": "emitido", "monto_total": 400.0,
                                               "fecha_emision": "2026-03-10", "socios": [], "items": []}).inserted_id)
        with self.assertRaises(ValueError) as e:   # 600 + 400 no entra en un abono de 600
            ingresos.registrar([{"comprobante_id": otro, "monto": 400}], "2026-03-11", "7111222", "prueba")
        self.assertIn("600.00", str(e.exception))
        d2, _ = ingresos.registrar([{"comprobante_id": self.comp, "monto": 400}], "2026-03-12", "7333444", "prueba")
        self.assertEqual(bancos.ligar_operacion(d2["operacion"], d2["fecha"]), 1)
        self.assertEqual(self.en_banco()["fecha"], "2026-03-12")
        self.assertEqual(db.bancos_movimientos.find_one({"_id": m2["_id"]})["conciliacion"]["vinculos"][0]["id"], str(d2["_id"]))

    def test_quitar_en_bancos_deshace_el_deposito_que_formo(self):
        m = self.mov(1000.0, "2026-03-11", "7555666")
        bancos.conciliar(str(m["_id"]), [{"tipo": "comprobante", "id": self.comp}], usuario="prueba")
        dep = db.ingresos_depositos.find_one({"partes.comprobante_id": self.comp, "estado": "vigente"})
        self.assertEqual((dep["origen"], dep["movimiento_id"]), ("banco", str(m["_id"])))
        bancos.desconciliar(str(m["_id"]))
        self.assertTrue(ingresos.deshacer_de_banco(str(dep["_id"]), str(m["_id"]), "prueba"))
        self.assertEqual(db.ingresos_depositos.count_documents({"partes.comprobante_id": self.comp, "estado": "vigente"}), 0)
        self.assertEqual(ingresos.por_depositar(db.comprobantes.find_one({"numero": "F001-9"})), 1000.0)

    def test_depositado_a_medias(self):
        d1, _ = ingresos.registrar([{"comprobante_id": self.comp, "monto": 600}], "2026-03-11", "111222", "prueba")
        m1 = self.mov(600.0, "2026-03-11", "111222")
        bancos.conciliar(str(m1["_id"]), [{"tipo": "deposito", "id": str(d1["_id"])}], usuario="prueba")
        self.assertIsNone(self.en_banco())          # faltan S/ 400 por depositar


if __name__ == "__main__":
    unittest.main()
