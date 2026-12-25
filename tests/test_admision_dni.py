"""La postulación en línea se envía con los nombres y apellidos del DNI, y así llegan a la cuenta, a Público y al padrón.
Servicio simulado y datos inventados."""
import unittest
from unittest import mock

from bson import ObjectId
from fastapi.testclient import TestClient

from tests import db, limpiar

from webapp import app as appmod, consulta_documento as cd  # noqa: E402
from webapp.sitio import admision, avisos, cuentas, rutas  # noqa: E402

OFICIAL = {"nombres": "ANA MARÍA", "apellidos": "PRUEBA FICTICIA", "nombre": "PRUEBA FICTICIA ANA MARÍA"}
DATOS = {"nombres": "Ana Maria", "apellidos": "Prueba", "tipo_documento": "dni", "numero_documento": "00000011",
         "fecha_nacimiento": "1985-05-05", "celular": "900000000", "profesion": "Derecho", "universidad": "Universidad Inventada",
         "anio_titulo": "2010", "experiencia__0__cargo": "Asesora", "experiencia__0__organizacion": "Empresa Inventada",
         "experiencia__0__desde": "2015", "experiencia__0__hasta": "actual", "accion": "enviar"}


class NombreSegunDni(unittest.TestCase):
    def setUp(self):
        limpiar()
        db.web_limites.delete_many({})
        self.pub = db.publico.insert_one({"nombre": "Ana", "apellido": "Ana", "email": "ana@ejemplo.test"}).inserted_id
        self.pos = db.postulantes.insert_one({"prospecto_id": str(self.pub), "etapa": "consulta", "historial": []}).inserted_id
        self.cuenta = cuentas.cuentas_col.insert_one({"email": "ana@ejemplo.test", "nombre": "Ana", "apellido": "Ana"}).inserted_id
        persona = {"id": str(self.cuenta), "email": "ana@ejemplo.test", "socio": False, "member_id": None}
        self.oficial = dict(OFICIAL)
        for objetivo, nombre, valor in ((rutas, "_con_cuenta", lambda request: persona),
                                        (cd, "persona_de_dni", lambda dni: self.oficial),
                                        (avisos, "equipo", lambda *a, **k: None),
                                        (avisos, "solicitud_enviada", lambda *a, **k: None)):
            p = mock.patch.object(objetivo, nombre, valor)
            p.start()
            self.addCleanup(p.stop)
        self.c = TestClient(appmod.app, base_url="https://testserver", headers={"origin": "https://testserver"})

    def enviar(self, **k):
        with mock.patch.object(rutas.config, "publicada", lambda *a, **kw: True, create=True):
            return self.c.post("/web/api/postulacion/solicitud", json={**DATOS, **k})

    def web(self):
        return db.postulantes.find_one({"_id": self.pos})["web"]

    def test_queda_el_nombre_oficial_en_todos_lados(self):
        r = self.enviar()
        self.assertEqual(r.status_code, 200, r.text)
        w = self.web()
        esperado = ("Ana María", "Prueba Ficticia")
        self.assertEqual((w["solicitud"]["nombres"], w["solicitud"]["apellidos"], w["nombre_verificado"]), (*esperado, "si"))
        self.assertEqual(w["huella"], admision._huella(w["solicitud"], w["cv_enviado"]))
        pub, cta = db.publico.find_one({"_id": self.pub}), cuentas.cuentas_col.find_one({"_id": ObjectId(self.cuenta)})
        self.assertEqual((pub["nombre"], pub["apellido"], pub["dni"]), (*esperado, "00000011"))
        self.assertEqual((cta["nombre"], cta["apellido"]), esperado)

    def test_dni_de_otra_persona_no_se_envia_ni_revela_el_nombre(self):
        self.oficial = {"nombres": "BETO", "apellidos": "PRUEBA SECRETA", "nombre": "PRUEBA SECRETA BETO"}
        r = self.enviar()
        self.assertEqual(r.status_code, 400)
        self.assertIn("numero_documento", r.json()["campos"])
        self.assertNotIn("secreta", r.text.lower())
        self.assertNotEqual(self.web()["estado"], "enviada")

    def test_sin_servicio_u_otro_documento_se_envia_sin_comprobar(self):
        self.oficial = {"error": "no responde"}
        self.assertEqual(self.enviar().status_code, 200)
        self.assertEqual((self.web()["nombre_verificado"], self.web()["solicitud"]["apellidos"]), ("no", "Prueba"))

    def test_tope_de_intentos(self):
        self.oficial = {"nombres": "BETO", "apellidos": "OTRO", "nombre": "OTRO BETO"}
        textos = [self.enviar().text for _ in range(9)]
        self.assertIn("muchas veces", textos[-1])


if __name__ == "__main__":
    unittest.main()
