"""Mi cuenta de la página web: «Mis datos» a la vista, directorio y eventos a los que asistió."""
import unittest
from datetime import datetime

from tests import db
from tests.test_sitio import _evento, _limpiar_cache
from fastapi.testclient import TestClient

from webapp import app as panel
from webapp.sitio import cuentas

M, OTRO = "IPIDET-9001", "IPIDET-9002"


class MiCuenta(unittest.TestCase):
    def setUp(self):
        for c in ("eventos_ipidet", "members", "cv", "web_cuentas", "web_sesiones", "config"):
            db[c].delete_many({})
        db.config.insert_one({"_id": "sitio_config", "publicada": True})
        _limpiar_cache()

    def _html(self, socio=True):
        if socio:
            db.members.insert_one({"member_id": M, "nombres": "Ana", "apellidos": "PRUEBA", "estado": "activo",
                                   "fecha_ingreso": datetime(2015, 3, 9),
                                   "emails": [{"email": "ana@ejemplo.com", "estado": "habilitado", "principal": True}]})
        cid = db.web_cuentas.insert_one({"email": "ana@ejemplo.com", "nombre": "Ana", "apellido": "Prueba",
                                         "perfil_completo": True}).inserted_id
        self.web = TestClient(panel.app, cookies={"ipidet_web": cuentas.abrir_sesion(cid)})
        r = self.web.get("/web/cuenta")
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

    def test_un_solo_boton_guarda_todo_o_nada(self):
        datos_html = self._html().split('id="p-datos"')[1]
        self.assertEqual(datos_html.count('type="submit"'), 1)
        self.assertIn("9 de marzo de 2015", datos_html)
        self.assertNotIn('name="fecha_ingreso"', datos_html)
        self.assertIn('name="experiencia__0__cargo"', datos_html)
        datos = {"dni": "00000001", "centro_trabajo": "Estudio Inventado", "acepta_avisos": True, "visible": True,
                 "mostrar_trabajo": True, "tipo": "factura", "ruc": "20100000009", "razon_social": "EMPRESA S.A.C.",
                 "direccion": "AV. FICTICIA 123", "linkedin": "linkedin.com/in/ana-prueba",
                 "experiencia__0__cargo": "Socia", "experiencia__0__hasta": "actual", "resumen": "Tributarista"}
        guardar = lambda **k: self.web.post("/web/api/mis-datos", json={**datos, **k})
        ficha = lambda: db.members.find_one({"member_id": M})
        for malo in ({"ruc": "20100000001"}, {"dni": "123"}, {"experiencia__0__desde": "ayer"}):
            self.assertEqual(guardar(**malo).status_code, 400)
            self.assertFalse(ficha().get("centro_trabajo"))
            self.assertNotIn("directorio", ficha())
            self.assertEqual(db.cv.count_documents({}), 0)
            self.assertNotIn("facturacion", db.web_cuentas.find_one({}))
        r = guardar()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("Apareces en el directorio", r.json()["mensaje"])
        self.assertEqual(ficha()["centro_trabajo"], "Estudio Inventado")
        self.assertTrue(ficha()["directorio"]["mostrar"]["trabajo"])
        self.assertFalse(ficha()["directorio"]["mostrar"]["celular"])
        cv = db.cv.find_one({"member_id": M})
        self.assertEqual((cv["experiencia"][0]["cargo"], cv["resumen"]), ("Socia", "Tributarista"))
        self.assertEqual((cv["linkedin"], ficha()["linkedin"]), ("", "https://linkedin.com/in/ana-prueba"))
        self.assertEqual(ficha()["fecha_ingreso"], datetime(2015, 3, 9))
        # Cambia a boleta: los campos de factura no viajan y se conservan para la próxima vez
        for k in ("ruc", "razon_social", "direccion"):
            datos.pop(k)
        self.assertEqual(guardar(tipo="boleta").status_code, 200)
        f = db.web_cuentas.find_one({})["facturacion"]
        self.assertEqual((f["tipo"], f["ruc"], f["razon_social"]), ("boleta", "20100000009", "EMPRESA S.A.C."))

    def test_lo_que_no_toca_queda_como_en_el_panel(self):
        self._html()
        antiguo = {"dni": "1234567", "celular": "900000001 / 900000002 ofic #12345", "fecha_nacimiento": datetime(2020, 5, 4),
                   "linkedin": "https://www.linkedin.com/in/ana"}
        db.members.update_one({"member_id": M}, {"$set": {**antiguo, "titulo": "Economista", "ubicacion": "Arequipa"}})
        html = self.web.get("/web/cuenta").text
        for x in ("Economista", "Arequipa", 'value="2020-05-04"', 'value="1234567"', "900000001 / 900000002 ofic #12345"):
            self.assertIn(x, html)
        envio = {**antiguo, "fecha_nacimiento": "2020-05-04", "centro_trabajo": "Estudio Nuevo", "tipo": "boleta"}
        r = self.web.post("/web/api/mis-datos", json=envio)
        self.assertEqual(r.status_code, 200, r.text)
        m = db.members.find_one({"member_id": M})
        self.assertEqual({k: m[k] for k in antiguo}, antiguo)
        self.assertEqual(m["centro_trabajo"], "Estudio Nuevo")
        self.assertEqual(self.web.post("/web/api/mis-datos", json={**envio, "fecha_nacimiento": "1980-02-03"}).status_code, 200)
        self.assertEqual(str(db.members.find_one({"member_id": M})["fecha_nacimiento"])[:10], "1980-02-03")
        self.assertEqual(self.web.post("/web/api/mis-datos", json={**envio, "dni": "12"}).status_code, 400)

    def test_el_panel_ve_el_directorio_y_el_cv(self):
        self._html()
        self.assertIn("Aparecer y elegir qué mostrar", self.web.get("/web/directorio").text)
        self.web.post("/web/api/mis-datos", json={"visible": True, "mostrar_titulo": True, "tipo": "boleta",
                                                  "experiencia__0__cargo": "Gerenta tributaria"})
        self.assertIn("Cambiar qué se ve de mí", self.web.get("/web/directorio").text)
        d = panel._web_de_socio(db.members.find_one({"member_id": M}))
        self.assertTrue(d["dir_visible"])
        self.assertEqual(d["dir_muestra"], ["profesión"])
        self.assertEqual(d["cv_web"]["experiencia"][0]["cargo"], "Gerenta tributaria")

    def test_quien_no_es_socio_tambien_guarda(self):
        self._html(socio=False)
        r = self.web.post("/web/api/mis-datos", json={"nombre": "Ana", "apellido": "Prueba", "tipo": "boleta", "dni": "00000001"})
        self.assertEqual(r.json(), {"ok": True, "mensaje": "Tus datos quedaron guardados."})
        self.assertEqual(db.web_cuentas.find_one({})["facturacion"]["dni"], "00000001")


if __name__ == "__main__":
    unittest.main()
