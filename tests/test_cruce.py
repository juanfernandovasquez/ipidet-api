"""Cruce banco ↔ comprobantes: qué señales del banco identifican a quien pagó, la búsqueda de los dos lados y ligar una
parte de un comprobante desde Bancos."""
import unittest

from bson import ObjectId

from tests import db, limpiar

from webapp import bancos, cruce, ingresos  # noqa: E402

RUC = "20987654326"


class Cruce(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.n = 0
        db.members.insert_one({"member_id": "IPIDET-9001", "apellidos": "ÑAHUI PRUEBA", "nombres": "José", "dni": "01234567"})
        self.bol = self.comp("B001-00001", "boleta", 500.0, "2026-12-20", destinatario_nombre="José Ñahui Prueba", destinatario_dni="01234567",
                             socios=["IPIDET-9001"], items=[{"member_id": "IPIDET-9001", "producto_nombre": "Cuota anual 2027", "monto": 500.0}])
        self.fac = self.comp("F001-00002", "factura", 1000.0, "2026-12-01", empresa="Zeta Inventada S.A.C.", ruc_empresa=RUC)
        self.otra = self.comp("F001-00012", "factura", 500.0, "2026-12-22", empresa="Compañía Ficticia del Norte S.A.")
        self.cred = self.comp("F001-00020", "factura", 900.0, "2026-10-01", empresa="Crédito Supuesto SAC", cuotas_credito=[
            {"numero": 1, "monto": 450.0, "fecha_venc": "2026-11-01", "estado": "pendiente"},
            {"numero": 2, "monto": 450.0, "fecha_venc": "2026-12-01", "estado": "pendiente"}])

    def comp(self, numero, tipo, monto, fecha, **k):
        return str(db.comprobantes.insert_one({"numero": numero, "tipo": tipo, "estado": "emitido", "monto_total": monto,
                                               "fecha_emision": fecha, "socios": [], "items": [], **k}).inserted_id)

    def mov(self, monto, descripcion, operacion="", fecha="2026-12-23"):
        self.n += 1
        doc = {"estado_id": "x", "orden": self.n, "monto": monto, "fecha": fecha, "operacion": operacion, "descripcion": descripcion,
               "conciliacion": {"estado": "pendiente"}, "clave": str(self.n)}
        doc["_id"] = db.bancos_movimientos.insert_one(doc).inserted_id
        return doc

    def primera(self, *a, **k):
        s = bancos.sugerencias(self.mov(*a, **k), {})
        return (s[0]["vinculos"][0]["numero_doc"], s[0]["fuerte"], s[0]["vinculos"][0]["monto"]) if s else None

    def test_el_banco_dice_quien_pago(self):
        self.assertEqual(self.primera(500.0, "EFECTIVO00000001234567"), ("B001-00001", True, 500.0))      # DNI (con cero delante)
        self.assertEqual(self.primera(1000.0, f"EFECTIVO000{RUC}"), ("F001-00002", True, 1000.0))          # RUC
        self.assertEqual(self.primera(500.0, "DE COMPANIA FICTICIA D"), ("F001-00012", True, 500.0))       # nombre cortado
        self.assertEqual(self.primera(500.0, "0000000F00112 ZZZ"), ("F001-00012", True, 500.0))            # N.º de la factura
        self.assertEqual(self.primera(600.0, f"EFECTIVO000{RUC}"), ("F001-00002", True, 600.0))            # una parte
        self.assertEqual(self.primera(450.0, "DE CREDITO SUPUESTO SA")[:2], ("F001-00020", True))          # una cuota al crédito

    def test_solo_el_monto_no_es_una_sugerencia_firme(self):
        s = bancos.sugerencias(self.mov(500.0, "TRANSF.BCO.INVENTADO"), {})
        self.assertEqual({x["vinculos"][0]["numero_doc"] for x in s}, {"B001-00001", "F001-00012"})
        self.assertFalse(any(x["fuerte"] for x in s))
        self.assertFalse(any(x.get("por_llave") for x in s))   # nada de esto se liga solo
        self.assertEqual(cruce._nombre_coincide(["COMPAN"], ["Compañía Ficticia"]), 0)   # una palabra de muchas empresas

    def test_mismo_depositante(self):
        m = self.mov(500.0, "EFECTIVO00000077777777", "7000001")
        bancos.conciliar(str(m["_id"]), [{"tipo": "comprobante", "id": self.otra}], usuario="prueba")
        nueva = self.comp("F001-00030", "factura", 333.0, "2026-12-24", empresa="Compañía Ficticia del Norte S.A.")
        db.comprobantes.update_many({"_id": {"$in": [ObjectId(self.otra), ObjectId(nueva)]}}, {"$set": {"ruc_empresa": "20555555551"}})
        s = bancos.sugerencias(self.mov(333.0, "EFECTIVO00000077777777"), {})
        self.assertTrue(s[0]["fuerte"])
        self.assertIn("mismo depositante", s[0]["razones"][0])

    def test_buscar_desde_bancos(self):
        m = str(self.mov(500.0, "TRANSF.BCO.INVENTADO")["_id"])
        ver = lambda q: [r["numero_doc"] for r in bancos.buscar_registros(m, q) if "numero_doc" in r]  # noqa: E731
        self.assertEqual(len(ver("")), 5)                       # sin escribir: todo lo que falta cruzar (la de crédito, por cuota)
        self.assertEqual(set(ver("")[:2]), {"B001-00001", "F001-00012"})   # los del monto, primero
        for q in ("nahui jose", "01234567", "cuota 2027", "IPIDET-9001", "b001-1", "B00100001"):
            with self.subTest(q):
                self.assertEqual(ver(q), ["B001-00001"])
        self.assertEqual(ver(RUC), ["F001-00002"])
        self.assertEqual(ver("1,000"), ["F001-00002"])
        self.assertEqual(ver("zeta 1000"), ["F001-00002"])

    def test_pago_sin_fecha_ni_comprobante(self):
        db.payments.insert_one({"member_id": "IPIDET-9001", "periodo": "2026", "estado": "pagado", "monto_total": 500.0})
        db.payments.insert_one({"member_id": "IPIDET-9001", "periodo": "2025", "estado": "parcial", "monto_total": 500.0,
                                "pagos_parciales": [{"numero": 1, "monto": 200.0}]})
        r = bancos.buscar_registros(str(self.mov(200.0, "TRANSF")["_id"]), "nahui")
        self.assertIn("parcial", [x["tipo"] for x in r])

    def test_ligar_una_parte_y_luego_la_otra(self):
        m1, m2 = self.mov(600.0, "TRANSF", "7000011"), self.mov(400.0, "TRANSF", "7000012")
        liga = lambda m, monto, **k: bancos.conciliar(str(m["_id"]), [{"tipo": "comprobante", "id": self.fac, "monto": monto}], **k)  # noqa: E731
        with self.assertRaises(ValueError):
            liga(m1, 1000.0)                                    # no cuadra con el abono y no se dijo qué es la diferencia
        self.assertEqual(db.ingresos_depositos.count_documents({}), 0)
        liga(m1, 600.0)
        f = next(x for x in cruce.fichas(cruce.con_lote({})) if x["id"] == self.fac)
        self.assertEqual((f["falta"], f["libre"]), (400.0, True))
        self.assertIn("7000011", f["cruzado"][0])
        with self.assertRaises(ValueError):
            liga(self.mov(500.0, "TRANSF", "7000013"), 500.0)   # solo faltan 400
        liga(m2, 400.0)
        doc = db.comprobantes.find_one({"_id": ObjectId(self.fac)})
        bancos.marcar_en_banco([doc], "comprobante")
        self.assertTrue(doc["en_banco"])

    def test_varios_en_un_abono_y_cuota_al_credito(self):
        m = self.mov(950.0, "TRANSF", "7000021")
        bancos.conciliar(str(m["_id"]), [{"tipo": "comprobante", "id": self.bol, "monto": 500.0},
                                         {"tipo": "comprobante", "id": self.cred, "cuota": 2, "monto": 450.0}], usuario="prueba")
        cuotas = db.comprobantes.find_one({"_id": ObjectId(self.cred)})["cuotas_credito"]
        self.assertEqual([c["estado"] for c in cuotas], ["pendiente", "pagado"])   # el banco cobra justo esa cuota

    def test_sin_numero_de_operacion(self):
        m = self.mov(500.0, "TRANSF", "SUC")
        bancos.conciliar(str(m["_id"]), [{"tipo": "comprobante", "id": self.bol, "monto": 500.0}], usuario="prueba")
        self.assertEqual(db.bancos_movimientos.find_one({"_id": m["_id"]})["conciliacion"]["vinculos"][0]["tipo"], "comprobante")
        with self.assertRaises(ValueError) as e:
            bancos.conciliar(str(self.mov(300.0, "TRANSF", "SUC")["_id"]), [{"tipo": "comprobante", "id": self.fac, "monto": 300.0}])
        self.assertIn("N.º de operación", str(e.exception))

    def test_abonos_de_un_comprobante(self):
        self.mov(500.0, "TRANSF.BCO.INVENTADO", "7123456", "2026-12-21")
        self.mov(500.0, "EFECTIVO00000001234567", "7123999", "2026-10-02")
        lejos = self.mov(77.0, "DE OTRA GENTE", "7555000", "2026-03-15")
        ver = lambda q="": [m["operacion"] for m in cruce.abonos_para(self.bol, "", q)["movimientos"]]  # noqa: E731
        self.assertEqual(ver(), ["7123999", "7123456"])         # el DNI pesa más que la fecha
        self.assertEqual(ver("555000"), ["7555000"])            # por N.º de operación, aunque la fecha esté lejos
        self.assertEqual(ver("otra gente"), ["7555000"])
        self.assertEqual(ver("15/03"), ["7555000"])
        self.assertEqual(ver("77.00"), ["7555000"])
        self.assertEqual(ver("no existe"), [])
        bancos.conciliar(str(lejos["_id"]), [], categoria=__import__("config.catalogos", fromlist=["x"]).get_catalogo("categorias_movimiento_banco")[0])
        self.assertTrue(cruce.abonos_para(self.bol, "", "555000")["movimientos"][0]["conciliado"])
        self.assertEqual(ingresos.por_depositar(db.comprobantes.find_one({"_id": ObjectId(self.bol)})), 500.0)


if __name__ == "__main__":
    unittest.main()
