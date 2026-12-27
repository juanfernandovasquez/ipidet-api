"""Preguntas a la IA del Inicio: solo lee, responde solo de las secciones que la persona ve y respeta los topes."""
import json
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from tests import db, limpiar

from webapp import agente_ia, asistente, auth  # noqa: E402

ADMIN = {"email": "admin@ejemplo.test", "role": "admin", "permisos": {}, "acciones": []}


def persona(*secciones):
    return {"email": "vocal@ejemplo.test", "role": "viewer", "permisos": {s: "ver" for s in secciones}, "acciones": []}


def respuesta(*bloques, stop="end_turn"):
    return NS(content=list(bloques), stop_reason=stop, model="prueba", usage=NS(
        input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0))


def texto(t):
    return NS(type="text", text=t)


def usar(nombre, **entrada):
    return NS(type="tool_use", id="t1", name=nombre, input=entrada)


class Asistente(unittest.TestCase):
    def setUp(self):
        limpiar()
        db.members.insert_one({"member_id": "IPIDET-9001", "apellidos": "PRUEBA", "nombres": "Ana", "estado": "activo", "dni": "12345678",
                               "emails": [{"email": "ana@ejemplo.test", "estado": "habilitado", "principal": True}]})
        self.pedidos = []

    def preguntar(self, acc, guion, pregunta="¿Cómo vamos?", **extra):
        guion = iter(guion)

        def crear(parametros, _modelo):
            self.pedidos.append({**parametros, "messages": list(parametros["messages"])})
            r = next(guion)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.object(auth, "acceso", return_value=acc), mock.patch.object(agente_ia, "_crear", crear):
            r = asistente.preguntar(NS(session={"user_email": acc["email"]}), {"pregunta": pregunta, **extra})
        return (r, 200) if isinstance(r, dict) else (json.loads(r.body), r.status_code)

    def test_consulta_y_responde_con_su_fuente(self):
        r, _ = self.preguntar(ADMIN, [respuesta(usar("buscar_socios", texto="ana"), stop="tool_use"), respuesta(texto("Hay **1**."))])
        self.assertEqual((r["respuesta"], r["fuentes"]), ("Hay **1**.", [{"nombre": "Socios", "url": "/members"}]))
        resultado = self.pedidos[1]["messages"][-1]["content"][0]["content"]
        self.assertIn('"total_encontrados": 1', resultado)
        self.assertNotIn("12345678", resultado)
        self.assertEqual(db.asistente_preguntas.find_one()["estado"], "ok")

    def test_solo_sus_secciones(self):
        nombres = {h["name"] for h in asistente.Panel(persona("eventos")).herramientas()}
        self.assertIn("buscar_eventos", nombres)
        self.assertFalse(nombres & {"buscar_socios", "deudas_de_socios", "resumen_egresos", "buscar_correos", "buscar_publico"})
        # Aunque el modelo la pida igual, el código no la ejecuta.
        r, error = asistente.Panel(persona("eventos")).ejecutar("deudas_de_socios", {"periodo": ""})
        self.assertTrue(error)
        self.assertNotIn("PRUEBA", r)
        ficha = asistente.Panel(persona("members"))._t_ficha_socio("IPIDET-9001")
        self.assertFalse({"cuenta", "comprobantes"} & set(ficha))
        self.assertIn("cuenta", asistente.Panel(ADMIN)._t_ficha_socio("IPIDET-9001"))

    def test_resumen_general_por_seccion(self):
        res = asistente.Panel(persona("eventos"))._t_resumen_general()
        self.assertFalse({"banco", "cobranza_del_periodo", "socios", "publico_no_socios"} & set(res))
        self.assertIn("cobranza_del_periodo", asistente.Panel(ADMIN)._t_resumen_general())

    def test_dice_a_que_no_tiene_acceso(self):
        t = asistente._sistema(asistente.Panel(persona("eventos")))[0]["text"]
        self.assertIn("Bancos y conciliación", t)
        self.assertNotIn("Eventos y ponentes", t)
        self.assertNotIn("no tiene acceso", asistente._sistema(asistente.Panel(ADMIN))[0]["text"])

    def test_nunca_escribe(self):
        panel = asistente.Panel(ADMIN)
        self.assertNotIn("guardar_faq", {h["name"] for h in panel.herramientas()})
        self.assertTrue(panel.ejecutar("guardar_faq", {"pregunta": "a", "respuesta": "b", "categoria": "", "faq_id": ""})[1])
        self.assertEqual(db.faqs.count_documents({}), 0)

    def test_toda_herramienta_tiene_permiso_y_funciona(self):
        entradas = {"texto": "ana", "periodo": "", "anio": "", "etapa": "abiertas", "member_id": "IPIDET-9001", "evento_id": "0" * 24,
                    "desde": "2026-01-01", "hasta": "2026-12-31"}
        panel = asistente.Panel(ADMIN)
        db.egresos.insert_one({"numero": 1, "concepto": "Local", "monto": 100, "estado": "pagado", "categoria": "Eventos", "fecha_pago": "2026-03-02"})
        db.egresos.insert_one({"numero": 2, "concepto": "Error", "monto": 50, "estado": "anulado", "fecha_pago": "2026-03-02"})
        self.assertEqual({h["name"] for h in panel.herramientas()}, set(asistente.PERMISO))
        for h in panel.herramientas():
            with self.subTest(h["name"]):
                r, error = panel.ejecutar(h["name"], {k: entradas[k] for k in h["input_schema"]["properties"]})
                self.assertFalse(error, r)
        self.assertEqual(panel._t_resumen_egresos("2026-01-01", "2026-12-31")["total_soles"], 100)

    def test_quien_puede(self):
        self.assertFalse(asistente.puede_usar(persona("dashboard", "members")))
        self.assertTrue(asistente.puede_usar(persona("asistente")))
        self.assertIsNone(asistente.para_inicio(persona("dashboard")))
        self.assertEqual(self.preguntar(persona("members"), [])[1], 403)

    def test_quien_ocupa_un_cargo_la_tiene_y_la_pierde_al_terminar(self):
        db.users.insert_one({"email": "ana@ejemplo.test", "role": "viewer", "permisos": ["dashboard:ver"], "active": True})
        db.consejo_directivo.insert_one({"member_id": "IPIDET-9001", "cargo": "Vocal", "desde": "2020-01-01"})
        auth.invalidar_accesos()
        self.assertTrue(asistente.puede_usar(auth.acceso("ana@ejemplo.test")))
        db.consejo_directivo.update_one({}, {"$set": {"hasta": "2021-01-01"}})
        auth.invalidar_accesos()
        self.assertFalse(asistente.puede_usar(auth.acceso("ana@ejemplo.test")))

    def test_recuerda_solo_su_conversacion(self):
        r, _ = self.preguntar(ADMIN, [respuesta(texto("Uno."))], "Primera")
        self.preguntar(ADMIN, [respuesta(texto("Dos."))], "Segunda", conversacion=r["conversacion"])
        self.assertEqual([m["content"] for m in self.pedidos[-1]["messages"]], ["Primera", "Uno.", "Segunda"])
        self.preguntar(persona("asistente"), [respuesta(texto("Tres."))], "Ajena", conversacion=r["conversacion"])
        self.assertEqual([m["content"] for m in self.pedidos[-1]["messages"]], ["Ajena"])

    def test_tope_diario_y_lo_fallido_no_cuenta(self):
        db.config.insert_one({"_id": "asistente_config", "max_dia_usuario": 1})
        with self.assertLogs("webapp.asistente", "ERROR"):
            self.assertEqual(self.preguntar(ADMIN, [agente_ia.AgenteIAError("x")])[1], 502)
        self.assertEqual(self.preguntar(ADMIN, [respuesta(texto("Sí."))])[1], 200)
        self.assertEqual(self.preguntar(ADMIN, [])[1], 429)

    def test_al_final_tiene_que_responder(self):
        rondas = [respuesta(usar("productos_y_precios"), stop="tool_use")] * asistente.MAX_RONDAS + [respuesta(texto("Listo."))]
        self.assertEqual(self.preguntar(ADMIN, rondas)[0]["respuesta"], "Listo.")
        self.assertEqual(self.pedidos[-1]["tool_choice"], {"type": "none"})


if __name__ == "__main__":
    unittest.main()
