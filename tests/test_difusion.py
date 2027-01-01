"""Comunicaciones (un motor), eventos de punta a punta, Marketing y Salud → Servicios. Sin internet ni correos reales."""
import asyncio
import base64
import json
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from tests import db, limpiar

from fastapi.testclient import TestClient  # noqa: E402

from webapp import app as web, auth, envios, evento_resumen, mailer, marketing, scheduler, servicios  # noqa: E402

HOY = date.today()


def _dia(n):
    return str(HOY + timedelta(days=n))


class Base(unittest.TestCase):
    def setUp(self):
        limpiar()
        auth.invalidar_accesos()
        servicios._cache.clear()
        db.members.insert_many([{"member_id": f"IPIDET-900{i}", "apellidos": f"PRUEBA{i}", "nombres": "Ana", "estado": "activo",
                                 "emails": [{"email": f"s{i}@example.com", "estado": "habilitado", "principal": True}]} for i in range(1, 6)])
        db.publico.insert_one({"nombre": "Leo <b>", "apellido": "X", "email": "leo@example.com", "estado": "nuevo", "fuente": "zoom", "es_socio": False,
                               "created_at": datetime.now(timezone.utc), "zoom_eventos": [{"evento_id": "e1", "asistio": True, "evento_fecha": _dia(-9)},
                                                                                         {"evento_id": "e2", "asistio": True, "evento_fecha": _dia(-5)}]})
        self.salidas = []

        async def falso(mensajes, attachments=None, etiqueta="", avance=None):
            self.salidas.append((mensajes, attachments, etiqueta))
            return len(mensajes), 0, [], []
        p = mock.patch.object(mailer, "send_bulk", falso)
        p.start()
        self.addCleanup(p.stop)

    def destino(self, *n):
        return [{"member_id": f"IPIDET-900{i}", "nombre": f"Ana {i}", "email": f"s{i}@example.com"} for i in n]

    def cliente(self, permisos=None):
        """Sesión del panel: administradora, o una cuenta con esos permisos."""
        correo = "panel@example.com"
        db.users.delete_many({"email": correo})
        db.users.insert_one({"email": correo, "role": "viewer" if permisos else "admin", "permisos": permisos or [], "active": True,
                             "password_hash": auth.bcrypt.hashpw(b"clave-de-prueba", auth.bcrypt.gensalt(4)).decode()})
        auth.invalidar_accesos()
        c = TestClient(web.app, base_url="https://localhost", follow_redirects=False)
        r = c.post("/login", data={"email": correo, "password": "clave-de-prueba"}, headers={"origin": "https://localhost"})
        self.assertIn(r.status_code, (302, 303))
        return c


class Envios(Base):
    def test_nadie_recibe_dos_veces(self):
        lista, _, error = envios.validar({"asunto": "Hola", "cuerpo": "<p>Hola</p>", "destinatarios": self.destino(1, 1, 2)})
        self.assertEqual((len(lista), error), (2, ""))

    def test_reparte_en_dias_y_conserva_todo(self):
        manana = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT09:00")
        ev = str(db.eventos_ipidet.insert_one({"titulo": "Foro", "fecha": _dia(9), "estado": "activo"}).inserted_id)
        datos = {"asunto": "Hola", "cuerpo": "<p>Hola {{nombre_corto}}</p>", "fecha_peru": manana, "por_dia": 2, "cc_secundario": True, "evento_id": ev,
                 "attachments": [{"filename": "a.pdf", "data_b64": "eA==", "mime": "application/pdf"}], "plantilla_corporativa": False}
        tandas = envios.programar(datos, self.destino(1, 2, 3, 4, 5), "panel@example.com")
        self.assertEqual([t["destinatarios"] for t in tandas], [2, 2, 1])
        self.assertEqual(tandas[0]["fecha_envio"], manana[:10] + "T14:00:00")   # las 9:00 de Perú, en UTC
        self.assertEqual(len({t["fecha_envio"][:10] for t in tandas}), 3)
        db.comunicaciones_programadas.update_one({"parte": 1}, {"$set": {"fecha_envio": "2026-01-01T00:00:00"}})
        db.members.update_one({"member_id": "IPIDET-9002"}, {"$set": {"estado": "retirar"}})   # se retiró después de programarlo
        asyncio.run(scheduler._ejecutar_programados())
        mensajes, adjuntos, etiqueta = self.salidas[0]
        self.assertEqual([m["to"] for m in mensajes], ["s1@example.com"])
        self.assertTrue(etiqueta and any(a.get("filename") == "a.pdf" for a in adjuntos))
        d = db.comunicaciones_programadas.find_one({"parte": 1})
        self.assertEqual((d["estado"], "attachments" in d), ("enviado", False))
        self.assertEqual(db.comunicaciones.find_one({})["evento_id"], ev)
        self.assertEqual(db.comunicaciones_programadas.count_documents({"estado": "pendiente"}), 2)

    def test_el_nombre_de_publico_no_mete_codigo(self):
        p = db.publico.find_one({})
        envios_ = envios.armar({"asunto": "Hola {{nombre}}", "cuerpo": "<p>{{nombre}}</p>", "filtros": {"modo": "publico"}},
                               [{"_id": str(p["_id"]), "nombre": p["nombre"], "email": p["email"]}], {})[0]
        self.assertIn("Leo &lt;b&gt;", envios_[0]["html_body"])
        self.assertEqual(envios_[0]["subject"], "Hola Leo <b>")


