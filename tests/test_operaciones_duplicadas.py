"""Una operación del banco no se usa dos veces, y los mismos 6 dígitos de otro año son otra operación. Datos inventados."""
import unittest
from unittest import mock

from tests import db, limpiar

from webapp import bancos, bancos_bcp, cruce, duplicados, egresos, ingresos  # noqa: E402

CTA = "000-PRUEBA"


class Base(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.estado = db.bancos_estados.insert_one({"cuenta": CTA, "desde": "2026-06-01", "hasta": "2026-06-30", "resumen": {}}).inserted_id

    def comp(self, numero, monto=780.0, fecha="2026-06-10", **extra):
        return str(db.comprobantes.insert_one({"numero": numero, "tipo": "boleta", "estado": "emitido", "monto_total": monto,
                                               "fecha_emision": fecha, "fecha_pago": fecha, "items": [], "socios": [], **extra}).inserted_id)

    def mov(self, fecha, monto, op, **extra):
        return db.bancos_movimientos.insert_one({"estado_id": self.estado, "cuenta": CTA, "fecha": fecha, "monto": monto, "operacion": op,
                                                 "descripcion": "ABONO DE PRUEBA", "clave": f"{fecha}|{op}|{db.bancos_movimientos.count_documents({})}",
                                                 "conciliacion": {"estado": "pendiente"}, **extra}).inserted_id

    def titulos(self):
        return [h["titulo"] for h in duplicados.revisar()["hallazgos"]]


class EntreAnios(Base):
    def test_el_mismo_numero_de_otro_anio_es_otro_deposito(self):
        a, b, c = self.comp("B001-1", fecha="2025-06-10"), self.comp("B001-2"), self.comp("B001-3")
        d25, _ = ingresos.registrar([{"comprobante_id": a}], "2025-06-10", "7123456", "x")
        d26, _ = ingresos.registrar([{"comprobante_id": b}], "2026-06-10", "123456", "x")
        self.assertNotEqual(d25["_id"], d26["_id"])
        suma, _ = ingresos.registrar([{"comprobante_id": c}], "2026-06-11", "123456", "x")   # la misma: se suma
        self.assertEqual(suma["_id"], d26["_id"])
        self.assertEqual(ingresos.por_operacion("123456", "2025-06-12")["id"], str(d25["_id"]))
        self.assertIsNone(ingresos.por_operacion("123456", "2025-12-12"))
        self.assertEqual(ingresos.de_otra_fecha("123456", "2025-12-12")["numero"], d26["numero"])

    def test_el_abono_de_2025_no_se_liga_con_el_deposito_de_2026(self):
        ingresos.registrar([{"comprobante_id": self.comp("B001-2")}], "2026-06-10", "123456", "x")
        viejo, nuevo = self.mov("2025-06-10", 780.0, "123456"), self.mov("2026-06-10", 780.0, "123456")
        bancos.auto_conciliar(self.estado)
        estado = lambda i: db.bancos_movimientos.find_one({"_id": i})["conciliacion"]["estado"]
        self.assertEqual((estado(viejo), estado(nuevo)), ("pendiente", "conciliado"))

    def test_pagos_de_egresos_de_dos_anios(self):
        egresos.asegurar_indices()
        def egreso(n):
            return {"_id": db.egresos.insert_one({"numero": n, "monto": 50.0, "estado": "pagado", "concepto": "x"}).inserted_id, "numero": n, "monto": 50.0}
        p1 = egresos.crear_pago([egreso(1)], "2025-06-10", "123456", "x")
        p2 = egresos.crear_pago([egreso(2)], "2026-06-10", "123456", "x")
        p3 = egresos.crear_pago([egreso(3)], "2026-06-10", "123456", "x")
        self.assertEqual(len({p1["numero"], p2["numero"]}), 2)
        self.assertEqual(p3["numero"], p2["numero"])
        self.assertNotIn("operacion_n_1", db.egresos_pagos.index_information())

    def test_un_abono_de_2025_no_sugiere_la_boleta_de_2026(self):
        self.comp("B001-9", destinatario_nombre="PRUEBA UNO", destinatario_dni="11111111")
        mov = {"_id": None, "fecha": "2025-06-10", "monto": 780.0, "operacion": "1", "descripcion": "EFECTIVO 11111111", "ordenante": {"dni": "11111111"}}
        self.assertEqual(cruce.comprobantes_para(mov, cruce.con_lote(None)), [])
        self.assertEqual(len(cruce.comprobantes_para({**mov, "fecha": "2026-06-09"}, cruce.con_lote(None))), 1)


class Duplicados(Base):
    def test_sin_duplicados(self):
        ingresos.registrar([{"comprobante_id": self.comp("B001-1")}], "2026-06-10", "123456", "x")
        self.mov("2026-06-10", 780.0, "123456")
        bancos.auto_conciliar(self.estado)
        self.assertEqual(self.titulos(), [])

    def test_movimiento_dos_veces_en_el_banco(self):
        self.mov("2026-06-10", 780.0, "7123456")
        self.mov("2026-06-12", 780.0, "123456")
        self.mov("2025-06-12", 780.0, "123456")   # otro año
        self.mov("2026-06-10", -3.0, "123456")     # su comisión
        self.assertEqual(len(self.titulos()), 1)

    def test_constancia_en_dos_comprobantes(self):
        k = [{"operacion": "123456", "operacion_n": "123456", "monto": 780.0, "fecha": "2026-06-10"}]
        self.comp("B001-1", constancias=k)
        b = self.comp("B001-2", constancias=k)
        self.assertEqual(len(self.titulos()), 1)
        self.assertIn("B001-1", ingresos.constancia_repetida(k, b))
        self.assertEqual(ingresos.constancia_repetida([{**k[0], "fecha": "2025-06-10"}], b), "")
        mid = self.mov("2026-06-10", 1560.0, "123456")      # un solo depósito pagó los dos: está bien
        self.assertEqual(self.titulos(), [])
        db.bancos_movimientos.update_one({"_id": mid}, {"$set": {"monto": 780.0}})
        self.assertEqual(len(self.titulos()), 1)

    def test_constancia_que_ya_pago_otro(self):
        ingresos.registrar([{"comprobante_id": self.comp("B001-1")}], "2026-06-10", "123456", "x")
        k = [{"operacion": "123456", "operacion_n": "123456", "monto": 780.0, "fecha": "2026-06-10"}]
        b = self.comp("B001-2", constancias=k)
        self.assertEqual(self.titulos(), ["La operación 123456 ya pagó otro comprobante"])
        self.assertIn("B001-1", ingresos.constancia_repetida(k, b))

    def test_operacion_ligada_a_otra_cosa_en_bancos(self):
        ingresos.registrar([{"comprobante_id": self.comp("B001-1")}], "2026-06-10", "123456", "x")
        self.mov("2026-06-10", 780.0, "123456", conciliacion={"estado": "conciliado"}, claves=["pago:otro"])
        self.assertEqual(self.titulos(), ["La operación 123456 ya está ligada a otra cosa en Bancos"])


class PorAnio(Base):
    def cargar(self, *meses):
        """[(periodo, saldo_anterior, saldo_final)] como PDF, en ese orden."""
        datos = {p: {"banco": "BCP", "cuenta": CTA, "moneda": "PEN", "desde": f"{p}-01", "hasta": f"{p}-28",
                     "resumen": {"saldo_anterior": a, "saldo_final": b}, "abonos": b - a, "cargos": 0.0, "saldos_verificados": True,
                     "movimientos": [{"fecha": f"{p}-05", "monto": b - a, "operacion": "123456", "descripcion": "ABONO", "saldo": b}]}
                 for p, a, b in meses}
        def leer(raw):
            if raw.decode() not in datos:
                raise ValueError("No parece un estado de cuenta del BCP.")
            return datos[raw.decode()]
        with mock.patch.object(bancos_bcp, "leer", side_effect=leer), mock.patch.object(bancos, "_avisos_de_niubiz"):
            return bancos._subir_estados([(f"{p}.pdf", p.encode()) for p, _, _ in meses] + [("otro.pdf", b"otro")], "x")

    def test_varios_pdf_y_agrupados_por_anio(self):
        db.bancos_estados.delete_many({})
        msg, _ = self.cargar(("2026-01", 300.0, 400.0), ("2025-12", 200.0, 300.0), ("2025-10", 50.0, 90.0))
        self.assertIn("Cargados 3", msg)
        self.assertIn("otro.pdf", msg)
        self.assertEqual(db.bancos_movimientos.count_documents({}), 3)   # el mismo N.º de operación en tres meses distintos
        anios = bancos.por_anio(bancos.lista_estados())
        self.assertEqual([a["anio"] for a in anios], ["2026", "2025"])
        self.assertEqual(bancos.datos_comparar(bancos.lista_estados())["2025"]["12"], {"ingresos": 100.0, "egresos": 0.0, "parcial": False})
        de = lambda a: bancos._saldos_del_anio([e for e in bancos.lista_estados() if e["desde"][:4] == a])
        self.assertEqual(de("2026"), {"empezo": 300.0, "termino": 400.0})
        self.assertEqual(de("2025"), {})   # falta noviembre: los saldos no explican lo que entró y salió
        g = anios[1]["cuentas"][0]
        self.assertEqual(g["faltan"], ["noviembre 2025"])
        self.assertEqual(g["ultimo"]["resumen"]["saldo_final"], 300.0)
        avisos = {e["desde"][:7]: e["aviso"] for e in bancos.lista_estados()}
        self.assertEqual(avisos, {"2026-01": "", "2025-12": "Falta cargar noviembre 2025.", "2025-10": ""})
        self.cargar(("2025-11", 90.0, 199.0))
        avisos = {e["desde"][:7]: e["aviso"] for e in bancos.lista_estados()}
        self.assertEqual(avisos["2025-11"], "")
        self.assertIn("los saldos no siguen", avisos["2025-12"])


if __name__ == "__main__":
    unittest.main()
