"""Página web pública: agenda separada, asistencia, enlaces de interés, vista previa al compartir y permiso del boletín."""
import io
import re
import unittest
from datetime import date, timedelta

from tests import db
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from config import catalogos
from webapp import web_publica
from webapp.sitio import rutas, vitrina

app = FastAPI()
app.include_router(rutas.router)
app.include_router(web_publica.router)
app.add_middleware(SessionMiddleware, secret_key="prueba")
web = TestClient(app)


def _dia(n):
    return (date.today() + timedelta(days=n)).isoformat()


def _evento(titulo, dias, asistentes=0, **k):
    return str(db.eventos_ipidet.insert_one({
        "titulo": titulo, "fecha": _dia(dias), "estado": "activo", "publicar_web": True, "tipo_evento": "Conversatorio",
        "zoom_registrants": [{"email": f"p{i}@ejemplo.com", "asistio": True} for i in range(asistentes)], **k}).inserted_id)


def _limpiar_cache():
    catalogos.invalidar()
    rutas._VITRINA.clear()


class Web(unittest.TestCase):
    def setUp(self):
        for c in ("eventos_ipidet", "publico", "config", "productos"):
            db[c].delete_many({})
        db.config.insert_one({"_id": "sitio_config", "publicada": True, "url_base": "https://ejemplo.com/web"})
        _limpiar_cache()

    def test_proximos_y_realizados_van_separados(self):
        _evento("Foro pasado", -20, 30)
        _limpiar_cache()
        for ruta in ("/web", "/web/eventos"):
            html = web.get(ruta).text
            self.assertIn("Pronto anunciaremos el próximo evento", html)
            self.assertIn("Eventos realizados", html)
            self.assertNotIn("Último evento", html)
        libre = _evento("Taller abierto", 10, inscripcion_web=True, cobro="gratuito")
        _evento("Taller lleno", 12, inscripcion_web=True, cupo_max=1, inscritos=[{"member_id": "IPIDET-9999"}])
        _evento("Taller externo", 14, link_registro="https://ejemplo.com/registro")
        _limpiar_cache()
        html = web.get("/web/eventos").text
        proximos, realizados = html.split('id="realizados"')
        self.assertIn("Taller abierto", proximos)
        self.assertNotIn("Taller abierto", realizados)
        self.assertNotIn("Foro pasado", proximos)
        self.assertRegex(proximos, rf'href="/web/eventos/{libre}">Inscribirme')
        self.assertIn("Cupos completos", proximos)
        self.assertRegex(proximos, r'href="https://ejemplo.com/registro"[^>]*>Inscribirme')

    def test_solo_se_muestra_la_asistencia_alta(self):
        chico, grande = _evento("Chico", -5, 27), _evento("Grande", -6, 109)
        _limpiar_cache()
        html = web.get("/web/eventos").text
        self.assertIn("109 en vivo", html)
        self.assertNotIn("27 en vivo", html)
        self.assertNotIn("27 profesionales", web.get(f"/web/eventos/{chico}").text)
        self.assertIn("109 profesionales", web.get(f"/web/eventos/{grande}").text)
        self.assertIn("+100", [c["valor"] for c in vitrina.cifras({}, 1)])   # 136 asistencias → «+100»

    def test_enlaces_oficiales_sin_logo(self):
        html = web.get("/web").text
        self.assertNotIn("enlaces/sunat.png", html)
        self.assertIn("sunat.gob.pe", html)
        self.assertIn("enlaces/iladt.svg", html)

    def test_vista_previa_al_compartir(self):
        from PIL import Image
        ev = _evento("Precios de transferencia: qué cambia", 8, descripcion="Con \"comillas\" & signos.")
        _limpiar_cache()
        for ruta in ("/web", "/web/eventos", f"/web/eventos/{ev}"):
            html = web.get(ruta).text
            img = re.search(r'property="og:image" content="https://ejemplo\.com(/web/compartir/[^"]+\.jpg\?v=\w+)"', html)
            self.assertTrue(img, ruta)
            r = web.get(img.group(1))
            self.assertEqual((r.status_code, r.headers["content-type"]), (200, "image/jpeg"))
            self.assertEqual(Image.open(io.BytesIO(r.content)).size, (1200, 630))
            self.assertLess(len(r.content), 300_000)   # WhatsApp descarta las imágenes pesadas
        self.assertIn('content="Precios de transferencia: qué cambia — IPIDET"', html)
        oculto = _evento("Reunión interna", 3, publicar_web=False)
        self.assertEqual(web.get(f"/web/compartir/evento/{oculto}.jpg").status_code, 404)

    def test_boletin_pide_consentimiento(self):
        r = web.post("/api/web/suscribir", json={"email": "ana@ejemplo.com"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(db.publico.count_documents({}), 0)
        db.publico.insert_one({"email": "ana@ejemplo.com", "sin_avisos": True, "tags": []})
        self.assertEqual(web.post("/api/web/suscribir", json={"email": "ana@ejemplo.com", "acepta": True}).status_code, 200)
        p = db.publico.find_one({"email": "ana@ejemplo.com"})
        self.assertFalse(p["sin_avisos"])
        self.assertTrue(p["consentimiento_boletin"]["fecha"])
        casilla = re.sub(r"<[^>]+>", "", re.search(r'name="acepta" required> <span>(.*?)</span>', web.get("/web").text).group(1))
        self.assertEqual(casilla, web_publica.TEXTO_CONSENTIMIENTO)

    def test_cuota_y_requisitos_en_el_inicio(self):
        db.productos.insert_one({"tipo": "cuota_anual", "precio": 780.0, "activo": True, "periodo": catalogos.get_periodo_actual()})
        _limpiar_cache()
        html = web.get("/web").text
        self.assertIn("780", html.split('id="cuota"')[1][:1500])
        self.assertIn("dos asociados como proponentes", html)


if __name__ == "__main__":
    unittest.main()
