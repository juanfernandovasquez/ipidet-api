"""Cuenta recaudadora como medio de pago de la página web: instrucciones con el DNI o RUC de quien paga."""
import io
import unittest

from PIL import Image

from tests import db
from tests.test_sitio import _limpiar_cache
from fastapi.testclient import TestClient

from webapp import app as panel, fraccionamiento, variables_correo
from webapp.sitio import cuentas, pagos

DATOS = {"tipo": "recaudacion", "nombre": "Cuenta recaudadora", "banco": "Banco Ejemplo", "titular": "INSTITUTO DE EJEMPLO",
         "convenio": "EMPRESA-X", "servicio": "Servicio-Y", "para": ["cuotas"], "activo": True}


class Recaudacion(unittest.TestCase):
    def setUp(self):
        for c in ("web_cuentas", "web_sesiones", "web_ordenes", "config", "members"):
            db[c].delete_many({})
        db.config.insert_one({"_id": "sitio_config", "publicada": True})
        db.config.insert_one({"_id": "medios_pago", "valores": ["Transferencia bancaria", "Recaudación - Banco"]})
        _limpiar_cache()

    def test_valida_y_llega_a_correos(self):
        with self.assertRaises(ValueError):
            pagos.guardar({**DATOS, "convenio": ""})
        m = pagos.guardar(DATOS)
        self.assertIn("Empresas varias: EMPRESA-X", pagos.texto_cuentas()[0])
        html = variables_correo._como_pagar({"email": "x@ejemplo.com"}, pagos.datos_cuentas())   # cada dato en su fila
        self.assertIn(">Empresas varias</td>", html)
        self.assertEqual(html.count("INSTITUTO DE EJEMPLO"), 1)
        self.assertEqual(pagos.medio_de_catalogo("recaudacion"), "Recaudación - Banco")
        self.assertTrue(fraccionamiento.medio_permitido_web({"tipo": "cuota", "cuota_numero": 1}, m))

    def test_pagina_de_pago_y_confirmacion(self):
        m = pagos.guardar(DATOS)
        cid = db.web_cuentas.insert_one({"email": "ana@ejemplo.com", "nombre": "Ana", "apellido": "Prueba", "perfil_completo": True,
                                         "facturacion": {"tipo": "boleta", "dni": "12345678"}}).inserted_id
        oid = db.web_ordenes.insert_one({"tipo": "ingreso", "items": [], "descripcion": "Ingreso", "cuenta_id": str(cid),
                                         "email": "ana@ejemplo.com", "nombre": "Ana Prueba", "monto": 780.0, "estado": "por_pagar",
                                         "activa": True, "historial": []}).inserted_id
        web = TestClient(panel.app, base_url="https://testserver", headers={"origin": "https://testserver"},
                         cookies={"ipidet_web": cuentas.abrir_sesion(cid)})
        t = web.get(f"/web/pagar/{oid}").text
        for x in ("EMPRESA-X", "Servicio-Y", 'data-copiar="12345678"'):
            self.assertIn(x, t)
        self.assertNotIn("Dirección fiscal", t)
        b = io.BytesIO()
        Image.effect_noise((2400, 1200), 20).save(b, "PNG")
        png = ("voucher.png", b.getvalue())

        def informar(archivo=png, **k):
            return web.post(f"/web/api/ordenes/{oid}/informar", files={"archivo": archivo}, data={
                "metodo_id": m["id"], "fecha_pago": "2026-12-20", "operacion": "123456", "comp_tipo": "boleta",
                "comp_nombre": "Ana Prueba", "dni": "12345678", **k})
        # La constancia y el N.º de operación son obligatorios, los dos
        for r in (informar(("", b"")), informar(operacion=""), informar(operacion="pagado"),
                  informar(("roto.png", b"\x89PNG\r\n\x1a\n" + b"0" * 20))):
            self.assertNotEqual(r.status_code, 200)
        self.assertEqual(db.web_ordenes.find_one({"_id": oid})["estado"], "por_pagar")
        r = informar()
        self.assertEqual(r.status_code, 200, r.text)
        v = db.web_archivos.find_one({"orden_id": str(oid)})                           # se guarda liviana y legible
        self.assertEqual((v["ext"], max(Image.open(io.BytesIO(v["datos"])).size)), ("jpg", 1800))
        self.assertLess(len(v["datos"]), len(b.getvalue()) / 2)
        self.assertEqual(informar(("", b""), operacion="654321").status_code, 200)     # corregir no obliga a subirla otra vez
        # Factura: sin pedir la dirección; la pone la plataforma si ya la conoce
        db.consultas_ruc.insert_one({"_id": "20100000009", "datos": {"direccion": "AV. FICTICIA 123"}})
        self.assertEqual(informar(comp_tipo="factura", ruc="20100000009", razon_social="EMPRESA S.A.C.").status_code, 200)
        self.assertEqual(db.web_ordenes.find_one({"_id": oid})["facturacion"]["direccion"], "AV. FICTICIA 123")
        db.consultas_ruc.delete_many({})
        o = db.web_ordenes.find_one({"_id": oid})
        self.assertEqual((o["estado"], o["metodo"]["tipo"]), ("en_revision", "recaudacion"))


if __name__ == "__main__":
    unittest.main()
