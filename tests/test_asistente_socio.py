"""Asistente de un socio: copias de sus correos y acceso a sus temas en la página web, sin ser el socio."""
import asyncio
import unittest
from unittest import mock

from tests import db
from tests.test_sitio import _evento, _limpiar_cache
from fastapi.testclient import TestClient

from webapp import app as panel
from webapp import asistentes, bajas, db as pdb, mailer
from webapp.sitio import avisos, cuentas, ordenes

M, OTRO, AYUDA = "IPIDET-9001", "IPIDET-9002", "ayuda@ejemplo.com"


def _socio(mid, correo, **extra):
    db.members.insert_one({"member_id": mid, "nombres": "Ana", "apellidos": "PRUEBA " + mid[-1], "estado": "activo", "dni": "0000000" + mid[-1],
                           "emails": [{"email": correo, "estado": "habilitado", "principal": True}], **extra})


class Asistente(unittest.TestCase):
    def setUp(self):
        for c in ("eventos_ipidet", "members", "cv", "web_cuentas", "web_sesiones", "web_ordenes", "web_limites", "config", "payments",
                  "productos", "comprobantes", "publico", "postulantes", "correos"):
            db[c].delete_many({})
        db.config.insert_one({"_id": "sitio_config", "publicada": True})
        _limpiar_cache()
        _socio(M, "ana@ejemplo.com")
        _socio(OTRO, "otro@ejemplo.com")
        prod = str(db.productos.insert_one({"nombre": "Cuota", "tipo": "cuota_anual", "precio": 500, "periodo": "2026", "activo": True}).inserted_id)
        self.pago, self.ajeno = (str(db.payments.insert_one({"member_id": m, "periodo": "2026", "estado": "debe", "producto_id": prod}).inserted_id)
                                 for m in (M, OTRO))

    def _poner(self, copia=True, acceso=True, mid=M, email=AYUDA):
        return asistentes.guardar(mid, asistentes.validar(mid, "Luz Apoyo", email, copia, acceso), "x@ejemplo.com")

    def _web(self, email=AYUDA):
        cid = db.web_cuentas.insert_one({"email": email, "nombre": "Luz", "apellido": "Apoyo", "perfil_completo": True}).inserted_id
        return TestClient(panel.app, cookies={"ipidet_web": cuentas.abrir_sesion(cid)}, follow_redirects=False)

    # ── Datos ──
    def test_validaciones(self):
        for nombre, email, c, a in (("", AYUDA, 1, 1), ("Luz", "malo", 1, 1), ("Luz", AYUDA, 0, 0), ("Luz", "Ana@ejemplo.com", 1, 1)):
            with self.assertRaises(ValueError):
                asistentes.validar(M, nombre, email, c, a)
        self.assertTrue(self._poner())
        self.assertFalse(self._poner())                      # guardar lo mismo no cambia nada
        with self.assertRaises(ValueError):
            pdb.add_email(M, AYUDA)                          # con su correo en la ficha entraría como el socio

    # ── Copias ──
    def test_copias(self):
        self._poner(acceso=False)
        self.assertEqual(asistentes.sumar_copias("ANA@ejemplo.com", None), [AYUDA])
        self.assertEqual(asistentes.sumar_copias(["ana@ejemplo.com"], ["Ayuda@ejemplo.com"]), ["Ayuda@ejemplo.com"])
        self.assertIsNone(asistentes.sumar_copias("otro@ejemplo.com", None))
        db.members.update_one({"member_id": OTRO}, {"$push": {"emails": {"email": "ana@ejemplo.com"}}})
        self.assertIsNone(asistentes.sumar_copias("ana@ejemplo.com", None))      # correo en dos fichas: no se sabe de quién
        db.members.update_one({"member_id": OTRO}, {"$pull": {"emails": {"email": "ana@ejemplo.com"}}})
        pdb.registrar_rebote(AYUDA, "hard", "no existe", "brevo")
        self.assertIsNone(asistentes.sumar_copias("ana@ejemplo.com", None))

    def test_todo_envio_la_copia_menos_los_codigos(self):
        self._poner()
        with mock.patch.object(mailer, "BREVO_API_KEY", "x"), mock.patch.object(mailer, "_send_api") as uno, \
                mock.patch.object(mailer, "_send_bulk_api", return_value=[]) as varios:
            avisos.correo("ana@ejemplo.com", "Pago confirmado", ["Listo."])
            self.assertIn(AYUDA, str(uno.call_args))
            for enviar in (lambda: avisos.codigo("ana@ejemplo.com", "123456", 10),
                           lambda: avisos.correo("ana@ejemplo.com", "Código del panel", ["x"], None, "123456")):
                uno.reset_mock()
                enviar()
                self.assertTrue(uno.called)
                self.assertNotIn(AYUDA, str(uno.call_args))
            asyncio.run(mailer.send_bulk([{"to": c, "subject": "s", "html_body": "h"} for c in ("ana@ejemplo.com", "otro@ejemplo.com")]))
            m = varios.call_args.args[0]
            self.assertEqual([x.get("cc") for x in m], [[AYUDA], None])

    # ── Acceso ──
    def test_ve_y_paga_solo_lo_de_su_asociado(self):
        self._poner()
        web = self._web()
        self.assertIn("Gestionas los temas de Ana Prueba 1", web.get("/web/cuenta").text)
        html = web.get(f"/web/asistente/{M}").text
        self.assertIn("500", html)
        self.assertEqual(web.get(f"/web/asistente/{OTRO}").status_code, 404)
        self.assertEqual(web.post(f"/web/api/asistente/{OTRO}/cuotas", json={"payment_id": self.ajeno}).status_code, 404)
        self.assertGreaterEqual(web.post(f"/web/api/asistente/{M}/cuotas", json={"payment_id": self.ajeno}).status_code, 400)
        r = web.post(f"/web/api/asistente/{M}/cuotas", json={"payment_id": self.pago})
        self.assertEqual(r.status_code, 200, r.text)
        o = db.web_ordenes.find_one()
        self.assertEqual((o["member_id"], o["email"], o["gestor"]["email"], o["historial"][0]["usuario"]), (M, "ana@ejemplo.com", AYUDA, AYUDA))
        self.assertEqual(web.get(f"/web/pagar/{o['_id']}").status_code, 200)
        self.assertEqual(self._web("ana@ejemplo.com").get(f"/web/pagar/{o['_id']}").status_code, 200)     # el socio también la ve
        self.assertEqual(self._web("nadie@ejemplo.com").get(f"/web/pagar/{o['_id']}").status_code, 404)
        self.assertEqual(db.payments.find_one({"member_id": M})["estado"], "debe")
        asistentes.guardar(M, None, "x@ejemplo.com")                                                      # al quitarla, pierde todo
        for ruta in (f"/web/asistente/{M}", f"/web/pagar/{o['_id']}"):
            self.assertEqual(web.get(ruta).status_code, 404)
        self.assertEqual(web.post(f"/web/api/ordenes/{o['_id']}/anular", json={}).status_code, 404)

    def test_anula_y_vuelve_a_sus_temas(self):
        self._poner()
        web = self._web()
        web.post(f"/web/api/asistente/{M}/cuotas", json={"payment_id": self.pago})
        r = web.post(f"/web/api/ordenes/{db.web_ordenes.find_one()['_id']}/anular", json={})
        self.assertEqual((r.status_code, r.json()["ir"]), (200, f"/web/asistente/{M}"))

    def test_inscribe_al_asociado_no_a_ella(self):
        self._poner()
        _evento("Foro abierto", 10, inscripcion_web=True, publicar_web=True, cobro="gratuito")
        ev = db.eventos_ipidet.find_one()
        web = self._web()
        self.assertIn("Foro abierto", web.get(f"/web/asistente/{M}").text)
        r = web.post(f"/web/api/asistente/{M}/eventos/{ev['_id']}", json={})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([i["member_id"] for i in db.eventos_ipidet.find_one()["inscritos"]], [M])
        self.assertIn("Con inscripción", web.get(f"/web/asistente/{M}").text)

    def test_no_tiene_beneficios_de_socio(self):
        self._poner()
        web = self._web()
        db.members.update_one({"member_id": OTRO}, {"$set": {"directorio": {"visible": True}}})
        self.assertNotIn("Prueba 2", web.get("/web/directorio").text)
        self.assertEqual(web.get("/web/constancia/senora.pdf").status_code, 404)
        self.assertIsNone(cuentas.socio_de(AYUDA))
        self.assertEqual(web.get(f"/web/asistente/{M}/constancia/senora.pdf").status_code, 200)

    def test_solo_copia_no_da_acceso(self):
        self._poner(acceso=False)
        self.assertEqual(self._web().get(f"/web/asistente/{M}").status_code, 404)

    def test_comprobante_solo_de_su_asociado(self):
        self._poner()
        ids = [str(db.comprobantes.insert_one({"numero": f"B001-{n}", "tipo": "boleta", "estado": "emitido", "fecha_emision": "2026-12-01",
               "monto_total": 500, "socios": [m], "items": [{"member_id": m, "monto": 500, "producto_nombre": "Cuota", "payment_id": p, "tipo_pago": "principal"}]}).inserted_id)
               for n, m, p in ((1, M, self.pago), (2, OTRO, self.ajeno))]
        web = self._web()
        self.assertEqual([web.get(f"/web/comprobante/{i}").status_code for i in ids], [200, 404])

    # ── El socio la indica; baja; panel ──
    def test_panel(self):
        import base64, itsdangerous, json
        db.users.delete_many({})
        db.users.insert_one({"email": "admin@ejemplo.com", "role": "admin", "active": True, "permisos": []})
        panel.auth.invalidar_accesos()
        ck = itsdangerous.TimestampSigner(str(panel.SECRET_KEY)).sign(base64.b64encode(json.dumps({"user_email": "admin@ejemplo.com", "user_role": "admin"}).encode())).decode()
        adm = TestClient(panel.app, cookies={"session": ck}, follow_redirects=False, headers={"origin": "http://testserver"})
        with mock.patch.object(avisos, "bienvenida_asistente") as aviso:
            r = adm.post(f"/members/{M}/asistente", data={"nombre": "Luz", "email": AYUDA, "copia": "1", "acceso": "1"})
            self.assertIn("ok=", r.headers["location"])
            aviso.assert_not_called()                                    # solo si se marca la casilla
            adm.post(f"/members/{M}/asistente", data={"nombre": "Luz", "email": AYUDA, "copia": "1", "acceso": "1", "avisar": "1"})
            aviso.assert_called_once()
        html = adm.get(f"/members/{M}").text
        self.assertIn("Va en copia", html)
        cid = db.comprobantes.insert_one({"numero": "B001-9", "tipo": "boleta", "estado": "emitido", "monto_total": 500, "socios": [M],
                                          "items": [{"member_id": M, "monto": 500, "payment_id": self.pago, "tipo_pago": "principal"}]}).inserted_id
        self.assertIn(AYUDA, pdb.get_comprobante_email_info(str(cid))["cc_sugeridos"])
        self.assertIn("error=", adm.post(f"/members/{M}/asistente", data={"nombre": "Luz", "email": "ana@ejemplo.com", "copia": "1"}).headers["location"])
        adm.post(f"/members/{M}/asistente")
        self.assertNotIn("asistente", db.members.find_one({"member_id": M}))

    def test_el_socio_la_indica_en_mis_datos(self):
        web = self._web("ana@ejemplo.com")
        base = {"dni": "00000001", "acepta_avisos": True, "tipo": "boleta"}
        with mock.patch.object(avisos, "bienvenida_asistente") as aviso:
            r = web.post("/web/api/mis-datos", json={**base, "asistente_nombre": "Luz", "asistente_email": AYUDA, "asistente_copia": True, "asistente_acceso": False})
            self.assertEqual(r.status_code, 200, r.text)
            a = db.members.find_one({"member_id": M})["asistente"]
            self.assertEqual((a["email"], a["copia"], a["acceso"], a["origen"]), (AYUDA, True, False, "web"))
            aviso.assert_called_once()
            web.post("/web/api/mis-datos", json=base)                    # sin los campos no se toca (R17)
            self.assertIn("asistente", db.members.find_one({"member_id": M}))
            self.assertGreaterEqual(web.post("/web/api/mis-datos", json={**base, "asistente_nombre": "Luz", "asistente_email": "malo", "asistente_copia": True}).status_code, 400)
            web.post("/web/api/mis-datos", json={**base, "asistente_nombre": "", "asistente_email": "", "asistente_copia": True, "asistente_acceso": True})
            self.assertNotIn("asistente", db.members.find_one({"member_id": M}))
            aviso.assert_called_once()

    def test_la_baja_la_corta_y_no_revive(self):
        self._poner()
        bajas.dar_de_baja(M, "2026-12-30", bajas.contexto_modal()["motivos_baja"][0], deuda="cerrar", usuario="x")
        m = db.members.find_one({"member_id": M})
        self.assertNotIn("asistente", m)
        self.assertEqual(m["baja"]["asistente"]["email"], AYUDA)

    def test_su_correo_no_entra_a_publico(self):
        from webapp import agente_contexto
        self._poner()
        contexto, vinculos = agente_contexto.remitente({"de_email": AYUDA, "de_nombre": "Luz Apoyo", "remitente_verificado": True}, [])
        self.assertEqual(vinculos["asistente_de"], [M])
        self.assertNotIn("cuenta_del_remitente", contexto)
        self.assertNotIn("member_id", vinculos)
        from webapp import agente_correo
        cid = db.correos.insert_one({"de_email": AYUDA, "de_nombre": "Luz", "estado": "pendiente", "categoria": "admision", "clave": "x",
                                     "asistente_de": [M], "cuerpo": "hola"}).inserted_id
        agente_correo.matricular(str(cid))
        self.assertEqual((db.publico.count_documents({}), db.postulantes.count_documents({})), (0, 0))


if __name__ == "__main__":
    unittest.main()
