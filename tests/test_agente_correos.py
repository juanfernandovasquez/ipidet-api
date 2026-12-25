"""Agente de correos: lo que sabe, lo que aprende y las pantallas de la cola. Datos inventados, sin Gmail ni Claude."""
import tests  # noqa: F401  (base local, antes que webapp)
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from starlette.requests import Request

from gmail.client import sin_citas
from webapp import (agente_aprendizaje as ap, agente_contexto, agente_correo as ac, agente_db, agente_ia,
                    agente_saber as saber, app as panel)

db = tests.db
AHORA = datetime.now(timezone.utc)


def pagina(ruta="/inbox"):
    return Request({"type": "http", "method": "GET", "path": ruta, "query_string": b"", "headers": [], "session": {},
                    "app": panel.app, "server": ("localhost", 80), "scheme": "http", "client": ("127.0.0.1", 1),
                    "root_path": "", "http_version": "1.1"})


class Base(unittest.TestCase):
    def setUp(self):
        tests.limpiar()

    def correo(self, n=1, **extra):
        return agente_db.correos_col.insert_one({
            "clave": f"mid:{n}", "message_id": f"<{n}@ejemplo.com>", "gm_thrid": str(n), "de_email": f"p{n}@ejemplo.com",
            "de_nombre": "Zoraida Ficticia" if n != 2 else "Yolanda Ficticia", "de": f"p{n}@ejemplo.com", "asunto": "Requisitos para postular", "estado": "enviado",
            "categoria": "admision", "fecha": AHORA - timedelta(days=n), "cuerpo": "Quisiera conocer los requisitos para postular",
            **extra}).inserted_id


class TestTextos(unittest.TestCase):
    def test_cita_partida_en_dos_renglones(self):
        t = ("Buenos días, le confirmamos la fecha de la entrevista.\n\nEl mar, 1 dic 2026 a la(s) 10:00 a.m., Persona Ficticia (\n"
             "persona@ejemplo.com) escribió:\n\nTexto anterior")
        self.assertEqual(sin_citas(t), "Buenos días, le confirmamos la fecha de la entrevista.")
        normal = "El 5 de enero de 2027 tenemos el evento.\nLe escribiremos con el enlace.\nGracias"
        self.assertEqual(sin_citas(normal), normal)

    def test_firma_y_anonimato(self):
        self.assertEqual(saber.sin_firma_personal("Hola:\n\nListo.\n\nSaludos cordiales,\nAna\n+51 900 000 000"),
                         "Hola:\n\nListo.\n\nSaludos cordiales,")
        t = saber.anonimo("Zoraida, su DNI 00000000 y celular +51 900 000 000, zoraida@ejemplo.com, "
                          "https://us02web.zoom.us/j/1?pwd=x. Pagó S/ 123.45", ["Zoraida Ficticia"], montos=True)
        for dato in ("Zoraida", "zoraida", "00000000", "900 000", "zoom.us", "123.45"):
            self.assertNotIn(dato, t)

    def test_dato_sin_valor_no_se_envia(self):
        t, faltan = saber.rellenar("Cuesta {cuota_lima} en {url_cuenta}", {"cuota_lima": "S/ 1"})
        self.assertEqual(faltan, ["url_cuenta"])
        self.assertIn("Cuesta S/ 1 en [COMPLETAR", t)


