"""Ficha del socio: correos (agregar, corregir, eliminar), ingresos a la página web y su filtro en padrón y Comunicaciones."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests import db, limpiar

from webapp import app as a, auth, conexion_web, db as pdb, variables_correo as vc  # noqa: E402
from webapp.sitio import cuentas  # noqa: E402

ADMIN = {"email": "x@ejemplo.test", "role": "admin", "permisos": {}, "acciones": [], "propios": {}, "por_cargo": []}
HOY = datetime(2026, 12, 20, 15, tzinfo=timezone.utc)


def socio(n, *correos, **mas):
    db.members.insert_one({"member_id": f"IPIDET-90{n:02d}", "apellidos": f"PRUEBA {n}", "nombres": "Ana", "estado": "activo", "titulo": "Economista",
                           "emails": [{"email": c, "estado": e, "principal": i == 0} for i, (c, e) in enumerate(correos)], **mas})
    return f"IPIDET-90{n:02d}"


def correos(mid):
    return {e["email"]: (e["estado"], e["principal"]) for e in db.members.find_one({"member_id": mid})["emails"]}


class Correos(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.a = socio(1, ("uno@ejemplo.pe", "habilitado"), ("dos@ejemplo.pe", "rebotado"), ("tres@ejemplo.pe", "habilitado"))
        self.b = socio(2, ("Otro@ejemplo.pe", "habilitado"))

    def test_eliminar_el_principal_pasa_a_otro_que_funcione(self):
        r = pdb.delete_email(self.a, "uno@ejemplo.pe", "eq@ejemplo.test")
        self.assertEqual(r, {"principal": "tres@ejemplo.pe", "quedan": 2})
        self.assertEqual(correos(self.a), {"dos@ejemplo.pe": ("rebotado", False), "tres@ejemplo.pe": ("habilitado", True)})
        m = db.members.find_one({"member_id": self.a})
        self.assertEqual(m["emails_eliminados"][0]["email"], "uno@ejemplo.pe")
        self.assertIn("uno@ejemplo.pe", m["comentarios"][0]["texto"])

    def test_eliminar_el_unico_y_el_que_no_esta(self):
        self.assertEqual(pdb.delete_email(self.b, "Otro@ejemplo.pe"), {"principal": "", "quedan": 0})
        with self.assertRaises(ValueError):
            pdb.delete_email(self.b, "Otro@ejemplo.pe")
        self.assertEqual(len(correos(self.a)), 3)

    def test_eliminar_un_repetido_conserva_el_que_funciona(self):
        c = socio(3, ("rep@ejemplo.pe", "rebotado"), ("rep@ejemplo.pe", "habilitado"))
        pdb.delete_email(c, "rep@ejemplo.pe")
        self.assertEqual(correos(c), {"rep@ejemplo.pe": ("habilitado", True)})

    def test_agregar_valida(self):
        self.assertEqual(pdb.add_email(self.a, " Nuevo@\u200bEjemplo.pe "), "nuevo@ejemplo.pe")
        for malo in ("nuevo@ejemplo.pe", "UNO@ejemplo.pe", "otro@ejemplo.pe", "sin-arroba", "a@b", ""):
            with self.subTest(malo), self.assertRaises(ValueError):
                pdb.add_email(self.a, malo)
        vacio = socio(4)
        pdb.add_email(vacio, "primero@ejemplo.pe")
        self.assertEqual(correos(vacio), {"primero@ejemplo.pe": ("habilitado", True)})

    def test_corregir_un_rebotado_lo_vuelve_a_habilitar(self):
        pdb.rename_email(self.a, "dos@ejemplo.pe", "dos.bien@ejemplo.pe")
        self.assertEqual(correos(self.a)["dos.bien@ejemplo.pe"], ("habilitado", False))
        with self.assertRaises(ValueError):
            pdb.rename_email(self.a, "uno@ejemplo.pe", "otro@ejemplo.pe")

    def test_principal_solo_si_funciona(self):
        with self.assertRaises(ValueError):
            pdb.set_email_principal(self.a, "dos@ejemplo.pe")
        self.assertTrue(correos(self.a)["uno@ejemplo.pe"][1])


class PaginaWeb(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.nunca = socio(1, ("nunca@ejemplo.pe", "habilitado"))
        self.si = socio(2, ("p@ejemplo.pe", "habilitado"), ("Entra@Ejemplo.pe", "habilitado"))
        self.medias = socio(3, ("medias@ejemplo.pe", "habilitado"))
        self.sin = socio(4)
        db.web_cuentas.insert_many([
            {"email": "entra@ejemplo.pe", "perfil_completo": True, "ultimo_ingreso": HOY - timedelta(days=9), "ultima_visita": HOY, "created_at": HOY - timedelta(days=9)},
            {"email": "medias@ejemplo.pe", "perfil_completo": False, "ultimo_ingreso": HOY, "created_at": HOY}])

    def test_padron_y_comunicaciones_dan_lo_mismo(self):
        esperado = {"nunca": {self.nunca, self.sin}, "ingreso": {self.si, self.medias}, "sin_completar": {self.medias}, "": {self.nunca, self.si, self.medias, self.sin}}
        for f, ids in esperado.items():
            with self.subTest(f):
                self.assertEqual({m["member_id"] for m in pdb.get_members(ingreso_web=f)[0]}, ids)
                self.assertEqual({d["member_id"] for d in pdb.get_comunicacion_destinatarios(ingreso_web=f)}, ids - {self.sin})
        db.web_cuentas.delete_many({})
        self.assertEqual(pdb.get_members(ingreso_web="ingreso")[1], 0)
        self.assertEqual(pdb.get_members(ingreso_web="nunca")[1], 4)

    def test_la_visita_se_anota_sin_escribir_en_cada_pagina(self):
        c = db.web_cuentas.find_one({"email": "medias@ejemplo.pe"})
        cuentas.anotar_visita(c)
        primera = db.web_cuentas.find_one({"_id": c["_id"]})
        self.assertTrue(primera["ultima_visita"])
        cuentas.anotar_visita(primera)
        self.assertEqual(db.web_cuentas.find_one({"_id": c["_id"]})["ultima_visita"], primera["ultima_visita"])

    def test_invitacion_dice_con_que_correo_ingresa(self):
        self.assertEqual(vc.contexto([self.nunca], None)[self.nunca]["correo_ingreso"], "nunca@ejemplo.pe")

    def test_whatsapp(self):
        for texto, n in (("999 888 777", "999888777"), ("+51 999888777", "999888777"), ("51999888777", "999888777"), ("01 4441234 / 987-654-321", "987654321"), ("4441234", ""), (None, "")):
            self.assertEqual(a._whatsapp_de(texto), f"https://wa.me/51{n}" if n else "", texto)


class Pantalla(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.a = socio(1, ("uno@ejemplo.pe", "habilitado"), ("dos@ejemplo.pe", "rebotado"))
        db.comunicaciones.insert_one({"fecha": HOY, "asunto": "Cuota {{periodo}}", "filtros": {"periodo": "2026"}, "fallidos_detalle": [],
                                      "destinatarios": [{"member_id": self.a, "email": "uno@ejemplo.pe", "nombre": "x"}]})
        db.correos.insert_one({"de_email": "uno@ejemplo.pe", "fecha": HOY, "asunto": "Consulta secreta", "estado": "pendiente", "clave": "c1"})

    def ver(self, acc):
        with mock.patch.object(auth, "acceso", return_value=acc), mock.patch.object(a, "_ctx", wraps=a._ctx):
            from starlette.requests import Request
            req = Request({"type": "http", "method": "GET", "path": f"/members/{self.a}", "headers": [], "query_string": b"", "app": a.app,
                           "session": {"user_email": acc["email"], "user_role": acc["role"]}, "server": ("x", 80), "scheme": "http"})
            return a.member_detail(req, self.a).body.decode()

    def test_ficha(self):
        html = self.ver(ADMIN)
        for t in ("Nunca ingresó", "Cuota 2026", "Consulta secreta", "emails/delete", "plantilla=invitacion_web", "Le falta: DNI"):
            self.assertIn(t, html)

    def test_celular_que_no_sirve(self):
        from webapp.sitio import rutas
        ids = lambda f: {m["member_id"] for m in pdb.get_members(tiene_celular=f)[0]}
        db.members.update_one({"member_id": self.a}, {"$set": {"celular": "999 888 777", "dni": "00000001"}})
        self.assertIn("wa.me", self.ver(ADMIN))
        with self.assertRaises(ValueError):
            pdb.marcar_celular(self.a, "999 000 000", False)       # otro número: la ficha cambió
        pdb.marcar_celular(self.a, "999 888 777", False, "x@ejemplo.pe")
        html = self.ver(ADMIN)
        self.assertIn("un celular que funcione", html)
        self.assertNotIn("wa.me", html)
        self.assertEqual([self.a in ids(f) for f in ("si", "no_sirve", "sin_valido", "no")], [False, True, True, False])
        ficha = lambda: db.members.find_one({"member_id": self.a})
        self.assertEqual(rutas._datos_por_completar({"socio": True}, ficha()), ["tu celular"])
        pdb.update_member(self.a, {"celular": "999 888 777", "centro_trabajo": "Otro"})      # guardar lo mismo la conserva
        self.assertIn("celular_malo", ficha())
        pdb.update_member(self.a, {"celular": "911 222 333"})
        self.assertNotIn("celular_malo", ficha())
        self.assertIn(self.a, ids("si"))

    def test_correos_solo_con_su_seccion(self):
        html = self.ver({**ADMIN, "role": "viewer", "permisos": {"members": "editar"}})
        self.assertNotIn("Consulta secreta", html)
        self.assertNotIn("Cuota 2026", html)
        self.assertIn("emails/delete", html)


if __name__ == "__main__":
    unittest.main()
