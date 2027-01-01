"""Responder desde la cola no hace esperar: se reclama el correo y sale en segundo plano. Sin Gmail ni Brevo."""
import tests  # noqa: F401  (base local, antes que webapp)
import threading
import time
import unittest
from unittest import mock

from starlette.requests import Request

from webapp import agente_correo as ac, agente_db, app, trabajos


def pedido():
    return Request({"type": "http", "method": "POST", "path": "/inbox/x/enviar", "headers": [], "query_string": b"",
                    "session": {"user_email": "equipo@ejemplo.org"}})


class TestEnvioAparte(unittest.TestCase):
    def setUp(self):
        agente_db.correos_col.delete_many({})
        trabajos._trabajos.clear()
        self.cid = str(agente_db.correos_col.insert_one({
            "clave": "mid:aparte", "estado": "pendiente", "de_email": "p@ejemplo.com", "respuesta_borrador": "Hola"}).inserted_id)

    def esperar(self):
        for _ in range(100):
            t = list(trabajos._trabajos.values())
            if t and t[0].fin:
                return t[0]
            time.sleep(0.05)
        self.fail("no terminó")

    def test_responde_antes_de_terminar_y_no_sale_dos_veces(self):
        sigue = threading.Event()
        enviar = mock.Mock(side_effect=lambda d: (sigue.wait(5), (True, "Respuesta enviada."))[1])
        r = app._enviar_aparte(pedido(), self.cid, "", "Respondiendo a", enviar)
        self.assertIn("ok=", r.headers["location"])
        self.assertEqual(agente_db.get_correo(self.cid)["estado"], "enviando")
        self.assertEqual(agente_db.listar("atender")[0], [])
        otra = app._enviar_aparte(pedido(), self.cid, "", "Respondiendo a", enviar)
        self.assertIn("error=", otra.headers["location"])
        sigue.set()
        self.assertEqual(self.esperar().estado, "listo")
        self.assertEqual(enviar.call_count, 1)

    def test_lo_que_falta_se_dice_en_el_momento(self):
        self.assertIn("COMPLETAR", ac.no_se_puede_enviar(self.cid, "Hola [COMPLETAR: fecha]", [], []))
        self.assertIn("vacía", ac.no_se_puede_enviar(self.cid, " ", [], []))
        self.assertIn("imagen", ac.no_se_puede_enviar(self.cid, "[imagen: a.png]", [], []))
        self.assertEqual(ac.no_se_puede_enviar(self.cid, "Hola", [], []), "")

    def test_si_falla_vuelve_a_la_cola_y_avisa(self):
        with mock.patch.object(ac, "respondido_fuera", lambda d: ""), mock.patch.object(ac, "_gmail", side_effect=RuntimeError("sin red")):
            app._enviar_aparte(pedido(), self.cid, "", "Respondiendo a", lambda d: ac.enviar_respuesta(self.cid, "Hola", "equipo", cc=[], cco=[], doc=d))
            t = self.esperar()
        self.assertEqual(t.estado, "error")
        d = agente_db.get_correo(self.cid)
        self.assertEqual((d["estado"], d["respuesta_borrador"]), ("pendiente", "Hola"))

    def test_sin_smtp_no_insiste(self):
        g = mock.Mock(address="x@ejemplo.org"); g.enviar.side_effect = TimeoutError("timed out")
        with mock.patch.dict(ac._SMTP, {"cerrado_hasta": 0.0}), mock.patch.object(ac, "_enviar_por_brevo", return_value="x@ejemplo.org"):
            for _ in range(2):
                self.assertEqual(ac._despachar(g, None, "", "")[0], "brevo")
        self.assertEqual(g.enviar.call_count, 1)


if __name__ == "__main__":
    unittest.main()
