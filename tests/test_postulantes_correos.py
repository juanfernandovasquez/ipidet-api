"""El mismo ciclo que llena la cola pone al día Postulantes, y una persona puede usar varios correos. Datos inventados."""
import tests  # noqa: F401  (base local, antes que webapp)
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from bson import ObjectId

from config import catalogos
from gmail.client import GmailClient
from webapp import agente_correo as ac, agente_db, agente_ia, convocatorias, db as pdb
from webapp.sitio import ordenes

db = tests.db
HOY = datetime.now(timezone.utc).replace(hour=17, minute=0, second=0, microsecond=0) - timedelta(days=1)


def dia(d):
    return pdb._fecha_lima(d)


class Base(unittest.TestCase):
    def setUp(self):
        tests.limpiar()
        catalogos.set_catalogo("requisitos_admision", [{"id": "cv", "label": "Currículum", "corto": "CV"}])
        self.pid, self.pos = self.persona("ana@ejemplo.com", "Ana", "Ficticia Prueba", "aprobado")

    def persona(self, email, nombre, apellido, etapa="consulta"):
        pid = pdb.create_prospecto(nombre=nombre, apellido=apellido, email=email)
        pos, _ = pdb.crear_postulacion(pid)
        db.postulantes.update_one({"_id": ObjectId(pos)}, {"$set": {"etapa": etapa}})
        return pid, pos

    def ver(self, pos=None):
        return pdb.get_postulante(pos or self.pos)

    def correo(self, email="ana@ejemplo.com", estado="pendiente", fecha=HOY, **extra):
        return str(agente_db.correos_col.insert_one({"clave": f"mid:{ObjectId()}", "de_email": email, "estado": estado,
                   "fecha": fecha, "categoria": "pago", "remitente_verificado": True, **extra}).inserted_id)


class TestNovedad(Base):
    def test_anota_sin_marcar_nada(self):
        cid = self.correo()
        ac._novedad_de_postulante(cid, {"postulacion": {"novedad": "Envió su constancia y pide factura", "requisitos_enviados": ["cv", "inventado"]}})
        ac._novedad_de_postulante(cid, {"postulacion": {"novedad": "Pide factura", "requisitos_enviados": []}})   # reanálisis
        d = self.ver()
        self.assertEqual([n["texto"] for n in d["novedades"]], ["Pide factura"])
        self.assertEqual(d["etapa"], "aprobado")
        self.assertFalse(d["requisitos"]["cv"]["hecho"])
        self.assertIn("falta revisarlo", d["requisitos"]["cv"]["nota"])
        self.assertNotIn("inventado", d["requisitos"])
        self.assertEqual(db.payments.count_documents({}), 0)

    def test_no_pisa_al_equipo_ni_acepta_remitente_sin_verificar(self):
        pdb.marcar_requisito_postulante(self.pos, "cv", False, "equipo", nota="Le falta la segunda hoja")
        ac._novedad_de_postulante(self.correo(), {"postulacion": {"novedad": "", "requisitos_enviados": ["cv"]}})
        self.assertEqual(self.ver()["requisitos"]["cv"]["nota"], "Le falta la segunda hoja")
        falso = self.correo(remitente_verificado=False)
        ac._novedad_de_postulante(falso, {"postulacion": {"novedad": "Dice que ya pagó", "requisitos_enviados": []}})
        self.assertFalse(self.ver().get("novedades"))

    def test_el_esquema_y_las_reglas_lo_piden(self):
        self.assertIn("postulacion", agente_ia.ESQUEMA_ANALISIS["required"])
        self.assertIn("requisitos_enviados", agente_ia._reglas({}, "x@ejemplo.com"))


