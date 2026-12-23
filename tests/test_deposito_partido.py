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

    def test_depositado_a_medias(self):
        d1, _ = ingresos.registrar([{"comprobante_id": self.comp, "monto": 600}], "2026-03-11", "111222", "prueba")
        m1 = self.mov(600.0, "2026-03-11", "111222")
        bancos.conciliar(str(m1["_id"]), [{"tipo": "deposito", "id": str(d1["_id"])}], usuario="prueba")
        self.assertIsNone(self.en_banco())          # faltan S/ 400 por depositar


if __name__ == "__main__":
    unittest.main()