class Eventos(Base):
    def evento(self, **k):
        return db.eventos_ipidet.insert_one({"titulo": "Foro & Debate", "fecha": _dia(6), "hora": "19:00", "estado": "activo", "inscritos": [], "modalidad": "virtual",
                                             "link_zoom": "https://zoom.us/j/secreto", "expositores": [{"nombre": "Por Confirmar", "confirmado": False}], **k}).inserted_id

    def test_la_invitacion_no_lleva_zoom_ni_expositores_sin_confirmar(self):
        ev = db.eventos_ipidet.find_one({"_id": self.evento()})
        for tipo, _ in evento_resumen.TIPOS_MENSAJE:
            m = evento_resumen.mensaje(ev, tipo)
            self.assertNotIn("zoom.us", m["cuerpo"])
            self.assertNotIn("Por Confirmar", m["cuerpo"])
        m = evento_resumen.mensaje(ev, "invitacion")
        self.assertIn("[COMPLETAR", m["cuerpo"])   # sin enlace de inscripción no se puede enviar
        self.assertIn("Foro &amp; Debate", m["cuerpo"])

    def test_repetir_no_copia_lo_propio_del_anterior(self):
        eid = self.evento(inscritos=[{"member_id": "IPIDET-9001"}], link_grabacion="https://youtu.be/x", usar_en_agente=True, publicar_web=True, precio="Gratuito")
        n = db.eventos_ipidet.find_one({"_id": web.pdb.ObjectId(evento_resumen.duplicar(str(eid), _dia(60)))})
        self.assertEqual((n["fecha"], n["inscritos"], n["publicar_web"], n["usar_en_agente"], n["precio"]), (_dia(60), [], False, False, "Gratuito"))
        self.assertFalse({"link_zoom", "link_grabacion", "expositores"} & set(n))
        self.assertRaises(ValueError, evento_resumen.duplicar, str(eid), _dia(-1))

    def test_el_socio_inscrito_en_la_web_cuenta_una_vez(self):
        ev = web.pdb.get_evento(str(self.evento(inscritos=[{"member_id": "IPIDET-9001", "asistio": True}])))
        ordenes = [{"estado": "confirmada", "member_id": "IPIDET-9001"}, {"estado": "confirmada", "member_id": None}]
        r = evento_resumen.resumen(ev, {"ordenes": ordenes, "cobrado": 50}, lambda s: s != "egresos")
        self.assertEqual((r["inscritos"], r["asistentes"], r["gastos"]), (2, 1, None))


