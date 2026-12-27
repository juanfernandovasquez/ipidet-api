"""Ventas con tarjeta y depósitos de Niubiz: el grupo completo se propone (nunca se liga solo), el ID de Niubiz liga solo."""
import unittest
from unittest import mock

from bson import ObjectId

from tests import db, limpiar

from webapp import bancos, bancos_lote, bancos_niubiz, tarjetas  # noqa: E402

ABONO = "DE COMPANIA PERUANA DE"


class Tarjetas(unittest.TestCase):
    def setUp(self):
        limpiar()
        from config import catalogos
        db.config.insert_one({"_id": "categorias_movimiento_banco", "valores": ["Comisión de tarjetas (Niubiz)"]})
        catalogos.invalidar()
        self.prod = str(db.productos.insert_one({"nombre": "Cuota 2026", "tipo": "cuota_anual", "precio": 500.0, "periodo": "2026"}).inserted_id)
        self.n = 0
        self.eid = db.bancos_estados.insert_one({"desde": "2026-12-01", "hasta": "2026-12-31", "cuenta": "1", "periodo": "2026-12"}).inserted_id

    def socio(self):
        self.n += 1
        mid = f"IPIDET-90{self.n:02d}"
        db.members.insert_one({"member_id": mid, "apellidos": f"PRUEBA {self.n}", "nombres": "Ana"})
        return mid

    def web(self, dia, tid, marca="visa", estado="emitido"):
        """Pedido web pagado con tarjeta: su pago en Cobranzas y su comprobante, como los deja la plataforma."""
        mid, oid = self.socio(), ObjectId()
        pid = str(db.payments.insert_one({"member_id": mid, "periodo": "2026", "producto_id": self.prod, "estado": "pagado",
                                          "fecha_pago": f"2026-12-{dia}", "medio_pago": "Niubiz"}).inserted_id)
        cid = str(db.comprobantes.insert_one({"numero": f"B001-{self.n}" if estado == "emitido" else "", "tipo": "boleta", "estado": estado,
                                              "monto_total": 500.0, "fecha_emision": f"2026-12-{dia}", "items": [
                                                  {"payment_id": pid, "tipo_pago": "principal", "orden_id": str(oid), "monto": 500.0}]}).inserted_id)
        db.web_ordenes.insert_one({"_id": oid, "tipo": "cuota", "estado": "confirmada", "monto": 500.0, "payment_id": pid, "member_id": mid,
                                   "pago_aplicado": {"tipo_pago": "principal"}, "nombre": f"Ana {self.n}", "descripcion": "Cuota 2026",
                                   "fecha_pago": f"2026-12-{dia}", "medio_pago": "Niubiz", "comprobante_id": cid,
                                   "pasarela": {"estado": "autorizada", "ambiente": "produccion", "transaccion": tid, "marca": marca,
                                                "tarjeta": "411111******1111", "fecha": f"2612{dia}101500"}})
        return str(oid)

    def cuota(self, dia, operacion=None):
        return str(db.payments.insert_one({"member_id": self.socio(), "periodo": "2026", "producto_id": self.prod, "estado": "fraccionamiento",
                                           "cuotas": [{"numero": 1, "monto": 200.0, "estado": "pagado", "fecha_pago": f"2026-12-{dia}",
                                                       "medio_pago": "Niubiz", "operacion": operacion},
                                                      {"numero": 2, "monto": 300.0, "estado": "pendiente"}]}).inserted_id)

    def mov(self, monto, dia, op="0840001"):
        return {"_id": (i := db.bancos_movimientos.insert_one({
            "estado_id": self.eid, "orden": 1, "monto": monto, "fecha": f"2026-12-{dia}", "operacion": op, "descripcion": ABONO,
            "conciliacion": {"estado": "pendiente"}, "clave": f"{op}|{monto}"}).inserted_id), **db.bancos_movimientos.find_one({"_id": i})}

    def aviso(self, ventas, dia, comision):
        a = {"fecha": f"2026-12-{dia}", "ventas_de": "día anterior", "ventas": ventas, "comision": comision, "igv": 0.0, "cargo_anterior": 0.0,
             "abonado": round(ventas - comision, 2), "codigo_comercio": "1", "fuente": "niubiz"}
        db.bancos_avisos.insert_one({**a, "clave": bancos_niubiz.clave_aviso(a)})

    def reporte(self, dia, deposito, ventas, abonado):
        """Depósito del reporte de Niubiz en Línea; ventas = [(ID de operación, importe)]."""
        for tid, imp in ventas:
            db.bancos_niubiz_ops.insert_one({"clave": f"venta|{tid}", "es_venta": True, "id_operacion": tid, "importe": imp, "comision": -imp * .04,
                                             "igv": 0.0, "marca": "VI", "fecha_operacion": f"2026-12-{dia}", "fecha_deposito": f"2026-12-{deposito}"})
        total = sum(i for _, i in ventas)
        db.bancos_avisos.insert_one({"clave": f"niubiz_portal|1|2026-12-{deposito}", "fuente": "niubiz_portal", "fecha": f"2026-12-{deposito}",
                                     "ventas_de": "", "ventas": total, "comision": round(total - abonado, 2), "igv": 0.0, "cargo_anterior": 0.0,
                                     "abonado": abonado, "detalle": [{"id_operacion": t, "importe": i, "fecha": f"2026-12-{dia}"} for t, i in ventas]})

    def estados(self):
        return {v["id_niubiz"] or v["registro"]["clave"]: v["estado"] for v in tarjetas.ventas({"lote": bancos_lote.Lote()})}

    def conciliado(self, m):
        return db.bancos_movimientos.find_one({"_id": m["_id"]})["conciliacion"]["estado"] == "conciliado"

    def test_grupo_completo_de_siete_ventas_un_clic(self):
        ordenes = [self.web("21", f"T{i}") for i in range(6)]
        self.cuota("21")
        self.web("22", "MANIANA")                      # del día del abono: va en el siguiente
        self.aviso(3200.0, "22", 128.0)
        m = self.mov(3072.0, "22")
        self.assertEqual(bancos.auto_conciliar(self.eid)["ligados"], 0)   # sin ID de todas: nunca se liga solo
        s = bancos.sugerencias(m, {"lote": bancos_lote.Lote()})
        self.assertEqual(len(s), 1)
        self.assertEqual(len(s[0]["vinculos"]), 7)
        self.assertEqual(s[0]["diferencia"], 128.0)
        self.assertEqual({v["id"] for v in s[0]["vinculos"] if v["tipo"] == "orden"}, set(ordenes))
        bancos.conciliar(str(m["_id"]), [{k: v.get(k) for k in ("tipo", "id", "numero")} for v in s[0]["vinculos"]],
                         categoria=s[0]["categoria"], usuario="prueba")
        e = self.estados()
        self.assertEqual([e[f"T{i}"] for i in range(6)], ["conciliada"] * 6)
        self.assertEqual(e["MANIANA"], "por_abonar")

    def test_conciliar_pedidos_web_forma_el_deposito_y_se_ve_en_pagos_web(self):
        oid = self.web("21", "T1")
        self.aviso(500.0, "22", 20.0)
        m = self.mov(480.0, "22")
        bancos.conciliar(str(m["_id"]), [{"tipo": "orden", "id": oid}], categoria="Comisión de tarjetas (Niubiz)", usuario="prueba")
        dep = db.ingresos_depositos.find_one({"estado": "vigente"})
        self.assertEqual((dep["total"], dep["comision"], dep["abono"]), (500.0, 20.0, 480.0))
        o = db.web_ordenes.find_one({})
        bancos.marcar_en_banco([o], "orden")
        self.assertEqual(o["en_banco"]["fecha"], "2026-12-22")
        self.assertEqual(self.estados(), {"T1": "conciliada"})

    def test_borrador_queda_ligado_sin_deposito(self):
        oid = self.web("21", "T1", estado="pre_registrado")
        m = self.mov(480.0, "22")
        bancos.conciliar(str(m["_id"]), [{"tipo": "orden", "id": oid}], categoria="Comisión de tarjetas (Niubiz)", usuario="prueba")
        self.assertEqual(db.ingresos_depositos.count_documents({}), 0)
        self.assertEqual(self.estados(), {"T1": "conciliada"})

    def test_no_propone_si_el_grupo_no_suma(self):
        self.web("21", "T1"), self.web("21", "T2")
        self.aviso(700.0, "22", 28.0)
        self.assertEqual(bancos.sugerencias(self.mov(672.0, "22"), {}), [])

    def test_fin_de_semana_y_otras_redes(self):
        self.web("18", "V"), self.web("19", "S"), self.web("19", "AX", marca="amex"), self.web("20", "D")
        cache = {"lote": bancos_lote.Lote()}
        self.assertEqual({v["id_niubiz"] for v in tarjetas.grupo_de("2026-12-21", cache, total=1500.0)}, {"V", "S", "D"})
        self.assertEqual({v["id_niubiz"] for v in tarjetas.grupo_de("2026-12-21", cache, total=500.0)}, {"D"})
        self.assertEqual(tarjetas.esperado("2026-12-19"), "2026-12-21")

    def test_sin_aviso_solo_si_hay_un_grupo_posible(self):
        self.reporte("01", "03", [("VIEJA", 500.0)], 480.0)     # de aquí sale la comisión habitual (4 %)
        self.web("20", "A"), self.web("21", "B")
        cache = {"lote": bancos_lote.Lote()}
        self.assertEqual({v["id_niubiz"] for v in tarjetas.grupo_de("2026-12-22", cache, abono=479.5)}, {"B"})
        self.assertEqual(tarjetas.grupo_de("2026-12-22", cache, abono=430.0), [])

    def test_reporte_liga_solo_por_id(self):
        self.web("21", "T1")
        self.cuota("21", operacion="T2")                        # cobro fuera de la web con su ID de Niubiz anotado
        self.reporte("21", "23", [("T1", 500.0), ("T2", 200.0)], 672.0)
        m = self.mov(672.0, "22")
        self.assertEqual(bancos.auto_conciliar(self.eid)["ligados"], 1)
        self.assertTrue(self.conciliado(m))
        self.assertEqual(set(self.estados().values()), {"conciliada"})

    def test_reporte_con_una_venta_sin_id_se_propone(self):
        self.web("21", "T1")
        self.cuota("21")
        self.reporte("21", "23", [("T1", 500.0), ("T2", 200.0)], 672.0)
        m = self.mov(672.0, "22")
        self.assertEqual(bancos.auto_conciliar(self.eid)["ligados"], 0)
        s = bancos.sugerencias(m, {"lote": bancos_lote.Lote()})
        self.assertEqual((len(s), len(s[0]["vinculos"]), s[0].get("por_llave")), (1, 2, None))
        self.cuota("21")                                        # dos cobros iguales sin ID: ya no se propone
        self.assertEqual(bancos.sugerencias(m, {"lote": bancos_lote.Lote()}), [])

    def test_atrasada_solo_si_el_banco_esta_cargado(self):
        self.web("14", "T1")
        ver = lambda: tarjetas.ventas({"lote": bancos_lote.Lote()})[0]["atrasada"]  # noqa: E731
        with mock.patch.object(tarjetas, "_hoy", return_value="2026-12-26"):
            self.assertTrue(ver())
            db.bancos_estados.update_one({"_id": self.eid}, {"$set": {"hasta": "2026-12-15"}})
            self.assertFalse(ver())

    def test_reporte_que_contradice_lo_ligado(self):
        a = self.web("21", "T1")
        self.web("21", "T2")
        m = self.mov(480.0, "22")
        bancos.conciliar(str(m["_id"]), [{"tipo": "orden", "id": a}], categoria="Comisión de tarjetas (Niubiz)", usuario="prueba")
        self.reporte("21", "23", [("T2", 500.0)], 480.0)
        db.bancos_avisos.update_one({}, {"$set": {"movimiento_id": str(m["_id"])}})
        filas = bancos_niubiz.lista("2026")["filas"]
        tarjetas.cuenta(filas)
        self.assertEqual([v["id_niubiz"] for v in filas[0]["no_coinciden"]], ["T2"])


if __name__ == "__main__":
    unittest.main()