class TestEnviados(Base):
    def test_lo_que_inicia_el_equipo_y_lo_pendiente(self):
        self.correo(fecha=HOY - timedelta(days=3))
        n = pdb.anotar_enviados_a_postulantes([{"para": ["ana@ejemplo.com", "nadie@ejemplo.com"], "fecha": HOY, "asunto": "Bienvenida"}])
        self.assertEqual(n, 1)
        uc = self.ver()["ultima_comunicacion"]
        self.assertEqual((uc["fecha"], uc["de"]), (dia(HOY), "ipidet"))
        self.assertTrue(uc["por_responder"])          # un correo para todos no contesta su pregunta
        db.correos.update_one({}, {"$set": {"estado": "respondido_gmail"}})
        self.assertFalse(self.ver()["ultima_comunicacion"]["por_responder"])
        self.assertEqual(pdb.anotar_enviados_a_postulantes([{"para": ["ana@ejemplo.com"], "fecha": HOY - timedelta(days=9), "asunto": ""}]), 0)

    def test_guarda_hasta_donde_leyo(self):
        gmail = mock.Mock(address="buzon@ejemplo.com")
        gmail.enviados.return_value = ([{"para": ["ana@ejemplo.com"], "fecha": HOY, "asunto": "Hola"}], 77)
        self.assertEqual(ac._anotar_enviados(gmail), 1)
        ac._anotar_enviados(gmail)
        self.assertEqual([c.args[0] for c in gmail.enviados.call_args_list], [None, 77])


class TestReenvioInterno(unittest.TestCase):
    def test_solo_cuenta_lo_que_sale_de_ipidet(self):
        propias = {"uno@ipidet.test", "dos@ipidet.test"}

        def leer(para):
            conn = mock.Mock()
            conn.uid.return_value = ("OK", [(b"1", f"From: uno@ipidet.test\r\nTo: {para}\r\nDate: Tue, 29 Dec 2026 10:00:00 -0500\r\n\r\n".encode())])
            return GmailClient._nuestro_despues(conn, [b"1"], datetime(2026, 12, 28), propias)
        self.assertIsNone(leer("Dos <dos@ipidet.test>"))
        self.assertEqual(leer("dos@ipidet.test, ana@ejemplo.com"), b"1")


class TestOtroCorreo(Base):
    def test_unir_ficha_repetida(self):
        pid2, pos2 = self.persona("ana.otra@ejemplo.com", "Ana", "Ficticia")
        self.assertEqual([r["postulante_id"] for r in pdb.posibles_repetidas(self.ver())], [pos2])
        self.assertEqual(pdb.posibles_repetidas(self.ver(pos2)), [])     # se une desde la más avanzada
        self.assertIsNone(ordenes.postulacion_aprobada({"email": "ana.otra@ejemplo.com"}))
        pdb.agregar_correo_alterno(self.pos, " Ana.Otra@ejemplo.com ", "equipo")
        self.assertEqual(str(ordenes.postulacion_aprobada({"email": "ana.otra@ejemplo.com"})["_id"]), self.pos)
        self.assertEqual(convocatorias.de_la_persona("ana.otra@ejemplo.com")["etapa"], "aprobado")
        self.assertEqual(agente_db.buscar_prospecto("ana.otra@ejemplo.com")["prospecto_id"], self.pid)
        self.assertEqual(self.ver(pos2)["etapa"], "desistio")
        self.assertIsNotNone(db.publico.find_one({"_id": ObjectId(pid2)}))   # nada se borra
        self.correo("ana.otra@ejemplo.com")
        self.assertTrue(self.ver()["ultima_comunicacion"]["por_responder"])

    def test_correo_sin_ficha_y_rechazos(self):
        pdb.agregar_correo_alterno(self.pos, "nueva@ejemplo.com", "equipo")
        self.assertEqual(str(pdb.ficha_publico_de("nueva@ejemplo.com")["_id"]), self.pid)
        db.members.insert_one({"member_id": "IPIDET-9001", "emails": [{"email": "socio@ejemplo.com", "estado": "habilitado"}]})
        _, avanzada = self.persona("beto@ejemplo.com", "Beto", "Inventado", "aprobado")
        _, atras = self.persona("caro@ejemplo.com", "Caro", "Inventada")
        for pos, email in ((self.pos, "socio@ejemplo.com"), (self.pos, "sin-arroba"), (atras, "beto@ejemplo.com")):
            with self.assertRaises(ValueError):
                pdb.agregar_correo_alterno(pos, email, "equipo")
        self.assertEqual(self.ver(avanzada)["etapa"], "aprobado")


if __name__ == "__main__":
    unittest.main()
