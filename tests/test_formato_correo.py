"""Formato de las respuestas de la Cola de emails: datos inventados, sin enviar nada."""
import tests  # noqa: F401  (base local, antes que webapp)
import unittest

from webapp import agente_correo as ac, agente_db, formato_correo as fc

BORRADOR = ("Estimada Ana:\n\nSu cuota es de **S/ 100.00**. Pasos:\n1. Ingrese a la página\n2. Elija su cuota\n\n"
            "Banco: Banco Ficticio\nCuenta: 000-000\nTitular: IPIDET\n\n[Ver mi cuenta](https://ejemplo.org/cuenta?a=1&b=2)\n\n"
            "- Uno\n- Dos\n\nEscríbanos a https://ejemplo.org/ayuda.\n\nSaludos cordiales,")


class TestFormato(unittest.TestCase):
    def test_marcas_a_html(self):
        h = fc.a_html(BORRADOR)
        self.assertIn("<strong>S/ 100.00</strong>", h)
        self.assertEqual(h.count("<li"), 4)
        self.assertIn('<ol start="1"', h)
        self.assertIn("<ul", h)
        self.assertEqual(h.count("<tr>"), 3)
        self.assertIn('href="https://ejemplo.org/cuenta?a=1&amp;b=2"', h)
        self.assertIn('href="https://ejemplo.org/ayuda"', h)
        self.assertNotIn("**", h)

    def test_nada_de_fuera_entra_como_html(self):
        malo = '<script>x</script> **<img src=x onerror=1>** [a<b](https://e.org/"onclick="x) [x](javascript:alert(1))'
        h = fc.a_html(malo)
        for peligro in ("<script", "<img", '"onclick', 'href="javascript'):
            self.assertNotIn(peligro, h)
        r = fc.recibido('<b>Hola</b> https://e.org/"x\n\nEl lun, 1 ene 2027 a las 10:00, B <b@e.org> escribió:\n> <script>')
        self.assertNotIn("<script", r)
        self.assertNotIn("<b>", r)
        self.assertIn("Mensajes anteriores", r)

    def test_texto_sin_marcas(self):
        t = fc.a_texto(BORRADOR)
        self.assertNotIn("**", t)
        self.assertIn("Ver mi cuenta: https://ejemplo.org/cuenta?a=1&b=2", t)
        simple = "Hola:\n\nListo.\n\nSaludos cordiales,"
        self.assertEqual(fc.a_texto(simple), simple)

    def test_imagen_y_marco(self):
        cid = str(agente_db.correos_col.insert_one({
            "clave": "mid:formato", "estado": "pendiente", "de": "P <p@ejemplo.com>", "cuerpo": "<i>Pregunta</i>"}).inserted_id)
        self.assertIn('src="https://e.org/a.png"', fc.a_html("[imagen: A.png]", {"a.png": "https://e.org/a.png"}))
        h = ac.vista_respuesta(cid, BORRADOR, "equipo")
        self.assertIn("&lt;i&gt;Pregunta", h)
        self.assertIn("<strong>S/ 100.00</strong>", h)
        self.assertEqual(agente_db.get_correo(cid)["estado"], "pendiente")
        self.assertEqual(ac.vista_respuesta("0" * 24, "x", "equipo"), "")


if __name__ == "__main__":
    unittest.main()
