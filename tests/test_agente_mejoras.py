"""Decidir una sola vez, rehacer borradores, informativos y el resumen de Telegram. Sin Gmail, Claude ni Telegram."""
import tests  # noqa: F401  (base local, antes que webapp)
import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from config import catalogos
from tests.test_agente_correos import Base, pagina
from webapp import (agente_aprendizaje as ap, agente_contexto, agente_correo as ac, agente_db, agente_ia,
                    agente_telegram as tg, app as panel)

db = tests.db
USO = {"costo_usd": 0.001}


class ConTelegram(Base):
    def setUp(self):
        super().setUp()
        catalogos.invalidar()
        self.enviados, self.n = [], 100

        def falso(metodo, **datos):
            self.enviados.append((metodo, datos))
            self.n += 1
            return {"ok": True, "result": {"message_id": self.n}}
        for p in (mock.patch.object(ac, "_tg", falso), mock.patch.object(ac, "TELEGRAM_CHAT_ID", "1"),
                  mock.patch.object(ac, "TELEGRAM_BOT_TOKEN", "x")):
            p.start()
            self.addCleanup(p.stop)

    def pendiente(self, n=1, **extra):
        return self.correo(n, **{"estado": "pendiente", "categoria": "consulta_socio", "prioridad": "media", "accion": "revisar",
                                 "member_id": "IPIDET-0001", "resumen": f"Pide un plazo {n}", "respuesta_borrador": "Hola:\n\n[COMPLETAR: plazo]",
                                 "datos_faltantes": ["Fecha límite para pagar"], **extra})

    def textos(self):
        return [d["text"] for m, d in self.enviados if m == "sendMessage"]

    def boton(self, dato):
        ac.procesar_update_telegram({"callback_query": {"id": "1", "data": dato, "from": {"first_name": "Ana"},
                                                        "message": {"chat": {"id": 1}}}})

    def mensaje(self, texto, responde_a=None):
        ac.procesar_update_telegram({"message": {"chat": {"id": 1}, "text": texto,
                                                 **({"reply_to_message": {"message_id": responde_a}} if responde_a else {})}})


def reescrito(*a, **k):
    return {"respuesta": "Hola:\n\nPuede pagar hasta fin de mes.", "datos_faltantes": [], "nota": "Listo"}, USO


class TestPreguntas(ConTelegram):
    def preguntar(self, preguntas=(), sabe=()):
        with mock.patch.object(agente_ia, "agrupar_preguntas", lambda *a: ({"preguntas": list(preguntas), "ya_se_sabe": list(sabe)}, USO)) as _:
            return ap.preguntar_al_equipo()

    def pregunta(self, correos, pid=None):
        return {"pregunta_id": pid, "pregunta": "¿Hasta cuándo puedo pagar?", "motivo": "Definir el plazo", "categoria": "Pagos", "correos": correos}

    def test_una_respuesta_destraba_varios_correos(self):
        a, b, c = self.pendiente(1), self.pendiente(2), self.pendiente(3, estado="respondido_gmail")
        self.assertEqual(self.preguntar([self.pregunta([1, 2])])["preguntas"], 1)
        self.assertEqual(self.preguntar([self.pregunta([1])])["leidos"], 0)      # ya se miraron: sin costo
        p = ap.preguntas_con_correos()[0]
        self.assertEqual(set(p["esperan"]), {str(a), str(b)})
        ap.aprobar(p["_id"], p["pregunta"], "Hasta fin de mes.", "Pagos", False, "Ana")
        with mock.patch.object(agente_ia, "reescribir", reescrito), mock.patch.object(agente_contexto, "conocimiento", lambda: ("", {})):
            self.assertEqual(len(ac.destrabar(p["_id"], "Ana")), 2)
        doc = agente_db.get_correo(str(a))
        self.assertIn("fin de mes", doc["respuesta_borrador"])
        self.assertEqual(doc["estado"], "pendiente")                # nada se envía
        self.assertEqual(ac.aportes_del_equipo(doc), [])            # ya es FAQ: no se propone otra
        self.assertFalse(db.faqs.find_one()["autorizada"])
        self.assertNotIn("chat", agente_db.get_correo(str(c)))

    def test_correo_nuevo_se_suma_a_la_pregunta_abierta(self):
        self.pendiente(1)
        self.preguntar([self.pregunta([1])])
        pid = ap.preguntas_con_correos()[0]["_id"]
        self.pendiente(2)
        self.assertEqual(self.preguntar([self.pregunta([1], pid)])["preguntas"], 0)
        self.assertEqual(len(ap.preguntas_con_correos()[0]["esperan"]), 2)
        self.pendiente(3)
        self.preguntar([self.pregunta([1])])                         # la misma pregunta sin su id: tampoco se duplica
        self.assertEqual([len(p["esperan"]) for p in ap.preguntas_con_correos()], [3])

    def test_lo_que_ya_se_sabe_se_rehace_una_sola_vez(self):
        a = self.pendiente(1)
        self.assertEqual(self.preguntar(sabe=[1])["por_rehacer"], 1)
        self.assertEqual(agente_db.tomar_para_rehacer()["_id"], a)
        agente_db.correos_col.update_one({"_id": a}, {"$set": {"preguntas_at": None}})
        self.assertEqual(self.preguntar(sabe=[1])["por_rehacer"], 0)


