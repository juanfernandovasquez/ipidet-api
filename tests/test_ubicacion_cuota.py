"""Ubicación → categoría → cuota (2026-12-24): un socio de Lima no puede quedar debiendo la cuota de provincia.
La cuota sin dinero ni documento sigue a la ubicación; lo pagado o con documento no se toca; la ubicación es un
departamento o un país (nunca una ciudad escrita a mano); la categoría guardada no contradice la ubicación."""
import unittest

from tests import db, limpiar

from webapp import db as pdb  # noqa: E402


class UbicacionCuota(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.lima = str(db.productos.insert_one({"nombre": "Cuota Lima 2026", "tipo": "cuota_anual", "periodo": "2026",
                                                 "precio": 780.0, "activo": True}).inserted_id)
        self.prov = str(db.productos.insert_one({"nombre": "Cuota provincia 2026", "tipo": "cuota_provincia", "periodo": "2026",
                                                 "precio": 350.0, "activo": True}).inserted_id)
        db.members.insert_one({"member_id": "IPIDET-9001", "apellidos": "PRUEBA", "nombres": "Uno", "estado": "activo",
                               "ubicacion": "Lambayeque", "emails": [], "comentarios": []})
        self.pago = db.payments.insert_one({"member_id": "IPIDET-9001", "periodo": "2026", "estado": "debe",
                                            "producto_id": self.prov}).inserted_id

    def producto(self):
        return db.payments.find_one({"_id": self.pago})["producto_id"]

    def test_ubicacion_valida(self):
        self.assertEqual(pdb.normalizar_ubicacion("la libertad"), "La Libertad")
        self.assertEqual(pdb.normalizar_ubicacion("JUNIN"), "Junín")
        self.assertEqual(pdb.normalizar_ubicacion("España", extranjero=True), "España")
        with self.assertRaises(ValueError):
            pdb.normalizar_ubicacion("Trujillo")          # una ciudad no es un departamento
        with self.assertRaises(ValueError):
            pdb.normalizar_ubicacion("Perú", extranjero=True)
        self.assertEqual(pdb.sede_de("Ancash"), "Provincia")
        self.assertEqual(pdb.sede_de("Argentina"), "Extranjero")

    def test_cambiar_a_lima_ajusta_la_cuota_que_debe(self):
        pdb.update_member("IPIDET-9001", {"ubicacion": "Lima"}, usuario="prueba")
        self.assertEqual(self.producto(), self.lima)
        self.assertEqual(db.payments.find_one({"_id": self.pago})["estado"], "debe")   # R3: el estado no cambia
        self.assertIn("Cuota según la ubicación", db.members.find_one({"member_id": "IPIDET-9001"})["comentarios"][-1]["texto"])

    def test_lo_cobrado_en_parte_no_se_cambia_solo(self):
        db.payments.update_one({"_id": self.pago}, {"$set": {"estado": "parcial", "monto_total": 350.0,
                                                             "pagos_parciales": [{"numero": 1, "monto": 100.0}]}})
        pdb.update_member("IPIDET-9001", {"ubicacion": "Lima"})
        self.assertEqual(self.producto(), self.prov)
        self.assertIn("revisar en Cobranzas", db.members.find_one({"member_id": "IPIDET-9001"})["comentarios"][-1]["texto"])

    def test_categoria_que_contradice_la_ubicacion(self):
        with self.assertRaises(ValueError):
            pdb.update_member("IPIDET-9001", {"tipo_socio": "ordinario"})     # vive en Lambayeque: es filial
        pdb.update_member("IPIDET-9001", {"tipo_socio": "filial"})
        pdb.update_member("IPIDET-9001", {"tipo_socio": ""})                 # «Según la ubicación»
        self.assertNotIn("tipo_socio", db.members.find_one({"member_id": "IPIDET-9001"}))
        pdb.update_member_tipo_socio("IPIDET-9001", "ordinario")              # p. ej. desde una postulación
        self.assertNotIn("tipo_socio", db.members.find_one({"member_id": "IPIDET-9001"}))

    def test_pago_nuevo_nace_con_su_cuota(self):
        db.payments.delete_many({})
        pid = pdb.get_or_create_payment("IPIDET-9001", "2026")
        self.assertEqual(db.payments.find_one({"_id": __import__("bson").ObjectId(pid)})["producto_id"], self.prov)

    def test_solicitud_web_con_el_monto_anterior_se_cierra(self):
        from webapp.sitio import ordenes
        db.web_ordenes.insert_one({"tipo": "cuota", "member_id": "IPIDET-9001", "payment_id": str(self.pago),
                                   "cuota_numero": None, "clave": f"cuota:{self.pago}:0", "activa": True,
                                   "estado": "por_pagar", "monto": 350.0, "historial": []})
        self.assertEqual(ordenes.cerrar_cuotas_ya_pagadas("IPIDET-9001"), 0)   # el monto aún es el de hoy
        pdb.update_member("IPIDET-9001", {"ubicacion": "Lima"})
        self.assertEqual(ordenes.cerrar_cuotas_ya_pagadas("IPIDET-9001"), 1)
        self.assertFalse(db.web_ordenes.find_one({})["activa"])


if __name__ == "__main__":
    unittest.main()
