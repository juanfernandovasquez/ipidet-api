"""Lo conciliado sobre los movimientos previos (descarga Excel del BCP, N.º de operación de 7 dígitos) se conserva
cuando llega el estado de cuenta en PDF (solo los últimos 6 dígitos)."""
import unittest
from unittest import mock

from bson import ObjectId

from tests import db, limpiar

from webapp import bancos, bancos_bcp, ingresos  # noqa: E402

DESC = "ABONO TRANSFERENCIA DE PRUEBA"


class PrevioAEstado(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.comp = str(db.comprobantes.insert_one({
            "numero": "F001-9", "tipo": "factura", "estado": "emitido", "monto_total": 1000.0, "fecha_emision": "2026-03-10",
            "empresa": "EMPRESA INVENTADA SAC", "socios": [], "items": []}).inserted_id)
        self.eid = db.bancos_estados.insert_one({"banco": "BCP", "cuenta": "000-PRUEBA", "moneda": "PEN", "previo": True,
                                                 "desde": "2026-03-01", "hasta": "2026-03-15", "periodo": "2026-03",
                                                 "resumen": {}}).inserted_id

    def previo(self, fecha, monto, op, desc=DESC):
        return db.bancos_movimientos.insert_one({
            "estado_id": self.eid, "previo": True, "fecha": fecha, "monto": monto, "operacion": op, "descripcion": desc,
            "conciliacion": {"estado": "pendiente"}, "clave": f"previo|{fecha}|{op}", "cuenta": "000-PRUEBA"}).inserted_id

    def llega_el_pdf(self, movimientos):
        saldo, movs = 0.0, []
        for fecha, monto, op, desc in movimientos:
            saldo = round(saldo + monto, 2)
            movs.append({"fecha": fecha, "monto": monto, "operacion": op, "descripcion": desc, "saldo": saldo})
        datos = {"banco": "BCP", "cuenta": "000-PRUEBA", "moneda": "PEN", "desde": "2026-03-01", "hasta": "2026-03-31",
                 "resumen": {"saldo_anterior": 0.0, "saldo_final": saldo}, "abonos": saldo, "cargos": 0.0,
                 "saldos_verificados": True, "movimientos": movs}
        with mock.patch.object(bancos_bcp, "leer", return_value=datos):
            return bancos.cargar(b"pdf de prueba", "marzo.pdf", "prueba")

    def conciliar_depositos(self, ops_montos):
        deps = []
        for (mid, op, monto) in ops_montos:
            dep, _ = ingresos.registrar([{"comprobante_id": self.comp, "monto": monto}], "2026-03-11", op, "prueba")
            bancos.conciliar(str(mid), [{"tipo": "deposito", "id": str(dep["_id"])}], usuario="prueba")
            deps.append(dep)
        return deps

    def en_banco(self):
        doc = db.comprobantes.find_one({"_id": ObjectId(self.comp)})
        bancos.marcar_en_banco([doc], "comprobante")
        return doc["en_banco"]

    def test_se_conserva_con_operacion_de_6_digitos(self):
        m1, m2 = self.previo("2026-03-11", 600.0, "7111222"), self.previo("2026-03-12", 400.0, "7333444")
        deps = self.conciliar_depositos([(m1, "7111222", 600), (m2, "7333444", 400)])
        self.assertIsNotNone(self.en_banco())
        _, res = self.llega_el_pdf([("2026-03-11", 600.0, "111222", DESC), ("2026-03-12", 400.0, "333444", DESC)])
        self.assertEqual((res["confirmados"], res["nuevos"]), (2, 0))
        for mid, dep, op in ((m1, deps[0], "7111222"), (m2, deps[1], "7333444")):
            m = db.bancos_movimientos.find_one({"_id": mid})
            self.assertFalse(m["previo"])
            self.assertEqual(m["operacion"], op)               # conserva el número completo del Excel
            self.assertEqual(m["conciliacion"]["estado"], "conciliado")
            self.assertEqual([v["id"] for v in m["conciliacion"]["vinculos"]], [str(dep["_id"])])
        self.assertEqual(db.bancos_movimientos.count_documents({}), 2)   # nada duplicado
        self.assertIsNotNone(self.en_banco())

    def test_dos_abonos_iguales_no_se_cruzan(self):
        """Misma persona, mismo día, mismo monto y misma descripción: solo los distingue la operación. Cada uno
        conserva su depósito aunque el PDF los traiga en otro orden."""
        a, b = self.previo("2026-03-11", 500.0, "7111222"), self.previo("2026-03-11", 500.0, "7333444")
        dep_a, dep_b = self.conciliar_depositos([(a, "7111222", 500), (b, "7333444", 500)])
        _, res = self.llega_el_pdf([("2026-03-11", 500.0, "333444", DESC), ("2026-03-11", 500.0, "111222", DESC)])
        self.assertEqual((res["confirmados"], res["nuevos"]), (2, 0))
        for mid, dep, op in ((a, dep_a, "7111222"), (b, dep_b, "7333444")):
            m = db.bancos_movimientos.find_one({"_id": mid})
            self.assertEqual(m["operacion"], op)
            self.assertEqual([v["id"] for v in m["conciliacion"]["vinculos"]], [str(dep["_id"])])
        self.assertIsNotNone(self.en_banco())
        # Cada abono, por su llave, encuentra solo su depósito
        for mid, dep in ((a, dep_a), (b, dep_b)):
            bancos.desconciliar(str(mid))
        for mid, dep in ((a, dep_a), (b, dep_b)):
            m = db.bancos_movimientos.find_one({"_id": mid})
            llaves = [s for s in bancos.sugerencias(m, {}) if s.get("por_llave")]
            self.assertEqual([[v["id"] for v in s["vinculos"]] for s in llaves], [[str(dep["_id"])]])

    def test_descripcion_distinta_misma_operacion(self):
        """Si el PDF escribe la descripción distinto que el Excel, la operación (últimos 6) y el monto los unen."""
        m1 = self.previo("2026-03-11", 600.0, "7111222", desc="TRAN.CTAS.TERC.BM EMPRESA INV")
        self.conciliar_depositos([(m1, "7111222", 600)])
        _, res = self.llega_el_pdf([("2026-03-11", 600.0, "111222", "TRAN.CTAS.TERC.BM EMPRESA INVENTADA")])
        self.assertEqual((res["confirmados"], res["nuevos"]), (1, 0))
        m = db.bancos_movimientos.find_one({"_id": m1})
        self.assertEqual(m["conciliacion"]["estado"], "conciliado")
        self.assertFalse(m.get("no_en_estado"))


if __name__ == "__main__":
    unittest.main()