class TestRehacer(ConTelegram):
    ANALISIS = {"categoria": "consulta_socio", "prioridad": "alta", "requiere_respuesta": True, "accion": "responder", "fuentes_usadas": [],
                "solo_fuentes_autorizadas": True, "datos_sensibles": False, "puede_enviarse_sin_revision": True, "confianza": 1,
                "resumen": "r", "motivo": "m", "respuesta": "Nuevo borrador", "datos_faltantes": [], "contacto": {}, "postulacion": {}}

    def rehacer(self, analizar):
        gmail = mock.Mock(hilo=mock.Mock(side_effect=OSError), original=mock.Mock(return_value=None))
        with mock.patch.object(agente_ia, "analizar", analizar), mock.patch.object(ac, "_gmail", lambda c: gmail), \
                mock.patch.object(ac, "enviar_respuesta") as enviar:
            n = ac.rehacer_marcados()
        enviar.assert_not_called()
        return n

    def test_no_toca_lo_trabajado_ni_envia_ni_avisa(self):
        faq = db.faqs.insert_one({"question": "¿Cómo pago?", "answer": "En línea", "active": True}).inserted_id
        a = self.pendiente(1, hilo_previo=[{"de": "x@ejemplo.com", "texto": "antes"}])
        b = self.pendiente(2, chat=[{"rol": "equipo", "texto": "cambia esto"}])
        self.assertEqual(agente_db.marcar_para_rehacer(), 1)
        self.assertEqual(agente_db.contar()[0]["rehaciendo"], 1)
        db.config.update_one({"_id": "agente_correo_config"}, {"$set": {"modo": "automatico"}}, upsert=True)
        catalogos.invalidar()
        self.assertEqual(self.rehacer(lambda *x, **k: ({**self.ANALISIS, "fuentes_usadas": [f"faq:{faq}"]}, dict(USO))), 1)
        doc = agente_db.get_correo(str(a))
        self.assertEqual((doc["respuesta_borrador"], doc["estado"]), ("Nuevo borrador", "pendiente"))
        self.assertEqual(doc["hilo_previo"][0]["texto"], "antes")               # Gmail no respondió: no se pierde el hilo
        self.assertEqual(list(doc["fuentes_titulos"].values()), ["¿Cómo pago?"])  # también las de «solo borradores»
        self.assertIn("COMPLETAR", agente_db.get_correo(str(b))["respuesta_borrador"])
        self.assertEqual(self.enviados, [])

    def test_si_falla_conserva_el_borrador(self):
        a = self.pendiente(1)
        agente_db.marcar_para_rehacer()

        def falla(*x, **k):
            raise agente_ia.AgenteIAError("Sin saldo", transitorio=True)
        self.assertEqual(self.rehacer(falla), 0)
        doc = agente_db.get_correo(str(a))
        self.assertEqual((doc["estado"], doc["rehacer"]), ("pendiente", True))
        self.assertIn("COMPLETAR", doc["respuesta_borrador"])

    def test_fuente_inventada_se_quita_y_no_ayuda_a_salir_solo(self):
        a = self.pendiente(1)
        agente_db.marcar_para_rehacer()
        self.rehacer(lambda *x, **k: ({**self.ANALISIS, "fuentes_usadas": ["VIGENTE HOY", "faq:" + "a" * 24]}, dict(USO)))
        doc = agente_db.get_correo(str(a))
        self.assertEqual((doc["fuentes_usadas"], doc["solo_fuentes_autorizadas"]), ([], False))

    def test_un_reclamo_nunca_se_cierra_solo(self):
        a, b = self.pendiente(1), self.pendiente(2, categoria="pago")
        agente_db.marcar_para_rehacer()
        self.rehacer(lambda doc, *x, **k: ({**self.ANALISIS, "requiere_respuesta": False, "respuesta": "",
                                            "categoria": "critico" if doc["_id"] == a else "pago"}, dict(USO)))
        self.assertEqual([agente_db.get_correo(str(i))["estado"] for i in (a, b)], ["pendiente", "ignorado"])

    def test_adjuntos_al_reescribir(self):
        texto = agente_ia._bloques_correo({"cuerpo": "Adjunto", "adjuntos": [{"nombre": "constancia.pdf", "tipo": "application/pdf"}]}, {}, [])[-1]["text"]
        self.assertIn("Adjuntos: constancia.pdf", texto)


