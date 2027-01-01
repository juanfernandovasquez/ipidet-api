"""Al elegir al asociado en un comprobante, la plataforma propone lo que debe (con la cuota de su categoría) y lo que pagó
sin comprobante. Cada propuesta ya trae las llaves de su pago; nada se agrega solo ni se factura dos veces."""
import unittest

from bson import ObjectId

from tests import db
from tests import test_cuota_ingreso as _t

from config import catalogos  # noqa: E402
from webapp import db as pdb, por_facturar  # noqa: E402

MID = "IPIDET-7001"


class PorFacturar(unittest.TestCase):
    registrar = _t.PagoDeIngreso.registrar
    postulante = _t.PagoDeIngreso.postulante

    def setUp(self):
        _t.PagoDeIngreso.setUp(self)
        db.config.insert_one({"_id": "periodo_actual", "valor": "2026"})
        self.p = {}
        for per in ("2025", "2026"):
            for tipo, nombre, precio in (("cuota_anual", "Cuota Lima", 780.0), ("cuota_provincia", "Cuota filial", 350.0)):
                self.p[tipo, per] = str(db.productos.insert_one({
                    "nombre": f"{nombre} {per}", "tipo": tipo, "precio": precio, "periodo": per, "activo": per == "2026",
                    "tipo_afectacion": "20", "codigo_sunat": f"{tipo}-{per}"}).inserted_id)
        db.members.insert_one({"member_id": MID, "apellidos": "PRUEBA", "nombres": "Eva", "estado": "activo", "emails": [],
                               "dni": "12345678", "tipo_socio": "filial"})
        catalogos.invalidar()

    def pago(self, per, estado="debe", tipo="cuota_provincia", **k):
        return str(db.payments.insert_one({"member_id": MID, "periodo": per, "estado": estado,
                                           "producto_id": self.p[tipo, per], **k}).inserted_id)

    def ver(self, **k):
        catalogos.invalidar()
        r = self.c.get("/api/facturacion/por-facturar", params={"member_id": MID, **k})
        self.assertEqual(r.status_code, 200)
        return r.json()

    def emitir(self, *lineas, numero="E001-50"):
        items = [{"member_id": MID, **{k: x[k] for k in ("producto_id", "producto_nombre", "codigo_sunat", "monto",
                  "tipo_afectacion", "payment_id", "tipo_pago", "cuota_numero", "descuento_motivo")}} for x in lineas]
        return self.registrar(items, numero, destinatario_id=MID, destinatario_nombre="PRUEBA Eva")

    def test_debe_dos_anios_de_filial(self):
        ids = [self.pago("2025"), self.pago("2026")]
        d = self.ver()
        self.assertEqual(d["categoria"], "filial")
        self.assertEqual([(x["titulo"], x["monto"], x["payment_id"], x["grupo"], x["impide"]) for x in d["lineas"]],
                         [("Cuota 2025 filial", 350.0, ids[0], "debe", ""), ("Cuota 2026 filial", 350.0, ids[1], "debe", "")])
        self.assertEqual(d["lineas"][0]["tipo_afectacion"], "20")   # aunque el producto 2025 ya no esté activo
        r = self.emitir(d["lineas"][0])                             # solo paga el 2025
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([p["estado"] for p in db.payments.find().sort("periodo", 1)], ["pagado", "debe"])
        self.assertEqual([x["periodo"] for x in self.ver()["lineas"]], ["2026"])

    def test_lo_que_ya_tiene_borrador_no_se_puede_agregar(self):
        self.pago("2026")
        cid = self.emitir(self.ver()["lineas"][0], numero="").json()["id"]
        x = self.ver()["lineas"][0]
        self.assertIn("borrador", x["impide"])
        self.assertIn(cid, x["enlace"])
        self.assertEqual(self.ver(excluir=cid)["lineas"][0]["impide"], "")   # al editar ese mismo borrador
        self.assertEqual(self.emitir(x, numero="E001-51").status_code, 409)

    def test_descuento_y_saldo(self):
        self.pago("2025", descuento={"monto": 50.0, "motivo": "Pronto pago", "origen": "manual"})
        self.pago("2026", "parcial", monto_total=350.0, pagos_parciales=[{"numero": 1, "monto": 100.0}])
        a, b = [x for x in self.ver()["lineas"] if x["grupo"] == "debe"]
        cuenta = next(x for x in self.ver()["lineas"] if x["grupo"] == "sin_comprobante")   # lo que ya pagó a cuenta
        self.assertEqual((cuenta["tipo_pago"], cuenta["cuota_numero"], cuenta["monto"]), ("parcial", 1, 100.0))
        self.assertEqual((a["monto"], a["precio"], a["descuento_motivo"]), (300.0, 350.0, "Pronto pago"))
        self.assertEqual((b["monto"], b["precio"]), (250.0, 0))     # el saldo no es un descuento
        self.assertEqual(self.emitir(b).status_code, 200)
        doc = db.payments.find_one({"periodo": "2026"})
        self.assertEqual((doc["estado"], doc.get("descuento")), ("pagado", None))

    def test_cuotas_de_fraccionamiento(self):
        pid = self.pago("2026", "fraccionamiento", "cuota_anual", monto_objetivo=780.0, cuotas=[
            {"numero": 1, "monto": 390.0, "estado": "pagado", "fecha_pago": "2026-11-05"},
            {"numero": 2, "monto": 390.0, "estado": "pendiente", "fecha_venc": "2026-12-15"}])
        uno, dos = self.ver()["lineas"]
        self.assertEqual((uno["grupo"], uno["cuota_numero"], dos["grupo"], dos["cuota_numero"]), ("sin_comprobante", 1, "debe", 2))
        self.assertIn("ordinario", dos["nota"])       # es filial y el cobro tiene la cuota de Lima: se avisa
        self.assertEqual(self.emitir(dos).status_code, 200)
        cuotas = db.payments.find_one({"_id": ObjectId(pid)})["cuotas"]
        self.assertTrue(cuotas[1]["comprobante_id"])
        self.assertFalse(cuotas[0].get("comprobante_id"))
        self.assertEqual([x["cuota_numero"] for x in self.ver()["lineas"]], [1])

    def test_pagado_sin_comprobante_exonerado_y_empresa(self):
        self.pago("2025", "pagado", fecha_pago="2026-11-20")
        self.pago("2026", "exonerado")
        (x,) = self.ver()["lineas"]
        self.assertEqual((x["grupo"], x["detalle"]), ("sin_comprobante", "Pagada el 20/11/2026"))
        db.payments.delete_one({"periodo": "2026"})
        pid = self.pago("2026", "debe")
        db.comprobantes.insert_one({"numero": "F001-9", "tipo": "factura", "estado": "emitido", "empresa": "Empresa Ejemplo",
                                    "estado_credito": "pendiente", "fecha_vencimiento": "2027-01-10", "monto_total": 350.0,
                                    "cuotas_credito": [{"numero": 1, "monto": 350.0, "fecha_venc": "2027-01-10", "estado": "pendiente"}],
                                    "items": [{"payment_id": pid, "tipo_pago": "principal", "member_id": MID, "monto": 350.0}]})
        d = self.ver()
        self.assertEqual([x["periodo"] for x in d["lineas"]], ["2025"])
        self.assertIn("Empresa Ejemplo", " ".join(d["avisos"]))

    def test_solo_lee(self):
        self.pago("2026")
        antes = [list(db[c].find()) for c in ("payments", "comprobantes", "members")]
        self.ver()
        self.assertEqual(antes, [list(db[c].find()) for c in ("payments", "comprobantes", "members")])
        self.assertEqual(por_facturar.de_socio("IPIDET-0000")["lineas"], [])


if __name__ == "__main__":
    unittest.main()
