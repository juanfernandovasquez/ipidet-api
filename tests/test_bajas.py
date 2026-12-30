"""Bajas (2026-12-30): el retirado sale del padrón, pierde los beneficios y su deuda la decide una persona."""
import unittest

from tests import db, limpiar

from config import catalogos  # noqa: E402
from webapp import bajas, constancia, db as pdb  # noqa: E402

MID, F = "IPIDET-9200", "2026-06-30"


class Bajas(unittest.TestCase):
    def setUp(self):
        limpiar()
        catalogos.invalidar()
        self.prod = {}
        for per in ("2025", "2026", "2027"):
            self.prod[per] = str(db.productos.insert_one({"nombre": f"Cuota {per}", "tipo": "cuota_anual", "periodo": per, "precio": 780.0,
                                                          "activo": True}).inserted_id)
        db.members.insert_one({"member_id": MID, "apellidos": "PRUEBA", "nombres": "Ana", "estado": "activo", "tipo_socio": "ordinario",
                               "ubicacion": "Lima", "comentarios": [], "emails": [{"email": "ana@example.com", "estado": "habilitado", "principal": True}]})
        self.pago = {per: db.payments.insert_one({"member_id": MID, "periodo": per, "estado": e, "producto_id": self.prod[per]}).inserted_id
                     for per, e in (("2025", "debe"), ("2026", "pagado"), ("2027", "debe"))}
        db.publico.insert_one({"email": "ana@example.com", "member_id": MID, "es_socio": True})

    def estado(self, per):
        return db.payments.find_one({"_id": self.pago[per]})["estado"]

    def baja(self, **k):
        return bajas.dar_de_baja(MID, **{"fecha": F, "motivo": "Renuncia voluntaria", "deuda": "cerrar", **k})

    def test_sale_del_padron_y_pierde_beneficios(self):
        from webapp.sitio import cuentas
        self.assertEqual(pdb.get_members()[1], 1)
        self.baja()
        self.assertEqual(pdb.get_members()[1], 0)
        self.assertEqual(pdb.get_members(search="PRUEBA")[1], 0)
        self.assertEqual(pdb.get_members(estado="todos")[1], 1)
        self.assertEqual(pdb.socios_por_email(["ana@example.com"]), {})
        self.assertEqual(cuentas.activas_con("ana@example.com"), [])
        self.assertEqual(pdb.retirados_de([MID]), {MID})
        with self.assertRaises(ValueError):
            constancia.generar_de_socio(MID, "senora")
        p = db.publico.find_one({"member_id": MID})
        self.assertFalse(p["es_socio"])
        self.assertTrue(p["sin_avisos"])
        with self.assertRaises(ValueError):          # ni cuota de años posteriores
            pdb.get_or_create_payment(MID, "2028")

    def test_la_deuda_la_decide_la_persona(self):
        with self.assertRaises(ValueError):
            self.baja(deuda="")
        self.assertEqual(db.members.find_one({"member_id": MID})["estado"], "activo")
        self.baja(deuda="mantener")
        self.assertEqual([self.estado(x) for x in ("2025", "2026", "2027")], ["debe", "pagado", "retirar"])

    def test_cerrar_y_reincorporar_recuperando(self):
        self.baja()
        self.assertEqual([self.estado(x) for x in ("2025", "2026", "2027")], ["retirar", "pagado", "retirar"])
        with self.assertRaises(ValueError):
            self.baja()
        with self.assertRaises(ValueError):          # hay que decidir lo anterior
            bajas.reincorporar(MID, "2026-12-01", "2027")
        r = bajas.reincorporar(MID, "2026-12-01", "2027", "recuperar")
        self.assertEqual(r["recuperadas"], ["2025", "2027"])
        self.assertEqual([self.estado(x) for x in ("2025", "2026", "2027")], ["debe", "pagado", "debe"])
        m = db.members.find_one({"member_id": MID})
        self.assertEqual(m["estado"], "activo")
        self.assertNotIn("baja", m)
        self.assertEqual(m["bajas_anteriores"][0]["fecha"], F)
        p = db.publico.find_one({"member_id": MID})
        self.assertTrue(p["es_socio"])
        self.assertFalse(p["sin_avisos"])
        self.assertEqual(bajas.por_anio(), {"2026": 1})

    def test_reincorporar_sin_cobrar_lo_anterior(self):
        self.baja()
        bajas.reincorporar(MID, "2026-12-01", "2027", "no")
        self.assertEqual([self.estado(x) for x in ("2025", "2027")], ["retirar", "debe"])

    def test_lo_que_impide_la_baja(self):
        cid = db.consejo_directivo.insert_one({"member_id": MID, "cargo": "Vocal", "desde": "2026-01-01", "hasta": ""}).inserted_id
        with self.assertRaisesRegex(ValueError, "Vocal"):
            self.baja()
        db.consejo_directivo.delete_one({"_id": cid})
        for malo in ({"fecha": "2999-01-01"}, {"motivo": "Inventado"}, {"sustento": "javascript:alert(1)"}):
            with self.assertRaises(ValueError):
                self.baja(**malo)
        self.assertEqual(self.estado("2025"), "debe")

    def test_marcado_antiguo_se_registra_y_se_corrige(self):
        db.members.update_one({"member_id": MID}, {"$set": {"estado": "retirar"}})
        self.assertEqual(bajas.registradas()[0]["baja"], {})
        self.baja(fecha="2025-12-31")
        bajas.corregir(MID, "2025-11-30", "Otro", "nota")
        b = db.members.find_one({"member_id": MID})["baja"]
        self.assertEqual((b["fecha"], b["motivo"], b["nota"]), ("2025-11-30", "Otro", "nota"))

    def test_pantallas(self):
        from fastapi.testclient import TestClient
        from webapp import app as a, auth
        db.users.insert_one({"email": "admin@example.com", "role": "admin", "active": True})
        self.assertEqual(auth.rutas_sin_seccion(a.app, lambda r: r in a._PUBLIC_PATHS or r.startswith(a._PUBLIC_PREFIXES)), [])
        self.assertEqual(TestClient(a.app).post("/members/bajas", json={"ids": [MID]}, follow_redirects=False).status_code, 302)   # sin sesión → ingreso
        self.assertEqual(db.members.find_one({"member_id": MID})["estado"], "activo")


if __name__ == "__main__":
    unittest.main()