class TestConocimiento(Base):
    def test_faq_con_el_precio_de_hoy(self):
        db.faqs.insert_one({"question": "¿Cuánto?", "answer": "Son {cuota_lima}", "active": True, "autorizada": True})
        with mock.patch.object(saber, "marcadores", lambda: {**dict.fromkeys(saber.MARCADORES, ""), "cuota_lima": "S/ 11", "max_cuotas": "3"}):
            texto, fuentes = agente_contexto.conocimiento()
        self.assertIn("Son S/ 11", texto)
        self.assertTrue(any("Son S/ 11" in str(f) for f in fuentes.values()))

    def test_tramites_solo_si_el_remitente_es_verificado(self):
        pid = db.publico.insert_one({"email": "p1@ejemplo.com", "nombre": "Zoraida"}).inserted_id
        db.postulantes.insert_one({"prospecto_id": str(pid), "etapa": "documentos", "created_at": AHORA})
        doc = {"de_email": "p1@ejemplo.com"}
        self.assertNotIn("tramites_del_remitente", agente_contexto.remitente(doc, [])[0])
        ctx, v = agente_contexto.remitente({**doc, "remitente_verificado": True}, [])
        self.assertIn("postulacion", ctx["tramites_del_remitente"])
        self.assertTrue(v["tramites_propios"])
        motivos = ac._motivos_para_no_enviar_solo({**ac.catalogos.get_agente_config(), "modo": "automatico"},
                                                  {"tramites_propios": True, "categoria": "admision"}, {})
        self.assertTrue(any("postulación" in m for m in motivos))

    def test_ejemplos_parecidos_sin_datos_ni_repetidos(self):
        r = "Estimada Zoraida: la postulación se realiza completando el formulario en línea y luego una entrevista."
        self.correo(1, respuesta_enviada=r)
        self.correo(2, de_nombre="Zoraida Ficticia", respuesta_enviada=r)
        self.correo(3, respuesta_enviada="Clave del certificado digital del proveedor contratado para el sistema interno", asunto="Certificado",
                    cuerpo="Renovación del certificado digital")
        nuevo = {"de_email": "otra@ejemplo.com", "asunto": "Postular", "cuerpo": "Quisiera saber los requisitos para postular"}
        hallados = saber.Ejemplos().parecidos(nuevo)
        self.assertEqual(len(hallados), 1)
        self.assertNotIn("Zoraida", str(hallados))


class TestAprendizaje(Base):
    def test_recupera_lo_respondido_en_gmail_una_sola_vez(self):
        cid = self.correo(1, estado="respondido_gmail", cuenta="a@ejemplo.org", respondido_desde="b@ejemplo.org")
        gmail = mock.Mock()
        gmail.respuestas_nuestras.side_effect = lambda docs, propias: iter(
            [(d, {"cuerpo": "Listo, quedó registrado.\n\nSaludos,\nAna", "fecha": AHORA, "de_email": "b@ejemplo.org"}) for d in docs])
        args = ({"b@ejemplo.org": gmail}, {"b@ejemplo.org"}, lambda d: d["cuenta"])
        self.assertEqual(ap.recuperar_respuestas(*args), 1)
        self.assertEqual(gmail.respuestas_nuestras.call_args[0][0][0]["hilo"], "")   # hilo de otro buzón: no sirve
        self.assertNotIn("Ana", agente_db.get_correo(str(cid))["respuesta_enviada"])
        self.assertEqual(ap.recuperar_respuestas(*args), 0)
        self.assertEqual(gmail.respuestas_nuestras.call_count, 1)

    def test_propuesta_se_aprueba_una_vez_y_no_se_autoriza_sola(self):
        pid = ap.proponer("nueva", "¿Hay  biblioteca?", "Sí, en línea.")
        self.assertEqual(ap.proponer("nueva", "¿hay biblioteca?", "Sí, en línea."), pid)
        fid = ap.aprobar(pid, "¿Hay biblioteca?", "Sí.", "", False, "prueba")
        self.assertFalse(db.faqs.find_one({"_id": panel.pdb.ObjectId(fid)}).get("autorizada"))
        with self.assertRaises(ValueError):
            ap.aprobar(pid, "x", "y", "", False, "prueba")
        self.assertIsNone(ap.proponer("nueva", "¿Hay biblioteca?", "Otra"))

    def test_descartada_no_vuelve_y_datos_personales_no_entran(self):
        pid = ap.proponer("vacio", "¿Puedo pausar mi membresía?", "")
        self.assertTrue(ap.descartar(pid, "prueba"))
        self.assertIsNone(ap.proponer("nueva", "¿Puedo pausar mi membresía?", "Sí"))
        self.assertIsNone(ap.proponer("nueva", "¿A quién escribo?", "A alguien@ejemplo.com"))

    def test_mejora_no_toca_la_faq_hasta_aprobar(self):
        fid = str(db.faqs.insert_one({"question": "¿Q?", "answer": "Antes", "active": True, "autorizada": True, "category": "X"}).inserted_id)
        pid = ap.proponer("mejora", "¿Q?", "Ahora", faq_id=fid)
        self.assertEqual(db.faqs.find_one()["answer"], "Antes")
        self.assertEqual(ap.pendientes()[0]["actual"]["answer"], "Antes")
        self.assertEqual(ap.aprobar(pid, "¿Q?", "Ahora", "", True, "prueba"), fid)
        self.assertEqual((db.faqs.count_documents({}), db.faqs.find_one()["answer"]), (1, "Ahora"))

    def test_aprender_exige_dos_correos_y_lee_cada_uno_una_vez(self):
        for n in range(1, 6):
            self.correo(n, de_nombre="Zoraida Ficticia", respuesta_enviada=f"Respuesta número {n} para la consulta de Zoraida")
        base = {"faq_id": None, "categoria": "Admisión", "motivo": "m", "respuesta": "R"}
        salida = {"propuestas": [{**base, "tipo": "nueva", "pregunta": "¿Uno?", "correos": [1]},
                                 {**base, "tipo": "nueva", "pregunta": "¿Dos?", "correos": [1, 2, 99]}]}
        with mock.patch.object(agente_ia, "proponer_faqs", return_value=(salida, {"costo_usd": 0.001})) as ia:
            self.assertEqual(ap.aprender_si_toca(), {"leidas": 5, "propuestas": 1})
            self.assertNotIn("Zoraida", str(ia.call_args))
            self.assertIsNone(ap.aprender_si_toca())
        self.assertEqual(ap.por_aprender(), 0)
        self.assertEqual([p["pregunta"] for p in ap.pendientes()], ["¿Dos?"])