class TestCola(ConTelegram):
    def test_informativos_aparte_y_urgente_siempre_visible(self):
        self.pendiente(1)
        self.pendiente(2, categoria="proveedor", accion="reenviar_admin")
        self.pendiente(3, categoria="proveedor", accion="reenviar_admin", prioridad="alta")
        self.correo(4, estado="error", categoria=None)
        n = agente_db.contar()[0]
        self.assertEqual((n["atender"], n["informativos"]), (3, 1))
        self.assertEqual(len(agente_db.listar("atender")[0]), 3)
        self.assertEqual(len(agente_db.listar("informativos")[0]), 1)
        catalogos.invalidar()
        self.assertEqual(catalogos.get_correos_por_atender(), 3)

    def test_descartar_varios_respeta_lo_ya_atendido(self):
        a, b = self.pendiente(1), self.pendiente(2, estado="enviado")
        self.assertEqual(ac.descartar_varios([str(a), str(b)], "Ana"), 1)
        self.assertEqual(agente_db.get_correo(str(b))["estado"], "enviado")

    def test_pantallas(self):
        a = self.pendiente(1)
        ap.proponer("vacio", "¿Hasta cuándo puedo pagar?", "", "Pagos", "Definir", correo_ids=[str(a)])
        catalogos.invalidar()
        with mock.patch.object(panel, "_ctx", lambda request, **k: {
                "request": request, "ve": lambda s: True, "puede": lambda s: True, "p": {}, "is_admin": True, **k}):
            html = panel.inbox_page(pagina()).body.decode()
            self.assertIn("Guardar y rehacer 1 borrador<", html)
            self.assertIn("No necesitan respuesta", html)
            self.assertNotIn("Guardar y rehacer", panel.inbox_page(pagina(), vista="informativos").body.decode())
            self.assertIn("espera esta respuesta", panel.faqs_list(pagina("/faqs")).body.decode())
            with mock.patch.object(ac, "estado_webhook", lambda: {"configurado": False}):
                cfg = asyncio.run(panel.inbox_configuracion(pagina("/inbox/configuracion"))).body.decode()
        self.assertIn('value="claude-sonnet-5-6"', cfg)
        self.assertIn("Un resumen al día", cfg)


