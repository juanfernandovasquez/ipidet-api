"""Rebotes que informa la API de Brevo: qué se inhabilita, qué solo se anota y que nada se aplica dos veces."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests import db, limpiar

from webapp import brevo_rebotes as br, db as pdb  # noqa: E402


def correo(email, principal=False, estado="habilitado"):
    return {"email": email, "estado": estado, "principal": principal}


class RebotesBrevo(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.eventos, self.bloqueados, self.dias, self.cuenta, self.falla = {}, [], [], "Cuenta A", ""
        for n, emails in ((1, [correo("Malo@ejemplo.pe", True), correo("bueno@ejemplo.pe")]),
                          (2, [correo("lleno@ejemplo.pe", True), correo("otro@ejemplo.pe")]),
                          (3, [correo("bloqueado@ejemplo.pe", True)]),
                          (4, [correo("spam@ejemplo.pe", True)]),
                          (5, [correo("baja@ejemplo.pe", True)])):
            db.members.insert_one({"member_id": f"IPIDET-900{n}", "apellidos": "PRUEBA", "nombres": "Ana", "estado": "activo", "emails": emails})
        db.publico.insert_one({"nombre": "Luz", "email": "malo@ejemplo.pe"})
        for p in (mock.patch.object(br, "_get", self.api), mock.patch.object(br, "BREVO_API_KEY", "x")):
            p.start()
            self.addCleanup(p.stop)

    def api(self, ruta, **q):
        if self.falla and self.falla in ruta:
            raise RuntimeError("Brevo respondió 500")
        if ruta == "/account":
            return {"companyName": self.cuenta}
        if ruta == "/smtp/blockedContacts":
            return {"contacts": self.bloqueados[q["offset"]:q["offset"] + q["limit"]]}
        self.dias.append(q["days"])
        return {"events": self.eventos.get(q["event"], [])[q["offset"]:q["offset"] + q["limit"]]}

    def caso(self):
        self.eventos = {"hardBounces": [{"email": "malo@ejemplo.pe", "messageId": "1", "reason": "550 user unknown"},
                                        {"email": "spam@ejemplo.pe", "messageId": "2", "reason": "550 rejected as spam"}],
                        "softBounces": [{"email": "lleno@ejemplo.pe", "messageId": "3", "reason": "mailbox full"}]}
        self.bloqueados = [{"email": e, "blockedAt": "2026-12-22", "reason": {"code": c}} for e, c in (
            ("malo@ejemplo.pe", "hardBounce"), ("bloqueado@ejemplo.pe", "hardBounce"), ("baja@ejemplo.pe", "unsubscribedViaEmail"))]

    def emails(self, n):
        return {e["email"].lower(): e for e in db.members.find_one({"member_id": f"IPIDET-900{n}"})["emails"]}

    def test_cada_caso(self):
        self.caso()
        r = br.revisar()
        self.assertEqual((r["inhabilitados"], r["anotados"]), (2, 2))
        self.assertEqual(self.emails(1)["malo@ejemplo.pe"]["estado"], "rebotado")
        self.assertTrue(self.emails(1)["bueno@ejemplo.pe"]["principal"])
        self.assertEqual(db.publico.find_one({})["email_estado"], "rebotado")
        lleno = self.emails(2)["lleno@ejemplo.pe"]
        self.assertEqual((lleno["estado"], lleno["principal"], lleno["bounce_type"]), ("habilitado", True, "soft"))
        self.assertEqual(self.emails(3)["bloqueado@ejemplo.pe"]["estado"], "rebotado")
        self.assertEqual(self.emails(4)["spam@ejemplo.pe"]["estado"], "habilitado")
        self.assertNotIn("bounce_type", self.emails(5)["baja@ejemplo.pe"])

    def test_no_se_repite_ni_deshace_lo_restaurado(self):
        self.caso()
        br.revisar()
        for n, e in ((1, "malo@ejemplo.pe"), (3, "bloqueado@ejemplo.pe")):
            pdb.restaurar_email_rebotado(e, member_id=f"IPIDET-900{n}")
        self.eventos = {}                 # días después: el evento ya no sale, pero sigue bloqueado
        r = br.revisar()
        self.assertEqual((r["inhabilitados"], r["anotados"]), (0, 0))
        self.assertEqual(self.emails(1)["malo@ejemplo.pe"]["estado"], "habilitado")
        self.assertEqual(self.emails(3)["bloqueado@ejemplo.pe"]["estado"], "habilitado")
        self.assertEqual(self.emails(2)["lleno@ejemplo.pe"]["bounce_count"], 1)
        self.eventos = {"hardBounces": [{"email": "malo@ejemplo.pe", "messageId": "9", "reason": "550 user unknown"}]}
        self.assertEqual(br.revisar()["inhabilitados"], 1)      # un rebote nuevo sí cuenta

    def test_si_falla_no_cambia_nada(self):
        self.caso()
        self.falla = "blockedContacts"
        self.assertIn("error", br.revisar())
        self.assertEqual(self.emails(1)["malo@ejemplo.pe"]["estado"], "habilitado")
        self.assertNotIn("fecha", br.ultima_revision())
        self.falla = ""
        self.assertEqual(br.revisar()["inhabilitados"], 2)
        self.assertEqual(br.ultima_revision()["error"], "")

    def test_paginas_y_dias(self):
        self.bloqueados = [{"email": f"x{i}@ejemplo.pe", "blockedAt": "a", "reason": {"code": "hardBounce"}} for i in range(230)]
        self.assertEqual(br.revisar()["encontrados"], 230)
        br.revisar()
        self.assertEqual((self.dias[0], self.dias[-1]), (90, 4))
        self.cuenta = "Cuenta B"          # otra cuenta de Brevo: se mira todo otra vez
        br.revisar()
        self.assertEqual(self.dias[-1], 90)

    def test_una_vez_al_dia_y_solo_en_el_servidor(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("RENDER_EXTERNAL_URL", None)
            self.assertIsNone(br.revisar_si_toca())
            os.environ["RENDER_EXTERNAL_URL"] = "https://ejemplo.pe"
            self.assertIn("encontrados", br.revisar_si_toca())
            self.assertIsNone(br.revisar_si_toca())
            ayer = datetime.now(timezone.utc) - timedelta(hours=25)
            db.config.update_one({"_id": br._MARCA}, {"$set": {"fecha": ayer, "intento": ayer}})
            self.falla = "account"
            self.assertIn("error", br.revisar_si_toca())
            self.assertIsNone(br.revisar_si_toca())       # tras un error espera una hora

    def test_pantalla(self):
        from webapp import app as a
        from starlette.requests import Request
        self.caso()
        br.revisar()
        req = Request({"type": "http", "method": "GET", "path": "/comunicaciones/rebotes", "headers": [], "query_string": b"",
                       "session": {"user_email": "a@ejemplo.pe", "user_role": "admin"}, "server": ("x", 80), "scheme": "http", "app": a.app})
        html = a.comunicaciones_rebotes(req).body.decode()
        for texto in ("Revisar ahora", "Cuenta A", "malo@ejemplo.pe", "Temporal"):
            self.assertIn(texto, html)


if __name__ == "__main__":
    unittest.main()
