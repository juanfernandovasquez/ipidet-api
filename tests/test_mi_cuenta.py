"""Mi cuenta de la página web: «Mis datos» a la vista, directorio y eventos a los que asistió."""
import unittest

from tests import db
from tests.test_sitio import _evento, _limpiar_cache
from fastapi.testclient import TestClient

from webapp import app as panel
from webapp.sitio import cuentas

M, OTRO = "IPIDET-9001", "IPIDET-9002"


class MiCuenta(unittest.TestCase):
    def setUp(self):
        for c in ("eventos_ipidet", "members", "web_cuentas", "web_sesiones", "config"):
            db[c].delete_many({})
        db.config.insert_one({"_id": "sitio_config", "publicada": True})
        _limpiar_cache()

    def _html(self, socio=True):
        if socio:
            db.members.insert_one({"member_id": M, "nombres": "Ana", "apellidos": "PRUEBA", "estado": "activo",
                                   "emails": [{"email": "ana@ejemplo.com", "estado": "habilitado", "principal": True}]})
        cid = db.web_cuentas.insert_one({"email": "ana@ejemplo.com", "nombre": "Ana", "apellido": "Prueba",
                                         "perfil_completo": True}).inserted_id
        r = TestClient(panel.app, cookies={"ipidet_web": cuentas.abrir_sesion(cid)}).get("/web/cuenta")
        self.assertEqual(r.status_code, 200)
        return r.text

    def test_mis_datos_va_segundo_y_trae_el_directorio(self):
        html = self._html()
        self.assertLess(html.index('id="t-datos"'), html.index('id="t-eventos"'))
        panel_datos = html.split('id="p-datos"')[1]
        self.assertLess(panel_datos.index('id="directorio-pref"'), panel_datos.index("Datos para tus comprobantes"))
        self.assertIn("Aún no apareces en el directorio", html)

    def test_eventos_por_asistencia(self):
        def zoom(asistio, mid=M):
            return {"zoom_registrants": [{"email": "z@ejemplo.com", "member_id": mid, "asistio": asistio}]}
        _evento("Foro uno", -20, **zoom(True))
        _evento("Foro dos", -30, **zoom(False))
        _evento("Foro tres", 10, inscritos=[{"member_id": M, "asistio": None}])
        _evento("Foro ajeno", -15, **zoom(True, OTRO))
        _evento("Foro mixto", -40, inscritos=[{"member_id": M, "asistio": None}, {"member_id": OTRO, "asistio": True}])
        mios = self._html().split('id="p-eventos"')[1].split('role="tabpanel"')[0]
        proximos, resto = mios.split("Eventos a los que asististe (1)")
        asistidos, otros = resto.split("sin asistencia registrada (2)")
        self.assertIn("Foro tres", proximos)
        self.assertIn("Foro uno", asistidos)
        self.assertIn("Foro dos", otros)
        self.assertIn("Foro mixto", otros)
        self.assertNotIn("Foro ajeno", mios)

    def test_quien_no_es_socio_ve_su_asistencia_por_correo(self):
        _evento("Foro abierto", -20, zoom_registrants=[{"email": "Ana@ejemplo.com", "asistio": True},
                                                       {"email": "ana@ejemplo.com", "asistio": False}])
        self.assertIn("Eventos a los que asististe (1)", self._html(socio=False))


if __name__ == "__main__":
    unittest.main()
