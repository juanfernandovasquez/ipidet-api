"""Cuota de ingreso por categoría (2026-12-24): ordinario S/ 780, filial S/ 50, más la cuota anual de su categoría.
Se paga en la página web o se registra desde la ficha del postulante; en los dos casos queda en la postulación,
deja su borrador de comprobante (nunca emite) y al darle de alta su primera cuota anual queda pagada."""
import unittest

from bson import ObjectId

from tests import db, limpiar

from webapp import db as pdb  # noqa: E402
from webapp.sitio import ordenes  # noqa: E402


class CuotaIngreso(unittest.TestCase):
    def setUp(self):
        limpiar()
        db.config.insert_one({"_id": "medios_pago", "valores": ["Transferencia bancaria"]})
        for nombre, tipo, precio, periodo in (("Ingreso ordinario", "cuota_ingreso", 780.0, ""),
                                              ("Ingreso filial", "cuota_ingreso_filial", 50.0, ""),
                                              ("Cuota Lima 2027", "cuota_anual", 780.0, "2027"),
                                              ("Cuota provincia 2027", "cuota_provincia", 350.0, "2027")):
            db.productos.insert_one({"nombre": nombre, "tipo": tipo, "precio": precio, "periodo": periodo, "activo": True,
                                     "tipo_afectacion": "20"})
        conv = db.convocatorias.insert_one({"nombre": "Convocatoria", "anio": "2026", "periodo_cuota": "2027"}).inserted_id
        pub = db.publico.insert_one({"nombre": "Ana", "apellido": "PRUEBA", "email": "ana@ejemplo.test",
                                     "ciudad": "Piura"}).inserted_id
        self.pos = db.postulantes.insert_one({"prospecto_id": str(pub), "etapa": "aprobado", "sede": "provincia",
                                              "convocatoria_id": str(conv), "historial": []}).inserted_id

    def test_detalle_por_categoria(self):
        d = ordenes.detalle_ingreso(db.postulantes.find_one({"_id": self.pos}))
        self.assertEqual((d["categoria"], d["total"], d["periodo"]), ("filial", 400.0, "2027"))
        db.postulantes.update_one({"_id": self.pos}, {"$set": {"sede": "lima"}})
        self.assertEqual(ordenes.detalle_ingreso(db.postulantes.find_one({"_id": self.pos}))["total"], 1560.0)

    def test_registrar_desde_el_panel_y_dar_de_alta(self):
        with self.assertRaises(ordenes.Invalido):   # boleta sin DNI
            ordenes.registrar_ingreso_panel(str(self.pos), {"medio": "Transferencia bancaria", "fecha_pago": "2026-12-20",
                                                            "comp_tipo": "boleta", "comp_nombre": "Ana Prueba"}, "prueba")
        o = ordenes.registrar_ingreso_panel(str(self.pos), {
            "medio": "Transferencia bancaria", "fecha_pago": "2026-12-20", "operacion": "123456",
            "comp_tipo": "boleta", "comp_nombre": "Ana Prueba", "dni": "12345678"}, "prueba")
        self.assertEqual(o["estado"], "confirmada")
        pi = db.postulantes.find_one({"_id": self.pos})["pago_ingreso"]
        self.assertEqual((pi["monto"], pi["periodo"]), (400.0, "2027"))
        comp = db.comprobantes.find_one({"_id": ObjectId(o["comprobante_id"])})
        self.assertEqual((comp["estado"], comp["monto_total"]), ("pre_registrado", 400.0))   # borrador, no emitido
        self.assertEqual(sorted(i["tipo_producto"] for i in comp["items"]), ["cuota_ingreso_filial", "cuota_provincia"])
        with self.assertRaises(ordenes.Invalido):   # no se registra dos veces
            ordenes.registrar_ingreso_panel(str(self.pos), {"medio": "Transferencia bancaria", "fecha_pago": "2026-12-20",
                                                            "comp_tipo": "boleta", "comp_nombre": "Ana", "dni": "12345678"}, "prueba")

        mid = pdb.alta_postulante_como_socio(str(self.pos), "2026", "prueba")
        socio = db.members.find_one({"member_id": mid})
        self.assertEqual((socio["tipo_socio"], socio["cuota_desde"], socio["ubicacion"]), ("filial", "2027", "Piura"))
        pagos = list(db.payments.find({"member_id": mid}))
        self.assertEqual([(p["periodo"], p["estado"]) for p in pagos], [("2027", "pagado")])   # nada de 2026


    def test_ficha_del_postulante_muestra_el_ingreso(self):
        import base64
        import json
        from unittest import mock

        import itsdangerous
        from fastapi.testclient import TestClient

        from webapp import app as appmod, auth
        admin = {"email": "admin@ejemplo.test", "role": "admin", "permisos": {s[0]: "editar" for s in auth.SECCIONES},
                 "propios": {}, "por_cargo": []}
        with mock.patch.object(auth, "acceso", lambda email: admin if email else None):
            c = TestClient(appmod.app, base_url="https://testserver")
            datos = base64.b64encode(json.dumps({"user_email": admin["email"], "user_role": "admin"}).encode())
            c.cookies.set("session", itsdangerous.TimestampSigner(str(appmod.SECRET_KEY)).sign(datos).decode())
            r = c.get(f"/postulantes/{self.pos}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Registrar su pago de ingreso", r.text)
        self.assertIn("Ingreso filial", r.text)
        self.assertIn("400.00", r.text)


if __name__ == "__main__":
    unittest.main()
