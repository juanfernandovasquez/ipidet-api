"""Páginas de registro sencillo: entran a Público con autorización, sin cuenta ni sesión, y nada se duplica."""
import unittest

from fastapi.testclient import TestClient
from unittest import mock

from tests import db, limpiar

from webapp import app as webapp_app, auth  # noqa: E402
from webapp.sitio import config, registro  # noqa: E402

BUENO = {"nombre": "Ana", "apellido": "Prueba", "email": "Ana@Ejemplo.test", "celular": "999 888 777", "acepta": True, "de": "whatsapp"}
NAVEGADOR = {"user-agent": "Mozilla/5.0"}


class Registro(unittest.TestCase):
    def setUp(self):
        limpiar()
        registro.asegurar_indices()
        parche = mock.patch.object(config, "publicada", return_value=True)
        parche.start()
        self.addCleanup(parche.stop)
        self.web = TestClient(webapp_app.app, base_url="https://testserver", headers=NAVEGADOR, follow_redirects=False)

    def enviar(self, slug="general", **cambios):
        return self.web.post(f"/web/api/registro/{slug}", json={**BUENO, **cambios})

    def test_registra_en_publico_con_su_autorizacion(self):
        r = self.enviar()
        self.assertEqual((r.status_code, r.json()["ir"]), (200, "/web/registro/general/listo"))
        p = db.publico.find_one()
        self.assertEqual((p["email"], p["nombre"], p["celular"], p["tags"], p["sin_avisos"]),
                         ("ana@ejemplo.test", "Ana", "999 888 777", ["Registro web"], False))
        self.assertEqual(p["consentimiento_boletin"]["texto"], registro.CONSENTIMIENTO)
        self.assertEqual(db.web_registros.find_one()["origen"], "whatsapp")
        self.assertEqual(db.web_cuentas.count_documents({}), 0)
        self.assertNotIn("set-cookie", r.headers)

    def test_repetido_no_duplica_ni_pisa(self):
        db.publico.insert_one({"email": "ana@ejemplo.test", "nombre": "Ana María", "apellido": "", "tags": ["Foro"], "sin_avisos": True})
        a, b = self.enviar(), self.enviar(nombre="Otra", de="linkedin")
        self.assertEqual(a.json(), b.json())
        p = db.publico.find_one()
        self.assertEqual((db.publico.count_documents({}), p["nombre"], p["apellido"], sorted(p["tags"])), (1, "Ana María", "Prueba", ["Foro", "Registro web"]))
        self.assertEqual((db.web_registros.count_documents({}), db.web_registros.find_one()["origen"]), (1, "whatsapp"))

    def test_dice_que_campo_corregir(self):
        r = self.enviar(nombre="", apellido="1", email="ana@", celular="123", acepta=False)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(set(r.json()["campos"]), {"nombre", "apellido", "email", "celular", "acepta"})
        self.assertEqual(db.publico.count_documents({}), 0)

    def test_trampa_y_texto_hostil(self):
        self.assertEqual(self.enviar(web="x").status_code, 200)
        self.assertEqual(db.publico.count_documents({}), 0)
        self.enviar(nombre="=<b>Ana</b> https://malo.test", de="<script>")
        self.assertNotRegex(db.publico.find_one()["nombre"], r"^[=+@-]|[<>]|https")
        self.assertEqual(db.web_registros.find_one()["origen"], "")

    def test_una_red_compartida_puede_registrar_a_muchos_y_tiene_tope(self):
        with mock.patch.object(registro, "_MAX_HORA_CONEXION", 20):
            codigos = [self.enviar(email=f"p{n}@ejemplo.test").status_code for n in range(21)]
        self.assertEqual(codigos, [200] * 20 + [429])

    def test_paginas_y_visitas(self):
        db.web_registro_paginas.insert_many([
            {**registro._INICIAL, "slug": "revista", "titulo": "Revista <5>", "regalo_url": "https://ejemplo.test/r.pdf", "regalo_texto": "Descargar"},
            {**registro._INICIAL, "slug": "vieja", "activa": False}])
        t = self.web.get("/web/registro/revista?de=qr")
        self.assertIn("Revista &lt;5&gt;", t.text)
        self.assertIn('value="qr"', t.text)
        self.assertIn("connect-src 'self'", t.headers["content-security-policy"])
        self.assertNotIn("ejemplo.test/r.pdf", t.text)
        self.assertIn("ejemplo.test/r.pdf", self.web.get("/web/registro/revista/listo").text)
        self.assertEqual([self.web.get(f"/web/registro/{s}").status_code for s in ("vieja", "nada")], [404, 404])
        self.assertEqual(self.enviar("vieja").status_code, 404)
        self.web.get("/web/registro/revista", headers={"user-agent": "WhatsApp/2.2"})
        self.assertEqual(db.web_registro_paginas.find_one({"slug": "revista"})["visitas"], 1)
        self.assertEqual(self.web.get("/web/registro").status_code, 200)
        self.assertEqual(self.web.get("/web/registro").status_code, 200)
        self.assertEqual(db.web_registro_paginas.find_one({"slug": "general"})["visitas"], 2)

    def test_texto_de_autorizacion_en_pantalla(self):
        import re
        t = re.sub(r"<[^>]+>", "", self.web.get("/web/registro").text)
        self.assertIn(registro.CONSENTIMIENTO, t)

    def test_panel(self):
        from starlette.datastructures import FormData
        base = [("titulo", "Foro de cierre"), ("beneficio", "Uno"), ("beneficio", ""), ("activa", "1")]
        d = registro._limpio(FormData(base), "")
        self.assertEqual((d["slug"], d["beneficios"], d["etiqueta"], d["activa"]), ("foro-de-cierre", ["Uno"], "Registro: Foro de cierre", True))
        for malo in ([("titulo", "")], [("titulo", "x"), ("slug", "general")], [("titulo", "x"), ("regalo_url", "javascript:alert(1)"), ("regalo_texto", "a")],
                     [("titulo", "x"), ("regalo_url", "https://ejemplo.test")], [("titulo", "x"), ("evento_id", "0" * 24)]):
            with self.assertRaises(ValueError):
                registro._limpio(FormData(malo), "")

    def test_invitar_no_envia_y_no_repite_la_plantilla(self):
        req = mock.Mock(session={"user_email": "a@ejemplo.test"})
        with mock.patch.object(auth, "nivel", return_value="editar"):
            a, b = registro.invitar(req, "general"), registro.invitar(req, "general")
        self.assertEqual(a.headers["location"], b.headers["location"])
        self.assertIn("modo=publico&plantilla=", a.headers["location"])
        from webapp import db as pdb
        self.assertEqual(pdb.plantillas_col.count_documents({"origen": "registro:general"}), 1)
        self.assertEqual(db.comunicaciones.count_documents({}), 0)


if __name__ == "__main__":
    unittest.main()