class Pantallas(Base):
    def test_abren_sin_error(self):
        pasado, futuro = [str(db.eventos_ipidet.insert_one({"titulo": "Foro", "fecha": _dia(n), "estado": "activo", "inscritos": [{"member_id": "IPIDET-9001", "nombre": "Ana", "asistio": True}],
                                                           "zoom_registrants": [{"email": "leo@example.com", "nombre": "Leo", "asistio": True}]}).inserted_id) for n in (-5, 6)]
        envio = str(db.comunicaciones.insert_one({"asunto": "Hola", "cuerpo": "<p>x</p>", "fecha": datetime.now(timezone.utc), "total_enviados": 1, "plantilla": "libre",
                                                  "destinatarios": self.destino(1), "member_ids_enviados": ["IPIDET-9001"]}).inserted_id)
        c = self.cliente()
        for ruta in ("/comunicaciones", f"/comunicaciones?reusar={envio}", "/comunicaciones?pre_member_id=IPIDET-9001", "/comunicaciones?from_members=1", "/comunicaciones/enviados",
                     f"/comunicaciones/enviados/{envio}", "/comunicaciones/plantillas", "/comunicaciones/rebotes", "/marketing", "/marketing?dias=365", "/marketing/correos", "/salud",
                     "/salud?vista=registros", "/salud/servicios", "/eventos", f"/eventos/{pasado}", f"/eventos/{futuro}", "/redes", f"/api/comunicaciones/evento/{futuro}?mensaje=invitacion",
                     "/api/comunicaciones/cupo", "/productos"):
            with self.subTest(ruta):
                self.assertEqual(c.get(ruta).status_code, 200)
        for vieja in ("/comunicaciones/campanas", "/comunicaciones/campanas/abc", "/redes/posts", "/redes/cronograma"):
            self.assertEqual(c.get(vieja).status_code, 302)

    def test_el_dinero_del_evento_pide_su_seccion(self):
        eid = str(db.eventos_ipidet.insert_one({"titulo": "Foro", "fecha": _dia(6), "estado": "activo"}).inserted_id)
        db.egresos.insert_one({"numero": 1, "concepto": "Salon inventado", "monto": 120.0, "estado": "pagado", "evento_id": eid})
        self.assertIn("Salon inventado", self.cliente().get(f"/eventos/{eid}").text)
        self.assertNotIn("Salon inventado", self.cliente(["eventos"]).get(f"/eventos/{eid}").text)

    def test_toda_ruta_tiene_seccion(self):
        self.assertEqual(auth.rutas_sin_seccion(web.app, lambda r: r in web._PUBLIC_PATHS or r.startswith(web._PUBLIC_PREFIXES)), [])


class Servicios(Base):
    def test_sin_internet_no_se_cae_ni_muestra_claves(self):
        with mock.patch.object(servicios.settings, "BREVO_API_KEY", "clave-secreta-brevo"), mock.patch.dict("os.environ", {"RENDER_API_KEY": "clave-secreta-render"}):
            r = servicios.revisar()
        self.assertEqual(sum(r["conteo"].values()), sum(len(t) for _, t in r["grupos"]))
        self.assertNotIn("clave-secreta", json.dumps(r, default=str))
        self.assertEqual(next(t for t in r["grupos"][0][1] if t["clave"] == "mongo")["resumen"], "Responde")

    def test_lee_el_vencimiento_dentro_del_token(self):
        cuerpo = base64.urlsafe_b64encode(json.dumps({"exp": 1900000000}).encode()).decode().rstrip("=")
        self.assertEqual(servicios._vence_token(f"a.{cuerpo}.b").year, 2030)
        for malo in ("", "abc", "a.b.c"):
            self.assertIsNone(servicios._vence_token(malo))

    def test_cupo_y_lectura_de_brevo(self):
        def brevo(ruta, **p):
            return {"plan": [{"type": "free", "credits": 120, "creditsType": "sendLimit"}]} if ruta == "/account" else {"requests": 10, "delivered": 8, "uniqueOpens": 4, "uniqueClicks": 1}
        with mock.patch.object(servicios, "_brevo", brevo), mock.patch.object(servicios.settings, "BREVO_API_KEY", "x"):
            self.assertEqual(servicios.cupo_de_brevo()["restantes"], 120)
            self.assertEqual(marketing.lectura_de("ipidet-x")["pct_abrieron"], 50)

    def test_marketing_cuenta_el_camino(self):
        p = db.publico.find_one({})
        db.postulantes.insert_one({"prospecto_id": str(p["_id"]), "etapa": "consulta"})
        d = marketing.resumen(90)
        self.assertEqual([n for _, n in d["camino"]], [1, 1, 1, 0])
        self.assertFalse(d["oportunidades"])   # ya está postulando: no se le vuelve a invitar


if __name__ == "__main__":
    unittest.main()
