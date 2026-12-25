"""El documento se pide al crear la cuenta y de ahí sale el nombre en todo lo demás; lo anterior sigue como estaba.
Servicio simulado y datos inventados."""
import unittest
from unittest import mock

from bson import ObjectId
from fastapi.testclient import TestClient

from tests import db, limpiar
from tests.test_sitio import _limpiar_cache

from webapp import app as appmod, consulta_documento as cd, db as pdb  # noqa: E402
from webapp.sitio import avisos, cuentas  # noqa: E402

PERSONAS = {"00000011": ("ANA MARÍA", "PRUEBA FICTICIA"), "00000012": ("BETO", "PRUEBA FICTICIA")}
NUEVA = {"tipo_documento": "dni", "numero_documento": "00000011", "nombre": "Escrito", "apellido": "A Mano", "acepta": True}


def oficial(dni):
    if dni not in PERSONAS:
        return {"error": "no responde"}
    n, a = PERSONAS[dni]
    return {"nombres": n, "apellidos": a, "nombre": f"{a} {n}"}


class Identidad(unittest.TestCase):
    def setUp(self):
        limpiar()
        for c in ("web_cuentas", "web_sesiones", "web_limites", "members", "publico", "config", "comprobantes"):
            db[c].delete_many({})
        db.config.insert_one({"_id": "sitio_config", "publicada": True})
        _limpiar_cache()
        self.avisos = []
        for objetivo, nombre, valor in ((cd, "persona_de_dni", oficial), (avisos, "equipo", self.avisos.append)):
            p = mock.patch.object(objetivo, nombre, valor)
            p.start()
            self.addCleanup(p.stop)

    def entrar(self, email="ana@ejemplo.com", **campos):
        cid = db.web_cuentas.insert_one({"email": email, "nombre": "", "apellido": "", "perfil_completo": False, **campos}).inserted_id
        self.web = TestClient(appmod.app, cookies={"ipidet_web": cuentas.abrir_sesion(cid)})
        self.cid = cid
        return self.web

    def cuenta(self):
        return db.web_cuentas.find_one({"_id": self.cid})

    def socio(self, **k):
        db.members.insert_one({"member_id": "IPIDET-9001", "nombres": "Ana", "apellidos": "PRUEBA", "estado": "activo",
                               "celular": "900000000",
                               "emails": [{"email": "ana@ejemplo.com", "estado": "habilitado", "principal": True}], **k})

    def test_cuenta_nueva_con_dni(self):
        w = self.entrar()
        self.assertIn('data-dni="/web/api/dni"', w.get("/web/completar").text)
        self.assertEqual(w.post("/web/api/dni", json={"dni": "00000011"}).json()["apellido"], "Prueba Ficticia")
        r = w.post("/web/api/perfil", json={k: v for k, v in NUEVA.items() if k != "numero_documento"})
        self.assertIn("numero_documento", r.json()["campos"])
        self.assertFalse(self.cuenta()["perfil_completo"])
        self.assertEqual(w.post("/web/api/perfil", json=NUEVA).status_code, 200)
        c, pub = self.cuenta(), db.publico.find_one({})
        self.assertEqual((c["nombre"], c["apellido"]), ("Ana María", "Prueba Ficticia"))    # no lo escrito a mano
        self.assertEqual(c["documento"], {"tipo": "dni", "numero": "00000011", "verificado": True})
        self.assertEqual((pub["nombre"], pub["apellido"], pub["dni"]), ("Ana María", "Prueba Ficticia", "00000011"))
        # Ya con documento: no consulta más nombres ni deja cambiar el suyo
        self.assertFalse(w.post("/web/api/dni", json={"dni": "00000012"}).json()["encontrado"])
        self.assertEqual(w.post("/web/api/mis-datos", json={"nombre": "Otra", "apellido": "Persona", "tipo": "boleta"}).status_code, 200)
        c = self.cuenta()
        self.assertEqual((c["nombre"], c["facturacion"]["dni"]), ("Ana María", "00000011"))
        html = w.get("/web/cuenta").text
        self.assertIn("Según tu DNI", html)
        self.assertIn("DNI 00000011", html)
        from webapp.sitio import identidad
        d = identidad.para_boleta(cuentas.de_cuenta(c), {"comp_tipo": "boleta", "comp_nombre": "Otra", "dni": "1"})
        self.assertEqual((d["comp_nombre"], d["dni"]), ("Ana María Prueba Ficticia", "00000011"))

    def test_un_documento_una_cuenta(self):
        self.entrar().post("/web/api/perfil", json=NUEVA)
        r = self.entrar("otra@ejemplo.com").post("/web/api/perfil", json=NUEVA)
        self.assertEqual(r.status_code, 400)
        self.assertFalse(self.cuenta()["perfil_completo"])

    def test_topes_y_sin_sesion(self):
        w = self.entrar()
        r = [w.post("/web/api/dni", json={"dni": "00000011"}).json()["encontrado"] for _ in range(8)]
        self.assertEqual(r, [True] * 6 + [False] * 2)
        self.assertEqual(TestClient(appmod.app).post("/web/api/dni", json={"dni": "00000011"}).status_code, 401)

    def test_sin_servicio_u_otro_documento_se_escribe(self):
        self.assertEqual(self.entrar().post("/web/api/perfil", json={**NUEVA, "numero_documento": "00000099"}).status_code, 200)
        self.assertEqual((self.cuenta()["nombre"], self.cuenta()["documento"]["verificado"]), ("Escrito", False))
        r = self.entrar("ext@ejemplo.com").post("/web/api/perfil", json={**NUEVA, "tipo_documento": "ce", "numero_documento": "001234567"})
        self.assertEqual(r.status_code, 200)

    def test_socio_nuevo_en_la_web_completa_su_ficha(self):
        self.socio()
        w = self.entrar()
        self.assertEqual(w.post("/web/api/perfil", json={**NUEVA, "numero_documento": "00000012"}).status_code, 400)   # su hermano
        self.assertEqual(w.post("/web/api/perfil", json=NUEVA).status_code, 200)
        m = db.members.find_one({})
        self.assertEqual((m["dni"], m["celular"], m["apellidos"]), ("00000011", "900000000", "PRUEBA"))

    def test_dni_de_un_socio_no_da_acceso(self):
        self.socio(dni="00000011")
        w = self.entrar("extrana@ejemplo.com")
        self.assertEqual(w.post("/web/api/perfil", json=NUEVA).status_code, 200)
        self.assertIsNone(cuentas.de_cuenta(self.cuenta())["socio"])
        self.assertTrue(any("IPIDET-9001" in a for a in self.avisos))

    def test_lo_anterior_sigue_igual_y_se_completa_al_actualizar(self):
        self.socio()
        w = self.entrar(perfil_completo=True, nombre="Ana", apellido="Prueba")
        self.assertEqual(w.get("/web/cuenta", follow_redirects=False).status_code, 200)
        self.assertEqual(w.post("/web/api/mis-datos", json={"celular": "900000001", "tipo": "boleta"}).status_code, 200)
        self.assertEqual(w.post("/web/api/mis-datos", json={"dni": "00000012", "tipo": "boleta"}).status_code, 400)
        self.assertFalse(db.members.find_one({}).get("dni"))
        self.assertEqual(w.post("/web/api/mis-datos", json={"dni": "00000011", "tipo": "boleta"}).status_code, 200)
        self.assertEqual(db.members.find_one({})["dni"], "00000011")
        self.assertTrue(self.cuenta()["documento"]["verificado"])
        # Cuenta anterior de quien no es socio
        w = self.entrar("beto@ejemplo.com", perfil_completo=True, nombre="Beto", apellido="Prueba")
        self.assertIn('name="numero_documento"', w.get("/web/cuenta").text)
        base = {"nombre": "Beto", "apellido": "Prueba", "tipo": "boleta", "tipo_documento": "dni"}
        self.assertEqual(w.post("/web/api/mis-datos", json={**base, "numero_documento": ""}).status_code, 200)
        self.assertNotIn("documento", self.cuenta())
        self.assertEqual(w.post("/web/api/mis-datos", json={**base, "numero_documento": "00000012"}).status_code, 200)
        self.assertEqual((self.cuenta()["apellido"], self.cuenta()["facturacion"]["dni"]), ("Prueba Ficticia", "00000012"))

    def test_padron_exige_documento_a_los_nuevos(self):
        for dni in ("", "123", "00000000", "1234567"):
            with self.assertRaises(ValueError):
                pdb.create_member("PRUEBA", "Ana", ubicacion="Lima", cuota_desde="2027", dni=dni)
        pdb.create_member("PRUEBA", "Ana", ubicacion="Lima", cuota_desde="2027", dni="00000011")
        with self.assertRaises(ValueError):
            pdb.create_member("OTRA", "Persona", ubicacion="Lima", cuota_desde="2027", dni="00000011")
        self.assertEqual(db.members.count_documents({}), 1)

    def test_aviso_actualiza_tus_datos(self):
        self.socio()
        w = self.entrar(perfil_completo=True, nombre="Ana", apellido="Prueba")
        self.assertIn("Nos falta tu DNI.", w.get("/web/cuenta").text)
        db.members.update_one({}, {"$set": {"dni": "00000011"}})
        self.assertNotIn("Actualiza tus datos", w.get("/web/cuenta").text)
        db.members.update_one({}, {"$set": {"celular": ""}})
        self.assertIn("Nos falta tu celular.", w.get("/web/cuenta").text)
        w = self.entrar("beto@ejemplo.com", perfil_completo=True, nombre="Beto", apellido="Prueba")
        self.assertIn("Nos falta tu documento de identidad.", w.get("/web/cuenta").text)

    def test_boleta_emitida_completa_la_ficha(self):
        def boleta(**k):
            return str(db.comprobantes.insert_one({"tipo": "boleta", "estado": "emitido", "numero": "B001-1", "destinatario_id": "IPIDET-9001",
                                                   "destinatario_dni": "00000011", "destinatario_nombre": "PRUEBA, Ana", **k}).inserted_id)
        dni = lambda: db.members.find_one({"member_id": "IPIDET-9001"}).get("dni")  # noqa: E731
        self.socio()
        for mal in ({"estado": "pre_registrado"}, {"tipo": "factura"}, {"destinatario_id": ""}, {"destinatario_dni": ""},
                    {"destinatario_dni": "00000012"},                                             # el de su hermano
                    {"destinatario_dni": "00000099", "destinatario_nombre": "Otra Persona"}):     # sin consulta y otro nombre
            self.assertFalse(cd.completar_ficha(boleta(**mal)), mal)
        self.assertIsNone(dni())
        # Plataforma: recién cuando SUNAT la acepta
        appmod._al_quedar_emitido(boleta(estado="pre_registrado"))
        self.assertEqual(dni(), "00000011")
        self.assertEqual(len(db.members.find_one({})["comentarios"]), 1)
        self.assertFalse(cd.completar_ficha(boleta(destinatario_dni="00000099", destinatario_nombre="Ana Prueba")))   # no reemplaza
        self.assertEqual(dni(), "00000011")
        # Un DNI que ya es de otro socio no se repite; sin servicio basta que la boleta diga su mismo nombre
        db.members.insert_one({"member_id": "IPIDET-9002", "nombres": "Ana", "apellidos": "PRUEBA", "emails": []})
        self.assertFalse(cd.completar_ficha(boleta(destinatario_id="IPIDET-9002")))
        self.assertTrue(cd.completar_ficha(boleta(destinatario_id="IPIDET-9002", destinatario_dni="00000099")))

    def test_solicitud_usa_lo_de_la_cuenta(self):
        from webapp.sitio import admision
        w = self.entrar()
        w.post("/web/api/perfil", json=NUEVA)
        pub = db.publico.find_one({})
        db.postulantes.insert_one({"prospecto_id": str(pub["_id"]), "etapa": "consulta", "historial": []})
        html = w.get("/web/postulacion").text
        self.assertNotIn('name="numero_documento"', html)
        self.assertIn("Prueba Ficticia", html)
        sol = admision.guardar_solicitud(db.postulantes.find_one({}), {"nombres": "X", "numero_documento": "9"},
                                         cuentas.de_cuenta(self.cuenta()))
        self.assertEqual((sol["nombres"], sol["numero_documento"]), ("Ana María", "00000011"))


if __name__ == "__main__":
    unittest.main()
