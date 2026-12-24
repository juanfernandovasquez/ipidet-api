"""Firmas del equipo en la Cola de emails: datos inventados, sin Gmail, Brevo ni Telegram."""
import tests  # noqa: F401  (base local, antes que webapp)
import unittest
from unittest import mock

from config import catalogos
from webapp import agente_correo as ac, agente_db, firmas_correo as fc

UNA, DOS = "avisos@ejemplo.org", "gestion@ejemplo.org"
ANA = {"nombre": "Ana Prueba", "cargo": "Gestión <b>", "telefono": "+51 900 000 000",
       "direccion": "Calle Ficticia 1", "web": "www.ejemplo.org", "cuenta": DOS}


class GmailFalso:
    def __init__(self, cuenta):
        self.address = cuenta

    def construir_respuesta(self, doc, texto, html, remitente=""):
        from gmail.client import GmailClient
        self.texto, self.html = texto, html
        return GmailClient.construir_respuesta(self, doc, texto, html, remitente)

    def marcar_leido(self, *_):
        pass


class TestFirmas(unittest.TestCase):
    def setUp(self):
        fc._config.delete_many({"_id": {"$in": ["correo_firmas", "agente_correo_config"]}})
        catalogos.invalidar()
        agente_db.correos_col.delete_many({})
        firmas, errores = fc.validar([ANA, {"nombre": "Beto Prueba", "cuenta": UNA}], [UNA, DOS])
        self.assertEqual(errores, {})
        fc.guardar(firmas)
        self.ana, self.beto = fc.listar()
        self.gmail = {}
        for nombre, valor in (("cuentas", lambda: {UNA: "x", DOS: "x"}), ("respondido_fuera", lambda d: ""),
                              ("_gmail", lambda c="": self.gmail.setdefault(c, GmailFalso(c))),
                              ("_despachar", lambda g, *a, **k: ("gmail", g.address)), ("_tg", lambda *a, **k: {}),
                              ("logo_firma", lambda: "https://ejemplo.org/org/logo")):
            p = mock.patch.object(ac, nombre, valor)
            p.start(); self.addCleanup(p.stop)

    def correo(self, cuenta, **extra):
        borrador = "Hola:\n\nListo.\n\nSaludos cordiales,\nEquipo IPIDET"
        return str(agente_db.correos_col.insert_one({
            "clave": f"mid:{cuenta}{extra}", "cuenta": cuenta, "cuenta_respuesta": cuenta, "estado": "pendiente",
            "de": "Persona <p@ejemplo.com>", "de_email": "p@ejemplo.com", "asunto": "Consulta", "cuerpo": "Pregunta",
            "respuesta_borrador": borrador, "borrador_original": borrador, **extra}).inserted_id)

    def enviar(self, cid, **k):
        d = agente_db.get_correo(cid)
        ok, detalle = ac.enviar_respuesta(cid, d["respuesta_borrador"].replace("\n", "\r\n"), "prueba", **k)
        self.assertTrue(ok, detalle)
        return agente_db.get_correo(cid), self.gmail[d["cuenta_respuesta"]]

    def test_cada_cuenta_sale_con_su_firma(self):
        d, g = self.enviar(self.correo(DOS))
        self.assertNotIn("Equipo IPIDET", g.html + g.texto)
        self.assertIn("Saludos cordiales,\n\nAna Prueba\nGestión <b>\n+51 900 000 000", g.texto)
        self.assertIn("Gestión &lt;b&gt;", g.html)
        self.assertIn('src="https://ejemplo.org/org/logo"', g.html)
        self.assertIn('href="https://www.ejemplo.org"', g.html)
        self.assertLess(g.html.index("Ana Prueba"), g.html.index("blockquote"))
        self.assertEqual((d["firma_enviada"], d["editado_por_equipo"]), ("Ana Prueba", False))
        self.assertIn("Beto Prueba", self.enviar(self.correo(UNA))[1].html)

    def test_elegida_general_sin_firma_y_borrada(self):
        self.assertIn("Beto Prueba", self.enviar(self.correo(DOS, firma=self.beto["id"]))[1].html)
        _, g = self.enviar(self.correo(DOS, firma="equipo"))
        self.assertIn("Saludos cordiales,\nEquipo IPIDET\n", g.texto)
        self.assertNotIn("Ana Prueba", g.html)
        _, g = self.enviar(self.correo(DOS, firma="ninguna"))
        self.assertIn("Saludos cordiales,\n\nEl ", g.texto)
        self.assertIn("Ana Prueba", self.enviar(self.correo(DOS, firma="ya-no-existe"))[1].html)

    def test_lo_automatico_firma_el_equipo(self):
        d, g = self.enviar(self.correo(DOS), automatico=True)
        self.assertIn("Equipo IPIDET", g.html)
        self.assertNotIn("Ana Prueba", g.html)
        self.assertEqual(d["firma_enviada"], "")

    def test_quita_solo_el_nombre_que_cierra(self):
        for texto, esperado in (
                ("Va.\n\nSaludos cordiales, Equipo IPIDET", "Va.\n\nSaludos cordiales,"),
                ("Va.\n\nAtentamente,\nAna Prueba", "Va.\n\nAtentamente,"),
                ("Le responderá el Equipo IPIDET.", "Le responderá el Equipo IPIDET."),
                ("Equipo IPIDET organiza.\n\nGracias.", "Equipo IPIDET organiza.\n\nGracias."), ("", "")):
            self.assertEqual(fc.sin_firma(texto), esperado)

    def test_solo_firma_no_es_respuesta(self):
        cid = self.correo(DOS)
        self.assertFalse(ac.enviar_respuesta(cid, "Equipo IPIDET", "prueba")[0])
        self.assertEqual(agente_db.get_correo(cid)["estado"], "pendiente")

    def test_validacion(self):
        _, e = fc.validar([{"nombre": "", "web": "javascript:alert(1)"}, ANA, {**ANA, "nombre": "Otra"},
                           {"nombre": "Z", "cuenta": "ajena@ejemplo.com"}], [DOS])
        self.assertEqual({k: sorted(v) for k, v in e.items()}, {"0": ["nombre", "web"], "2": ["cuenta"], "3": ["cuenta"]})


if __name__ == "__main__":
    unittest.main()
