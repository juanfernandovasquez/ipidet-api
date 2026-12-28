"""Dominio propio: los enlaces ya enviados (Render y WordPress) llegan a su página nueva; apagado, nada cambia."""
import os
import unittest
from unittest import mock

from tests import db, limpiar

from config import catalogos  # noqa: E402
from webapp import dominio, variables_correo  # noqa: E402

RENDER, PROPIO = "api.ejemplo-render.test", "ejemplo.test"


class Dominio(unittest.TestCase):
    def setUp(self):
        limpiar()
        p = mock.patch.dict(os.environ, {"RENDER_EXTERNAL_URL": f"https://{RENDER}"})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(catalogos.invalidar)
        self.config(f"https://{RENDER}/web")

    def config(self, base):
        db.config.update_one({"_id": "organizacion"}, {"$set": {"web": f"www.{PROPIO}"}}, upsert=True)
        db.config.update_one({"_id": "sitio_config"}, {"$set": {
            "publicada": True, "url_base": base, "archivo_url": f"https://archivo.{PROPIO}"}}, upsert=True)
        catalogos.invalidar()

    def ir(self, host, ruta, consulta="", metodo="GET"):
        r = dominio._responder(host, ruta, metodo, consulta)
        return r if r is None else (r.status_code, r.headers.get("location", ""))

    def test_apagado_render_sigue_igual(self):
        self.assertEqual(dominio.propio(), PROPIO)
        self.assertIsNone(self.ir(RENDER, "/web/cuenta"))
        self.assertIsNone(self.ir("127.0.0.1", "/web"))

    def test_encendido_los_enlaces_de_render_pasan_al_dominio(self):
        self.config(f"https://{PROPIO}/web")
        self.assertEqual(self.ir(RENDER, "/web/registro", "de=correo"), (302, f"https://{PROPIO}/web/registro?de=correo"))
        for ruta in ("/", "/billing", "/correo-img/x.png", "/org/logo", "/webhook/telegram", "/api/portal/member-status",
                     "/web/api/salir", "/web/pagos/niubiz/a/1", "/web/img/a.jpg"):
            self.assertIsNone(self.ir(RENDER, ruta), ruta)
        self.assertIsNone(self.ir(RENDER, "/web/cuenta", metodo="POST"))
        self.assertEqual(variables_correo.enlace_pago(), f"https://{PROPIO}/web/cuenta#cuotas")

    def test_dominio_propio(self):
        for ruta, destino in {"/": "/web", "/admision/": "/web/tramites", "/categoria/pagos": "/web/cuenta#cuotas",
                              "/producto/pago-ordinario/": "/web/cuenta#cuotas", "/no-existe/": "/web", "/billing": "/web",
                              "/login": "/web"}.items():
            for host in (PROPIO, f"www.{PROPIO}"):
                self.assertEqual(self.ir(host, ruta), (302, destino), ruta)
        self.assertIsNone(self.ir(PROPIO, "/web/cuenta"))
        self.assertEqual(self.ir(PROPIO, "/login", metodo="POST")[0], 404)
        self.assertEqual(self.ir(PROPIO, "/wp-content/uploads/2026/10/Guía 1.pdf")[1],
                         f"https://archivo.{PROPIO}/wp-content/uploads/2026/10/Gu%C3%ADa%201.pdf")

    def test_evento_antiguo_abre_su_ficha(self):
        doc = {"titulo": "Charla", "fecha": "2025-01-01", "estado": "activo", "publicar_web": True,
               "origen": {"wp_link": f"https://{PROPIO}/conversatorio/charla/"}}
        i = db.eventos_ipidet.insert_one(doc).inserted_id
        self.assertEqual(self.ir(PROPIO, "/conversatorio/charla")[1], f"/web/eventos/{i}")
        db.eventos_ipidet.insert_one({**doc, "_id": None, "publicar_web": False, "origen": {"wp_link": f"https://{PROPIO}/conversatorio/oculta/"}})
        self.assertEqual(self.ir(PROPIO, "/conversatorio/oculta/")[1], "/web/eventos")
        self.assertEqual(self.ir(PROPIO, "/conversatorio/otra/")[1], "/web/eventos")
        self.assertIn(f"/web/eventos/{i}</loc>", dominio.mapa())

    def test_en_la_aplicacion(self):
        from fastapi.testclient import TestClient
        from webapp import app as appmod
        c = TestClient(appmod.app, base_url=f"https://{PROPIO}")
        self.assertEqual(c.get("/", follow_redirects=False).headers["location"], "/web")
        self.assertIn("Sitemap", c.get("/robots.txt").text)
        self.assertEqual(c.get("/web").status_code, 200)


if __name__ == "__main__":
    unittest.main()
