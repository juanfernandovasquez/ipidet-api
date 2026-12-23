"""Salud del ecosistema: encuentra lo que no tiene su llave, no escribe nada y respeta los permisos."""
import unittest
from datetime import date

from tests import db, limpiar

from webapp import auth, db as pdb, salud  # noqa: E402


def _foto():
    return {c: list(db[c].find().sort("_id", 1)) for c in sorted(db.list_collection_names())}


class Salud(unittest.TestCase):
    def setUp(self):
        limpiar()
        correo = lambda e, estado="habilitado": [{"email": e, "estado": estado, "principal": True}]  # noqa: E731
        db.members.insert_many([
            {"member_id": "IPIDET-9001", "apellidos": "UNO", "nombres": "Ana", "estado": "activo", "emails": correo("a@example.com")},
            {"member_id": "IPIDET-9002", "apellidos": "DOS", "nombres": "Luz", "estado": "activo", "emails": correo("A@example.com ")},
            {"member_id": "IPIDET-9003", "apellidos": "TRES", "nombres": "Sol", "estado": "activo", "emails": correo("b@example.com", "rebotado")}])
        self.eid = str(db.companies.insert_one({"nombre": "Empresa Inventada", "ruc": "20000000001"}).inserted_id)
        base = {"periodo": "2026", "estado": "pagado", "fecha_pago": "2026-12-05"}
        db.payments.insert_many([
            {**base, "member_id": "IPIDET-9001", "empresa_pagadora": "Empresa Inventada", "empresa_id": self.eid},
            {**base, "member_id": "IPIDET-9002", "empresa_pagadora": "Empresa Inventada"},
            {**base, "member_id": "IPIDET-9003", "num_comprobante": "EB01-9"},
            {**base, "member_id": "IPIDET-9003", "periodo": "2025", "fecha_pago": "2026-01-05", "num_comprobante": "EB01-8"}])

    def totales(self, desde="2026-11-01", **k):
        return {c["clave"]: c["total"] for c in salud.revisar(desde, **k)}

    def test_encuentra_lo_que_falta_sin_escribir(self):
        antes = _foto()
        t = self.totales()
        self.assertEqual(_foto(), antes)
        self.assertEqual({k: t[k] for k in ("pago_empresa", "pago_comprobante", "pago_fecha", "socio_empresa", "socio_correo", "correo_doble")},
                         {"pago_empresa": 1, "pago_comprobante": 1, "pago_fecha": 0, "socio_empresa": 1, "socio_correo": 1, "correo_doble": 1})

    def test_mira_desde_la_fecha_elegida(self):
        self.assertEqual(self.totales("2026-01-01")["pago_comprobante"], 2)
        self.assertEqual(salud.desde_por_defecto(date(2027, 1, 15)), "2026-12-01")

    def test_cada_quien_ve_solo_sus_secciones(self):
        self.assertEqual({c["seccion"] for c in salud.revisar("2026-11-01", ve=lambda s: s == "members")}, {"members"})
        self.assertEqual(auth.section_for_path("/salud"), "salud")

    def test_correo_principal_nunca_es_uno_rebotado(self):
        rebotado, otro = {"email": "x@example.com", "estado": "rebotado", "principal": True}, {"email": "y@example.com", "estado": "habilitado"}
        self.assertEqual(pdb.correo_principal({"emails": [rebotado, otro]}), "y@example.com")
        self.assertEqual(pdb.correo_principal({"emails": [rebotado]}), "")
        self.assertEqual(pdb.correo_principal(None), "")


if __name__ == "__main__":
    unittest.main()
