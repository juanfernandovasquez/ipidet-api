"""Cruce banco ↔ comprobantes: qué señales del banco identifican a quien pagó, la búsqueda de los dos lados y ligar una
parte de un comprobante desde Bancos."""
import unittest

from bson import ObjectId

from tests import db, limpiar

from config import catalogos  # noqa: E402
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

    def test_varios_comprobantes_de_quien_pago(self):
        """Un abono de alguien con dos comprobantes por cruzar: si suman el abono se proponen juntos; si no, no falla."""
        otra = self.comp("F001-00031", "factura", 300.0, "2026-12-02", empresa="Zeta Inventada S.A.C.", ruc_empresa=RUC)
        s = bancos.sugerencias(self.mov(1300.0, f"EFECTIVO000{RUC}"), {})
        self.assertEqual({v["id"] for v in s[0]["vinculos"]}, {self.fac, otra})
        self.assertTrue(s[0]["fuerte"])
        self.assertFalse(any(len(x["vinculos"]) > 1 for x in bancos.sugerencias(self.mov(700.0, f"EFECTIVO000{RUC}"), {})))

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
        bancos.conciliar(str(lejos["_id"]), [], categoria=catalogos.get_catalogo("categorias_movimiento_banco")[0])
        self.assertTrue(cruce.abonos_para(self.bol, "", "555000")["movimientos"][0]["conciliado"])
        self.assertEqual(ingresos.por_depositar(db.comprobantes.find_one({"_id": ObjectId(self.bol)})), 500.0)

    def anotar(self, cid, filas, total):
        k = ingresos.limpiar_constancias(filas, total, "2026-12-20")
        db.comprobantes.update_one({"_id": ObjectId(cid)}, {"$set": {"constancias": k}})
        return k

    def ligado(self, m):
        return db.bancos_movimientos.find_one({"_id": m["_id"]})["conciliacion"]["estado"] == "conciliado"

    def test_constancia_se_liga_sola(self):
        self.anotar(self.bol, [{"operacion": "07123456"}], 500.0)
        otro_monto = self.mov(480.0, "TRANSF", "7123456")
        self.assertEqual(ingresos.ligar_constancias(self.bol), 0)   # la operación sin el mismo monto no basta
        self.assertFalse(self.ligado(otro_monto))
        m = self.mov(500.0, "TRANSF", "123456")                     # el estado de cuenta trae 6 dígitos
        self.assertTrue(bancos.sugerencias(m, {})[0]["por_llave"])
        self.assertEqual(ingresos.ligar_constancias(self.bol), 1)
        self.assertTrue(self.ligado(m))
        self.assertEqual(db.ingresos_depositos.find_one({"estado": "vigente"})["partes"][0]["comprobante_id"], self.bol)

    def test_constancia_al_cargar_el_banco(self):
        self.anotar(self.bol, [{"operacion": "7000031"}], 500.0)
        m = self.mov(500.0, "TRANSF", "7000031")
        self.assertEqual(bancos.auto_conciliar("x")["ligados"], 1)
        self.assertTrue(self.ligado(m))

    def test_constancias_partidas_y_compartidas(self):
        self.anotar(self.fac, [{"operacion": "7000041", "monto": 600}, {"operacion": "7000042", "monto": 400}], 1000.0)
        a, b = self.mov(600.0, "TRANSF", "7000041"), self.mov(400.0, "TRANSF", "7000042")
        self.assertEqual(ingresos.ligar_constancias(self.fac), 2)   # una factura en dos depósitos
        self.assertTrue(self.ligado(a) and self.ligado(b))
        self.anotar(self.bol, [{"operacion": "7000051"}], 500.0)
        m = self.mov(1000.0, "TRANSF", "7000051")
        self.assertEqual(ingresos.ligar_constancias(self.bol), 0)   # falta el otro comprobante de ese depósito
        k = self.anotar(self.otra, [{"operacion": "7000051"}], 500.0)
        self.assertIn("B001-00001", ingresos.constancia_repetida(k, self.otra))
        self.assertEqual(ingresos.ligar_constancias(self.otra), 1)
        self.assertTrue(self.ligado(m))

    def test_constancia_dudosa_o_borrador_no_se_liga(self):
        self.anotar(self.bol, [{"operacion": "7000061"}], 500.0)
        self.mov(500.0, "TRANSF", "7000061"), self.mov(500.0, "TRANSF", "9000061", "2026-12-24")
        self.assertEqual(ingresos.ligar_constancias(self.bol), 0)   # dos abonos con los mismos 6 dígitos y monto
        self.anotar(self.fac, [{"operacion": "7000071"}], 1000.0)
        db.comprobantes.update_one({"_id": ObjectId(self.fac)}, {"$set": {"estado": "pre_registrado"}})
        self.mov(1000.0, "TRANSF", "7000071")
        self.assertEqual(ingresos.ligar_constancias(self.fac), 0)

    def test_banco_de_origen(self):
        catalogos.set_catalogo("bancos", ["BCP", "Interbank", "BBVA", "Scotiabank", "Otro"])
        for desc, banco, igual in (("TRANSF.BCO.BBVA", "BBVA", True), ("BCO.INTEABONO PROVEEDO", "Interbank", True), ("BCO.SCOT", "Scotiabank", True),
                                   ("BCO.BBVA99999999", "BBVA", True), ("TRANSF.BCO.INTERBANK", "BBVA", False), ("BCO.CITI00373", "BBVA", None),
                                   ("BCO.CITI00373", "Otro", True), ("TRANSF.BCO.BBVA", "Otro", False), ("CH O/BCO00000007884910", "BBVA", None),
                                   ("EFECTIVO00000001234567", "BBVA", None), ("TRANSF.BCO.BBVA", "", None)):
            with self.subTest(desc=desc, banco=banco):
                self.assertIs(cruce.mismo_banco(desc, banco), igual)
        m = self.mov(500.0, "TRANSF.BCO.BBVA", "", "2026-12-21")       # dos comprobantes de 500: antes no se sabía cuál
        self.assertFalse(any(s["fuerte"] for s in bancos.sugerencias(m, {})))
        db.comprobantes.update_one({"_id": ObjectId(self.otra)}, {"$set": {"banco_origen": "BBVA"}})
        s = bancos.sugerencias(m, {})
        self.assertEqual((s[0]["vinculos"][0]["id"], s[0]["fuerte"]), (self.otra, True))
        self.assertFalse(s[0].get("por_llave"))                        # ayuda a elegir, no liga solo
        self.assertFalse(any(x["fuerte"] for x in s[1:]))
        db.comprobantes.update_one({"_id": ObjectId(self.bol)}, {"$set": {"banco_origen": "BBVA"}})
        self.assertFalse(any(x["fuerte"] for x in bancos.sugerencias(m, {})))   # dos del mismo banco: lo decide una persona

    def test_paga_el_asociado_y_pide_factura(self):
        """La factura sale con el RUC de su empresa, pero deposita él: vale el DNI del asociado (o admitido) de la línea."""
        self.comp("F001-00040", "factura", 640.0, "2026-12-20", empresa="Omega Inventada SAC", ruc_empresa="20666666661",
                  items=[{"member_id": "IPIDET-9001", "producto_nombre": "Cuota anual", "monto": 640.0}])
        self.assertEqual(self.primera(640.0, "EFECTIVO00000001234567"), ("F001-00040", True, 640.0))
        per = db.publico.insert_one({"nombre": "Eva", "apellido": "Supuesta", "email": "eva@example.com", "dni": "07654321"}).inserted_id
        pos = db.postulantes.insert_one({"prospecto_id": str(per), "etapa": "aprobado"}).inserted_id
        self.comp("F001-00041", "factura", 660.0, "2026-12-20", empresa="Omega Inventada SAC", ruc_empresa="20666666661",
                  items=[{"postulante_id": str(pos), "producto_nombre": "Cuota de ingreso", "monto": 660.0}])
        self.assertEqual(self.primera(660.0, "EFECTIVO00000007654321"), ("F001-00041", True, 660.0))

    def test_banco_de_origen_llega_al_pago(self):
        from webapp import db as pdb
        a, b = (db.payments.insert_one({"member_id": "IPIDET-9001", "periodo": p, "estado": "pagado", **k}).inserted_id
                for p, k in (("2026", {}), ("2025", {"banco_origen": "BCP"})))
        items = [{"member_id": "IPIDET-9001", "payment_id": str(x), "tipo_pago": "principal", "monto": 250.0, "tipo_producto": "cuota_anual"} for x in (a, b)]
        pdb.update_comprobante(self.bol, {"banco_origen": "BBVA"})
        ver = lambda: [db.payments.find_one({"_id": x})["banco_origen"] for x in (a, b)]  # noqa: E731
        pdb.sync_comprobante_to_payments(items, "B001-00001", "boleta", "2026-12-20", comprobante_id=self.bol)
        self.assertEqual(ver(), ["BBVA", "BCP"])                       # no pisa lo que ya estaba
        pdb.sync_comprobante_to_payments(items, "B001-00001", "boleta", "2026-12-20", comprobante_id=self.bol, corregido={"banco_origen"})
        self.assertEqual(ver(), ["BBVA", "BBVA"])

    def test_constancia_mal_escrita(self):
        for filas in ([{"operacion": "SUC"}], [{"operacion": "701", "monto": 600}, {"operacion": "702", "monto": 600}],
                      [{"operacion": "701", "monto": 1}, {"operacion": "701", "monto": 2}],
                      [{"operacion": "701", "monto": ""}, {"operacion": "702", "monto": 2}]):
            with self.subTest(filas), self.assertRaises(ValueError):
                ingresos.limpiar_constancias(filas, 1000.0)
        self.assertEqual(ingresos.limpiar_constancias([{"operacion": " "}], 1000.0), [])


if __name__ == "__main__":
    unittest.main()
