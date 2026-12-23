"""Bancos sugiere lo mismo leyendo del lote (rápido) que consultando la base registro por registro."""
import unittest

from bson import ObjectId

from tests import db, limpiar

from webapp import bancos, bancos_bcp, bancos_lote  # noqa: E402


class Lote(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.n = 0
        prod = str(db.productos.insert_one({"nombre": "Cuota 2026", "tipo": "cuota_anual", "precio": 500.0, "periodo": "2026"}).inserted_id)
        for i in range(1, 5):
            db.members.insert_one({"member_id": f"IPIDET-900{i}", "apellidos": f"PRUEBA {i}", "nombres": "Ana", "dni": f"0000000{i}"})
        P = lambda i, **k: str(db.payments.insert_one({"member_id": f"IPIDET-900{i}", "periodo": "2026", "producto_id": prod, **k}).inserted_id)  # noqa: E731
        self.p1 = P(1, estado="pagado", fecha_pago="2026-03-10", operacion="0123456")
        P(2, estado="pagado", fecha_pago="2026-03-11")
        P(3, estado="fraccionamiento", cuotas=[{"numero": 1, "monto": 250.0, "estado": "pagado", "fecha_pago": "2026-03-09"},
                                               {"numero": 2, "monto": 250.0, "estado": "pendiente", "fecha_pago": None}])
        P(4, estado="parcial", monto_total=500.0, pagos_parciales=[{"numero": 1, "monto": 200.0, "fecha_pago": "2026-03-12"}])
        C = lambda n, **k: str(db.comprobantes.insert_one({"numero": n, "tipo": "boleta", "estado": "emitido", "monto_total": 500.0,  # noqa: E731
                                                           "fecha_emision": "2026-03-10", "socios": ["IPIDET-9001"], **k}).inserted_id)
        c1 = C("EB01-1", fecha_pago="", items=[{"payment_id": self.p1, "tipo_pago": "principal", "member_id": "IPIDET-9001", "monto": 500.0}])
        c2, c3 = C("EB01-2"), C("EB01-3")
        reservado = C("EB01-5")
        C("EB01-4", estado="anulado")
        C("", estado="pre_registrado")
        for op, partes in (("654321", [c2, c3]), ("654322", [c3])):
            db.ingresos_depositos.insert_one({"numero": int(op), "estado": "vigente", "operacion": op, "operacion_n": op, "fecha": "2026-03-10",
                                              "total": 1000.0, "comision": 0.0, "abono": 1000.0,
                                              "partes": [{"comprobante_id": c, "monto": 500.0} for c in partes]})
        db.web_ordenes.insert_one({"tipo": "cuota", "estado": "confirmada", "fecha_pago": "2026-03-10", "operacion": "0777888",
                                   "monto": 500.0, "email": "ana@example.com", "comprobante_id": c1})
        prov = str(db.proveedores.insert_one({"nombre": "Proveedor Inventado", "tipo": "empresa"}).inserted_id)
        E = lambda n, **k: str(db.egresos.insert_one({"numero": n, "concepto": f"Gasto {n}", "monto": 80.0, "proveedor_id": prov,  # noqa: E731
                                                      "fecha_documento": "2026-03-05", **k}).inserted_id)
        E(1, estado="pagado", fecha_pago="2026-03-10")
        E(2, estado="aprobado", fecha_pago=None)
        E(3, estado="pagado")
        E(4, estado="anulado", fecha_pago="2026-03-10")
        pago = ObjectId()
        ids = [E(5, estado="pagado", fecha_pago="2026-03-10", pago_id=str(pago)), E(6, estado="pagado", pago_id=str(pago))]
        db.egresos_pagos.insert_one({"_id": pago, "numero": 1, "estado": "vigente", "fecha": "2026-01-02", "operacion": "555666",
                                     "operacion_n": "555666", "egreso_ids": ids, "total": 160.0, "comision": 0.0})
        # Un movimiento ya conciliado reserva su clave: no se vuelve a ofrecer
        self.mov(500.0, "2026-03-11", "", claves=[f"comprobante:{reservado}"])

    def mov(self, monto, fecha, operacion, **k):
        self.n += 1
        doc = {"estado_id": "x", "orden": self.n, "monto": monto, "fecha": fecha, "operacion": operacion,
               "descripcion": k.pop("descripcion", "MOVIMIENTO DE PRUEBA"), "conciliacion": {"estado": "pendiente"}, "clave": str(self.n), **k}
        doc["_id"] = db.bancos_movimientos.insert_one(doc).inserted_id
        return doc

    def test_mismas_sugerencias(self):
        self.assertEqual(bancos_bcp.normal_operacion("0123456"), "123456")
        casos = {"cuota completa": (500.0, "2026-03-10", "123456"), "sin operación": (500.0, "2026-03-12", ""),
                 "cuota": (250.0, "2026-03-09", ""), "parcial": (200.0, "2026-03-12", ""), "depósito": (1000.0, "2026-03-10", "654321"),
                 "pedido web": (500.0, "2026-05-20", "777888"), "egreso": (-80.0, "2026-03-10", ""),
                 "pago de egresos por operación": (-160.0, "2026-03-20", "555666"), "nada": (3.0, "2025-01-01", "")}
        con_algo = 0
        for nombre, (monto, fecha, op) in casos.items():
            with self.subTest(nombre):
                m = self.mov(monto, fecha, op)
                base, lote = bancos.sugerencias(m, {}), bancos.sugerencias(m, {"lote": bancos_lote.Lote()})
                self.assertEqual([self.plana(s) for s in base], [self.plana(s) for s in lote])
                con_algo += bool(base)
        self.assertEqual(con_algo, len(casos) - 1)   # todos menos «nada»

    def test_mismos_candidatos(self):
        for monto in (500.0, -80.0):
            m = self.mov(monto, "2026-03-10", "")
            ver = lambda cache: sorted(r["clave"] for r in bancos._candidatos(m, None, cache))  # noqa: E731
            self.assertEqual(ver({}), ver({"lote": bancos_lote.Lote()}))

    @staticmethod
    def plana(s):
        return s["puntaje"], s["diferencia"], s.get("por_llave"), tuple(s["razones"]), tuple(v["clave"] for v in s["vinculos"])

    def test_por_llave_se_liga_una_sola_vez(self):
        eid = db.bancos_estados.insert_one({"desde": "2026-03-01", "hasta": "2026-03-31"}).inserted_id
        for _ in range(2):
            m = self.mov(-160.0, "2026-03-20", "555666")
            db.bancos_movimientos.update_one({"_id": m["_id"]}, {"$set": {"estado_id": eid}})
        self.assertEqual(bancos.auto_conciliar(eid)["ligados"], 1)


if __name__ == "__main__":
    unittest.main()
