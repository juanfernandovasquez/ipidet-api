"""Categoría → cuota; la ubicación es solo dónde vive (decisión del usuario, 2026-12-24).
La categoría (ordinario | filial) se fija al inscribirse y no cambia si el socio se muda; se cambia solo con una
decisión explícita (`cambiar_categoria`, con motivo y desde qué año). Sin categoría guardada, la cuota sigue la de su
último año. La ubicación es un departamento o un país, nunca una ciudad escrita a mano."""
import unittest

from bson import ObjectId

from tests import db, limpiar

from webapp import db as pdb  # noqa: E402


class CategoriaCuota(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.prod = {}
        for per in ("2025", "2026", "2027"):
            self.prod[("cuota_anual", per)] = str(db.productos.insert_one(
                {"nombre": f"Cuota Lima {per}", "tipo": "cuota_anual", "periodo": per, "precio": 780.0, "activo": True}).inserted_id)
            self.prod[("cuota_provincia", per)] = str(db.productos.insert_one(
                {"nombre": f"Cuota provincia {per}", "tipo": "cuota_provincia", "periodo": per, "precio": 350.0, "activo": True}).inserted_id)
        # Se inscribió como filial en Lambayeque y hoy vive en Lima
        db.members.insert_one({"member_id": "IPIDET-9001", "apellidos": "PRUEBA", "nombres": "Uno", "estado": "activo",
                               "ubicacion": "Lambayeque", "tipo_socio": "filial", "emails": [], "comentarios": []})
        self.pago = db.payments.insert_one({"member_id": "IPIDET-9001", "periodo": "2026", "estado": "debe",
                                            "producto_id": self.prod[("cuota_provincia", "2026")]}).inserted_id

    def producto(self, pid=None):
        return db.payments.find_one({"_id": pid or self.pago})["producto_id"]

    def test_ubicacion_valida(self):
        self.assertEqual(pdb.normalizar_ubicacion("la libertad"), "La Libertad")
        self.assertEqual(pdb.normalizar_ubicacion("JUNIN"), "Junín")
        self.assertEqual(pdb.normalizar_ubicacion("España", extranjero=True), "España")
        with self.assertRaises(ValueError):
            pdb.normalizar_ubicacion("Trujillo")          # una ciudad no es un departamento
        with self.assertRaises(ValueError):
            pdb.normalizar_ubicacion("Perú", extranjero=True)
        self.assertEqual(pdb.categoria_al_inscribirse("Callao"), "ordinario")   # el Callao cuenta como Lima
        self.assertEqual(pdb.categoria_al_inscribirse("Ica"), "filial")

    def test_mudarse_no_cambia_categoria_ni_cuota(self):
        pdb.update_member("IPIDET-9001", {"ubicacion": "Lima", "tipo_socio": "ordinario"}, usuario="prueba")
        m = db.members.find_one({"member_id": "IPIDET-9001"})
        self.assertEqual((m["ubicacion"], m["tipo_socio"]), ("Lima", "filial"))   # la ficha no edita la categoría
        self.assertEqual(self.producto(), self.prod[("cuota_provincia", "2026")])
        self.assertEqual(pdb.categoria_socio(m, list(db.payments.find({"member_id": "IPIDET-9001"})))["avisos"], [])

    def test_cobros_nuevos_por_categoria(self):
        db.payments.delete_many({})
        pid = pdb.get_or_create_payment("IPIDET-9001", "2026")   # vive en Lima, pero es filial
        self.assertEqual(self.producto(ObjectId(pid)), self.prod[("cuota_provincia", "2026")])
        pdb.generar_cobros_periodo("2027")
        p = db.payments.find_one({"member_id": "IPIDET-9001", "periodo": "2027"})
        self.assertEqual(p["producto_id"], self.prod[("cuota_provincia", "2027")])

    def test_sin_categoria_sigue_su_ultimo_anio(self):
        db.members.update_one({"member_id": "IPIDET-9001"}, {"$unset": {"tipo_socio": ""}, "$set": {"ubicacion": "Lima"}})
        pdb.generar_cobros_periodo("2027")
        p = db.payments.find_one({"member_id": "IPIDET-9001", "periodo": "2027"})
        self.assertEqual(p["producto_id"], self.prod[("cuota_provincia", "2027")])   # no la de su ubicación
        cat = pdb.categoria_socio(db.members.find_one({"member_id": "IPIDET-9001"}), [db.payments.find_one({"_id": self.pago})])
        self.assertEqual((cat["categoria"], cat["origen"]), ("filial", "por su último cobro"))

    def test_cambio_explicito_de_categoria(self):
        with self.assertRaises(ValueError):
            pdb.cambiar_categoria("IPIDET-9001", "ordinario", "", "2026")          # sin motivo
        pagado = db.payments.insert_one({"member_id": "IPIDET-9001", "periodo": "2025", "estado": "pagado",
                                         "producto_id": self.prod[("cuota_provincia", "2025")]}).inserted_id
        res = pdb.cambiar_categoria("IPIDET-9001", "ordinario", "Decisión del consejo", "2026", usuario="prueba")
        self.assertEqual(len(res["cambiadas"]), 1)
        self.assertEqual(self.producto(), self.prod[("cuota_anual", "2026")])
        self.assertEqual(self.producto(pagado), self.prod[("cuota_provincia", "2025")])   # antes de «desde»: no se toca
        m = db.members.find_one({"member_id": "IPIDET-9001"})
        self.assertEqual(m["tipo_socio"], "ordinario")
        self.assertEqual(m["categoria_historial"][-1]["de"], "filial")

    def test_cambio_no_toca_lo_cobrado_en_parte(self):
        db.payments.update_one({"_id": self.pago}, {"$set": {"estado": "parcial", "monto_total": 350.0,
                                                             "pagos_parciales": [{"numero": 1, "monto": 100.0}]}})
        res = pdb.cambiar_categoria("IPIDET-9001", "ordinario", "Corrección", "2026")
        self.assertEqual(self.producto(), self.prod[("cuota_provincia", "2026")])
        self.assertEqual(len(res["no_ajustables"]), 1)

    def test_socio_nuevo_queda_con_categoria(self):
        mid = pdb.create_member("NUEVO", "Socio", ubicacion="Arequipa", periodo_actual="2026", dni="00000021")
        self.assertEqual(db.members.find_one({"member_id": mid})["tipo_socio"], "filial")
        mid2 = pdb.create_member("OTRO", "Socio", ubicacion="Chile", extranjero=True, periodo_actual="2026", dni="000000222")
        self.assertEqual(db.members.find_one({"member_id": mid2})["tipo_socio"], "ordinario")
        pdb.update_member_tipo_socio(mid, "ordinario")          # una categoría guardada no cambia por aquí
        self.assertEqual(db.members.find_one({"member_id": mid})["tipo_socio"], "filial")

    def test_solicitud_web_con_el_monto_anterior_se_cierra(self):
        from webapp.sitio import ordenes
        db.web_ordenes.insert_one({"tipo": "cuota", "member_id": "IPIDET-9001", "payment_id": str(self.pago),
                                   "cuota_numero": None, "clave": f"cuota:{self.pago}:0", "activa": True,
                                   "estado": "por_pagar", "monto": 350.0, "historial": []})
        self.assertEqual(ordenes.cerrar_cuotas_ya_pagadas("IPIDET-9001"), 0)   # el monto aún es el de hoy
        pdb.cambiar_categoria("IPIDET-9001", "ordinario", "Corrección", "2026")
        self.assertEqual(ordenes.cerrar_cuotas_ya_pagadas("IPIDET-9001"), 1)
        self.assertFalse(db.web_ordenes.find_one({})["activa"])


if __name__ == "__main__":
    unittest.main()
