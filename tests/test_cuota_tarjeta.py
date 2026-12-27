"""Una cuota de fraccionamiento se paga con tarjeta en la página web (2026-12-27): solo esa cuota queda pagada."""
import unittest
from unittest import mock

from bson import ObjectId

from tests import db, limpiar

from webapp import db as pdb, fraccionamiento  # noqa: E402
from webapp.sitio import niubiz, ordenes, rutas  # noqa: E402

PERSONA = {"id": "c1", "email": "ana@ejemplo.test", "nombre_completo": "Ana Prueba", "member_id": "IPIDET-9001"}


class CuotaConTarjeta(unittest.TestCase):
    def setUp(self):
        limpiar()
        db.config.insert_one({"_id": "medios_pago", "valores": ["Niubiz", "Transferencia bancaria"]})
        db.members.insert_one({"member_id": "IPIDET-9001", "apellidos": "PRUEBA", "nombres": "Ana", "estado": "activo"})
        prod = str(db.productos.insert_one({"nombre": "Cuota 2026", "tipo": "cuota_anual", "precio": 780.0,
                                            "periodo": "2026", "activo": True, "tipo_afectacion": "20"}).inserted_id)
        self.pid = str(db.payments.insert_one({"member_id": "IPIDET-9001", "periodo": "2026", "estado": "debe",
                                               "producto_id": prod}).inserted_id)
        pdb.add_cuotas_batch(self.pid, [{"monto": 260, "fecha_venc": f"2026-1{m}-01"} for m in (0, 1, 2)])

    def pago(self):
        return db.payments.find_one({"_id": ObjectId(self.pid)})

    def pagar(self, n, compra, estado="Authorized"):
        o, _ = ordenes.pagar_cuota(self.pid, n, PERSONA)
        self.assertTrue(fraccionamiento.medio_permitido_web(o, tarjeta=True))
        oid = str(o["_id"])
        db.web_ordenes.update_one({"_id": ObjectId(oid)}, {"$set": {
            "metodo": {"tipo": "tarjeta"}, "facturacion": {"tipo": "boleta", "nombre": "Ana Prueba", "dni": "10000001"},
            "pasarela": {"proveedor": "niubiz", "compra": compra, "monto": 260.0, "estado": "iniciada", "ambiente": "sandbox"}}})
        cliente = mock.MagicMock()
        r = cliente.__enter__.return_value.post.return_value
        r.status_code, r.headers = 200, {"content-type": "application/json"}
        r.json.return_value = {"dataMap": {"STATUS": estado, "TRANSACTION_ID": f"T{compra}"}}
        with mock.patch.object(niubiz, "_cliente", return_value=cliente), mock.patch.object(niubiz, "_token", return_value="x"), \
                mock.patch.object(niubiz, "_ajustes", return_value={"ambiente": "sandbox", "comercio": "1"}):
            ok, _ = niubiz.autorizar(oid, str(compra), "token")
        enviado = cliente.__enter__.return_value.post.call_args.kwargs["json"]["order"]["amount"]
        return ok, enviado, ordenes.por_id(oid)

    def test_paga_solo_esa_cuota_y_la_ultima_cierra_el_pago(self):
        ok, monto, o = self.pagar(1, 9000001)
        self.assertEqual((ok, monto, o["estado"]), (True, 260.0, "confirmada"))
        self.assertEqual([c["estado"] for c in self.pago()["cuotas"]], ["pagado", "pendiente", "pendiente"])
        self.assertEqual((self.pago()["estado"], self.pago()["cuotas"][0]["medio_pago"]), ("fraccionamiento", "Niubiz"))
        linea = db.comprobantes.find_one({"_id": ObjectId(o["comprobante_id"])})["items"][0]
        self.assertEqual((linea["payment_id"], linea["tipo_pago"], linea["cuota_numero"], linea["monto"]),
                         (self.pid, "cuota", 1, 260.0))
        self.pagar(2, 9000002)
        self.pagar(3, 9000003)
        self.assertEqual(self.pago()["estado"], "pagado")

    def test_tarjeta_rechazada_no_cambia_nada(self):
        ok, _, o = self.pagar(1, 9000001, estado="Denied")
        self.assertEqual((ok, o["estado"]), (False, "por_pagar"))
        self.assertEqual({c["estado"] for c in self.pago()["cuotas"]}, {"pendiente"})

    def test_yape_sigue_sin_aceptarse_para_una_cuota(self):
        o = {"tipo": "cuota", "cuota_numero": 1}
        self.assertFalse(fraccionamiento.medio_permitido_web(o, {"tipo": "yape"}))
        self.assertTrue(fraccionamiento.medio_permitido_web(o, {"tipo": "deposito"}))

    def test_la_pagina_de_pago_ofrece_la_tarjeta(self):
        from fastapi.testclient import TestClient
        from webapp import app as appmod
        o, _ = ordenes.pagar_cuota(self.pid, 1, PERSONA)
        persona = {**PERSONA, "socio": {"member_id": "IPIDET-9001"}, "nombre": "Ana", "apellido": "Prueba", "registrada": True}
        with mock.patch.object(rutas.cuentas, "persona", return_value=persona), \
                mock.patch.object(rutas.config, "publicada", return_value=True), \
                mock.patch.object(rutas.niubiz, "configurado", return_value=True):
            html = TestClient(appmod.app, base_url="https://testserver").get(f"/web/pagar/{o['_id']}").text
        self.assertIn('value="niubiz"', html)
        self.assertRegex(html, r"Pagar S/\s260 con tarjeta")


if __name__ == "__main__":
    unittest.main()