class TestTelegram(ConTelegram):
    def a_las(self, hora):
        d = datetime(2026, 12, 31, hora, 0, tzinfo=timezone(timedelta(hours=-5)))
        return mock.patch.object(agente_contexto, "hoy_lima", lambda: d)

    def test_resumen_una_vez_al_dia(self):
        agente_db.set_estado(ultima_revision=None)
        self.pendiente(1)
        self.pendiente(2, prioridad="alta", resumen="Reclamo urgente")
        self.pendiente(3, categoria="admision", member_id=None)
        with self.a_las(8):
            self.assertFalse(tg.resumen_si_toca())
        with self.a_las(9):
            self.assertTrue(tg.resumen_si_toca())
            self.assertFalse(tg.resumen_si_toca())
        [t] = self.textos()
        self.assertIn("2 correos por responder", t)
        self.assertLess(t.index("Reclamo urgente"), t.index("Pide un plazo 1"))
        self.assertIn("1 consulta del público", t)

    def test_solo_lo_urgente_interrumpe(self):
        doc = {"categoria": "pago", "prioridad": "media", "member_id": "x"}
        self.assertFalse(ac.se_avisa_al_momento(doc))
        self.assertTrue(ac.se_avisa_al_momento({**doc, "prioridad": "alta"}))
        self.assertTrue(ac.se_avisa_al_momento(doc, {"telegram_avisos": "cada_correo"}))

    def test_botones(self):
        a, b = self.pendiente(1), self.pendiente(2)
        with self.a_las(9):
            self.boton(f"ag:manana:{a}")
        with self.a_las(9), mock.patch.object(agente_contexto, "hoy_lima", lambda: datetime(2027, 1, 1, 9)):
            docs, _ = tg.por_responder()
        self.assertEqual([d["_id"] for d in docs][0], a)
        with mock.patch.object(agente_ia, "reescribir", reescrito), mock.patch.object(agente_contexto, "conocimiento", lambda: ("", {})):
            self.boton(f"ag:breve:{b}")
        self.assertIn("fin de mes", self.textos()[-1])
        self.assertEqual(ac.aportes_del_equipo(agente_db.get_correo(str(b))), [])
        self.boton(f"ag:descartar:{b}")
        self.assertEqual(agente_db.get_correo(str(b))["estado"], "descartado")
        self.enviados.clear()
        self.boton(f"ag:ver:{b}")
        self.assertEqual(self.textos(), [])

    def test_responder_una_pregunta_desde_telegram(self):
        a = self.pendiente(1)
        ap.proponer("vacio", "¿Hasta cuándo puedo pagar?", "", "Pagos", "Definir", correo_ids=[str(a)])
        self.mensaje("/preguntas")
        self.assertIn("1 correo espera", self.textos()[-1])
        msg = ap.propuestas_col.find_one()["telegram_msg_id"]
        with mock.patch.object(agente_ia, "reescribir", reescrito), mock.patch.object(agente_contexto, "conocimiento", lambda: ("", {})):
            self.mensaje("Hasta fin de mes.", msg)
            self.mensaje("Otra cosa", msg)
        self.assertEqual([f["answer"] for f in db.faqs.find()], ["Hasta fin de mes."])
        self.assertEqual(agente_db.get_correo(str(a))["datos_faltantes"], [])
        self.assertIn("ya fue atendido", self.textos()[-1])

    def test_faqs_desde_telegram(self):
        fid = str(db.faqs.insert_one({"question": "¿Cómo pago?", "answer": "Antes", "category": "Pagos", "active": True, "autorizada": True}).inserted_id)
        m = ap.proponer("mejora", "¿Cómo pago?", "En línea", faq_id=fid)
        n = ap.proponer("nueva", "¿Hay grabaciones?", "Sí", "Eventos")
        self.boton(f"fq:si:{m}")
        self.boton(f"fq:si:{n}")
        self.boton(f"fq:si:{n}")
        faqs = {f["question"]: f for f in db.faqs.find()}
        self.assertEqual(faqs["¿Cómo pago?"]["answer"], "En línea")
        self.assertTrue(faqs["¿Cómo pago?"]["autorizada"])
        self.assertFalse(faqs["¿Hay grabaciones?"]["autorizada"])
        self.assertEqual(len(faqs), 2)

    def test_otro_chat_no_puede(self):
        a = self.pendiente(1)
        ac.procesar_update_telegram({"callback_query": {"id": "1", "data": f"ag:descartar:{a}", "message": {"chat": {"id": 2}}}})
        self.assertEqual(agente_db.get_correo(str(a))["estado"], "pendiente")


if __name__ == "__main__":
    unittest.main()
