"""Primera cuota (2026-12-24): antes del primer año que paga un socio no existe cobro. Reemplaza al estado «N/A»."""
import unittest

from tests import db, limpiar

from webapp import db as pdb  # noqa: E402


class PrimeraCuota(unittest.TestCase):
    def setUp(self):
        limpiar()
        for per in ("2025", "2026", "2027"):
            db.productos.insert_one({"nombre": f"Cuota Lima {per}", "tipo": "cuota_anual", "periodo": per, "precio": 780.0, "activo": True})
        db.members.insert_one({"member_id": "IPIDET-9100", "apellidos": "NUEVO", "nombres": "Socio", "estado": "activo",
                               "ubicacion": "Lima", "tipo_socio": "ordinario", "cuota_desde": "2026", "emails": [], "comentarios": []})

    def test_na_ya_no_se_puede_escribir(self):
        pid = db.payments.insert_one({"member_id": "IPIDET-9100", "periodo": "2026", "estado": "debe"}).inserted_id
        with self.assertRaises(ValueError):
            pdb.update_payment(str(pid), estado="no_aplica")

    def test_no_se_genera_ni_crea_cobro_antes(self):
        self.assertEqual(pdb.generar_cobros_periodo("2025")["creados"], 0)
        with self.assertRaises(ValueError):
            pdb.get_or_create_payment("IPIDET-9100", "2025")
        self.assertEqual(pdb.generar_cobros_periodo("2026")["creados"], 1)

    def test_poner_primera_cuota_quita_solo_los_cobros_vacios(self):
        db.members.update_one({"member_id": "IPIDET-9100"}, {"$unset": {"cuota_desde": ""}})
        vacio = db.payments.insert_one({"member_id": "IPIDET-9100", "periodo": "2025", "estado": "no_aplica"}).inserted_id
        pdb.update_member("IPIDET-9100", {"cuota_desde": "2026"}, usuario="prueba")
        self.assertIsNone(db.payments.find_one({"_id": vacio}))
        self.assertEqual(db.payments_eliminados.count_documents({"_id": vacio}), 1)
        # Un cobro con pago no se borra: queda para revisar
        pagado = db.payments.insert_one({"member_id": "IPIDET-9100", "periodo": "2025", "estado": "pagado",
                                         "fecha_pago": "2025-05-01"}).inserted_id
        self.assertEqual(pdb.aplicar_primera_cuota("IPIDET-9100")["con_datos"], ["2025"])
        self.assertIsNotNone(db.payments.find_one({"_id": pagado}))

    def test_socio_nuevo_desde_el_anio_siguiente(self):
        mid = pdb.create_member("OTRO", "Socio", ubicacion="Lima", periodo_actual="2026", cuota_desde="2027", dni="00000021")
        self.assertEqual([p["periodo"] for p in db.payments.find({"member_id": mid})], ["2027"])
        self.assertEqual(db.members.find_one({"member_id": mid})["cuota_desde"], "2027")

    def test_cobranzas_muestra_aun_no_era_socio(self):
        db.payments.insert_one({"member_id": "IPIDET-9100", "periodo": "2026", "estado": "debe"})
        from unittest import mock
        from config import catalogos
        for nombre, valor in (("get_periodo_actual", lambda: "2026"), ("get_periodo_anterior", lambda p=None: "2025")):
            parche = mock.patch.object(catalogos, nombre, valor)
            parche.start()
            self.addCleanup(parche.stop)
        filas, _ = pdb.get_payments_grouped()
        self.assertTrue(filas[0]["no_socio_anterior"])
        self.assertEqual(pdb.get_payments_grouped(estado_ant="sin_registro")[1], 0)   # no es «sin registro»


if __name__ == "__main__":
    unittest.main()