class TestPantallas(Base):
    def html(self, r):
        self.assertEqual(r.status_code, 200)
        return r.body.decode()

    def test_lista_liviana_y_ficha(self):
        cid = str(self.correo(1, estado="pendiente", respuesta_borrador="Hola \"comillas\" <b>", datos_faltantes=["Un dato <x>"],
                              resumen="Resumen", prioridad="alta"))
        self.correo(2, respuesta_enviada="Texto enviado")
        lista = self.html(panel.inbox_page(pagina()))
        self.assertIn("Zoraida", lista)
        self.assertNotIn("Yolanda", lista)
        self.assertNotIn("comillas", lista)
        ficha = self.html(panel.inbox_ficha(pagina(), cid))
        self.assertIn("Hola &#34;comillas&#34; &lt;b&gt;", ficha)
        self.assertNotIn("<x>", ficha)
        self.assertIn('name="estado"', self.html(panel.inbox_persona(pagina(), cid)))
        for estado in ("error", "respondido_gmail", "descartado", "enviado_auto"):
            agente_db.correos_col.update_one({"clave": "mid:1"}, {"$set": {"estado": estado}})
            self.html(panel.inbox_ficha(pagina(), cid))

    def test_conteos(self):
        self.correo(1, estado="pendiente"); self.correo(2); self.correo(3, estado="ignorado", categoria="automatico")
        vistas, categorias = agente_db.contar("atender")
        self.assertEqual(vistas, {"atender": 1, "respondidos": 1, "sin_respuesta": 1, "todos": 3})
        self.assertEqual(categorias, {"admision": 1})
        for n in range(4, 40):
            self.correo(n, estado="pendiente")
        filas, mas = agente_db.listar("atender")
        self.assertEqual((len(filas), mas), (30, True))
        self.assertNotIn("cuerpo", filas[0])

    def test_faqs(self):
        db.faqs.insert_one({"question": "¿Q?", "answer": "En {url_cuenta}", "active": True, "category": "X"})
        for tipo in ("nueva", "vacio"):
            ap.proponer(tipo, f"¿{tipo}?", "R")
        t = self.html(panel.faqs_list(pagina("/faqs")))
        for x in ("¿nueva?", "¿vacio?", "¿Q?", "Falta la respuesta"):
            self.assertIn(x, t)


if __name__ == "__main__":
    unittest.main()
