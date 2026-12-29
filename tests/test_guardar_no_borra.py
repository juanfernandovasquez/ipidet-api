"""R17: guardar nunca borra lo que la persona no tocó, y vaciar un campo lo vacía de verdad."""
import base64
import html
import json
import re
import unittest
from unittest import mock

import itsdangerous
from bson import ObjectId

from tests import db, limpiar

from fastapi.testclient import TestClient  # noqa: E402
from webapp import app as appmod, auth, db as pdb  # noqa: E402

ADMIN = {"email": "admin@ejemplo.test", "role": "admin", "permisos": [], "active": True, "cargos": []}


class GuardarNoBorra(unittest.TestCase):
    def setUp(self):
        limpiar()
        p = mock.patch.object(auth, "acceso", lambda email: ADMIN if email else None)
        p.start()
        self.addCleanup(p.stop)
        self.c = TestClient(appmod.app, base_url="https://testserver", headers={"origin": "https://testserver"}, follow_redirects=False)
        datos = base64.b64encode(json.dumps({"user_email": ADMIN["email"], "user_role": "admin"}).encode())
        self.c.cookies.set("session", itsdangerous.TimestampSigner(str(appmod.SECRET_KEY)).sign(datos).decode())

    def pago(self, **k):
        return str(db.payments.insert_one({"member_id": "IPIDET-0001", "periodo": "2026", "estado": "debe", **k}).inserted_id)

    def ver(self, pid):
        return db.payments.find_one({"_id": ObjectId(pid)})

    def comprobante(self, linea, **k):
        return str(db.comprobantes.insert_one({"numero": "B001-7", "tipo": "boleta", "estado": "emitido", "monto_total": 100,
                                               "items": [{"member_id": "IPIDET-0001", "monto": 100, **linea}], **k}).inserted_id)

    # ── Cobranzas ──
    def test_pago_solo_cambia_lo_enviado(self):
        pid = self.pago(estado="pagado", fecha_pago="2026-12-01", medio_pago="Niubiz", empresa_pagadora="X", empresa_id="abc",
                        banco_origen="BCP", link_constancia="https://ejemplo.test/1")
        r = self.c.post(f"/api/billing/{pid}/update", json={"operacion": "123456"})
        self.assertEqual(r.status_code, 200)
        d = self.ver(pid)
        self.assertEqual((d["estado"], d["fecha_pago"], d["medio_pago"], d["empresa_id"], d["operacion"]),
                         ("pagado", "2026-12-01", "Niubiz", "abc", "123456"))
        self.c.post(f"/api/billing/{pid}/update", json={"empresa": "", "empresa_id": "", "banco_origen": "", "fecha_pago": "", "link_constancia": ""})
        d = self.ver(pid)
        self.assertEqual([d.get(k) for k in ("empresa_pagadora", "empresa_id", "banco_origen", "fecha_pago", "link_constancia")], [None] * 5)

    def test_numero_ligado_se_corrige_en_comprobantes(self):
        pid = self.pago(estado="pagado", num_comprobante="B001-7")
        cid = self.comprobante({"payment_id": pid, "tipo_pago": "principal"})
        db.payments.update_one({"_id": ObjectId(pid)}, {"$set": {"comprobante_id": cid}})
        r = self.c.post(f"/api/billing/{pid}/update", json={"num_comprobante": ""})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.ver(pid)["num_comprobante"], "B001-7")
        db.comprobantes.update_one({}, {"$set": {"estado": "anulado"}})
        self.assertEqual(self.c.post(f"/api/billing/{pid}/update", json={"num_comprobante": ""}).status_code, 200)
        self.assertEqual((self.ver(pid)["num_comprobante"], self.ver(pid)["comprobante_id"]), (None, None))

    def test_parcial_devuelve_el_estado(self):
        pid = self.pago(monto_total=100)
        r = self.c.post(f"/api/billing/{pid}/parciales/add", json={"monto": 40}).json()
        self.assertEqual(r["estado"], "parcial")
        self.c.post(f"/api/billing/{pid}/update", json={"banco_origen": "BCP"})
        self.assertEqual(self.ver(pid)["estado"], "parcial")

    def cuotas(self, n=3):
        return [{"numero": i, "monto": 100, "estado": "pendiente", "codigo_cuota": f"IPIDET-0001-2026-C{i:02d}"} for i in range(1, n + 1)]

    def test_cuota_conserva_lo_no_enviado(self):
        cs = self.cuotas()
        cs[0].update(estado="pagado", fecha_pago="2026-12-02", medio_pago="Niubiz")
        pid = self.pago(estado="fraccionamiento", cuotas=cs, monto_objetivo=300)
        self.c.post(f"/api/billing/{pid}/cuotas/1/update", json={"operacion": "9"})
        q = self.ver(pid)["cuotas"][0]
        self.assertEqual((q["estado"], q["fecha_pago"], q["medio_pago"], q["operacion"]), ("pagado", "2026-12-02", "Niubiz", "9"))
        self.c.post(f"/api/billing/{pid}/cuotas/1/update", json={"estado": "pendiente"})
        self.assertIsNone(self.ver(pid)["cuotas"][0]["fecha_pago"])

    def test_eliminar_cuota_no_rompe_llaves(self):
        pid = self.pago(estado="fraccionamiento", cuotas=self.cuotas(), monto_objetivo=300)
        self.comprobante({"payment_id": pid, "tipo_pago": "cuota", "cuota_numero": 3})
        self.assertEqual(self.c.post(f"/api/billing/{pid}/cuotas/3/delete").status_code, 409)
        r = self.c.post(f"/billing/{pid}/cuotas/3/delete", data={"redirect_to": "/fraccionamientos"})
        self.assertIn("error=", r.headers["location"])
        r = self.c.post(f"/api/billing/{pid}/cuotas/1/delete").json()
        self.assertEqual([q["numero"] for q in r["cuotas"]], [2, 3])      # la 3 tiene comprobante: no se renumera
        db.comprobantes.delete_many({})
        self.c.post(f"/api/billing/{pid}/cuotas/2/delete")
        self.assertEqual([(q["numero"], q["codigo_cuota"][-3:]) for q in self.ver(pid)["cuotas"]], [(1, "C01")])
        for col, doc in (("bancos_movimientos", {"claves": [f"cuota:{pid}:1"]}), ("web_ordenes", {"clave": f"cuota:{pid}:1", "estado": "confirmada"})):
            _id = db[col].insert_one(doc).inserted_id
            self.assertEqual(self.c.post(f"/api/billing/{pid}/cuotas/1/delete").status_code, 409, col)
            db[col].delete_one({"_id": _id})

    def test_eliminar_parcial_con_comprobante(self):
        pid = self.pago(estado="parcial", monto_total=100)
        cid = self.comprobante({"payment_id": pid, "tipo_pago": "parcial"})
        pdb.add_pago_parcial(pid, 40, comprobante_id=cid)
        pdb.add_pago_parcial(pid, 10)
        self.assertEqual(self.c.post(f"/api/billing/{pid}/parciales/1/delete").status_code, 409)
        self.assertEqual(self.c.post(f"/api/billing/{pid}/parciales/2/delete").json()["estado"], "parcial")

    # ── Público: abrir y guardar sin cambios no altera nada ──
    def test_publico_ida_y_vuelta(self):
        antes = {"nombre": "Ana", "apellido": "Prueba", "email": "ana@ejemplo.test", "titulo": "Contabilidad", "fuente": "feria",
                 "fuente_detalle": "Feria", "dni": "", "celular": "9", "empresa": "E", "ciudad": "Lima", "notas": "n"}
        pid = db.publico.insert_one(dict(antes, estado="nuevo", tags=[])).inserted_id
        pag = self.c.get(f"/publico/{pid}").text
        form = re.search(rf'<form[^>]*action="/publico/{pid}/update".*?</form>', pag, re.S).group(0)
        datos = {n: html.unescape(v) for n, v in re.findall(r'<input[^>]*name="(\w+)"[^>]*value="([^"]*)"', form)}
        for n, cuerpo in re.findall(r'<select name="(\w+)".*?>(.*?)</select>', form, re.S):
            datos[n] = re.search(r'value="([^"]*)" selected', cuerpo).group(1)
        datos["notas"] = re.search(r"<textarea[^>]*>(.*?)</textarea>", form, re.S).group(1)
        self.c.post(f"/publico/{pid}/update", data=datos)
        d = db.publico.find_one({"_id": pid})
        self.assertEqual({k: d.get(k) for k in antes}, antes)

    def test_publico_correo_repetido_no_falla(self):
        db.publico.create_index("email", unique=True)
        db.publico.insert_one({"email": "a@ejemplo.test"})
        pid = db.publico.insert_one({"email": "b@ejemplo.test", "nombre": "B"}).inserted_id
        r = self.c.post(f"/publico/{pid}/update", data={"nombre": "B", "email": "a@ejemplo.test"})
        self.assertIn("error=", r.headers["location"])

    # ── Zoom ──
    def test_zoom_sin_reporte_conserva_la_asistencia(self):
        eid = str(db.eventos_ipidet.insert_one({"titulo": "E", "fecha": "2026-12-01"}).inserted_id)
        reg = [{"email": "a@ejemplo.test", "first_name": "A"}, {"email": "b@ejemplo.test", "first_name": "B"}]
        pdb.sync_zoom_data(eid, "1", "Tema", reg, [{"user_email": "a@ejemplo.test", "duration": 1800}])
        for participantes in (None, []):
            pdb.sync_zoom_data(eid, "1", "", reg, participantes)
            ev = db.eventos_ipidet.find_one()
            self.assertEqual([(r["email"][0], r["asistio"], r["duracion_min"]) for r in ev["zoom_registrants"]], [("a", True, 30), ("b", False, None)])
            self.assertEqual(ev["zoom_titulo"], "Tema")
        with self.assertRaises(ValueError):
            pdb.sync_zoom_data(eid, "1", "", [], None)
        self.assertEqual(len(db.eventos_ipidet.find_one()["zoom_registrants"]), 2)

    def test_zoom_no_quita_la_marca_de_socio(self):
        db.publico.insert_one({"email": "a@ejemplo.test", "es_socio": True, "member_id": "IPIDET-0001"})
        pdb.upsert_prospectos_from_zoom("e", "E", "2026-12-01", "1", [{"email": "a@ejemplo.test", "es_socio": False, "asistio": True}])
        self.assertTrue(db.publico.find_one()["es_socio"])

    # ── Otras fichas ──
    def test_evento_empresa_pendiente_y_socio(self):
        eid = str(db.eventos_ipidet.insert_one({"titulo": "E", "fecha": "2026-12-01", "tipo_evento": "Tipo antiguo", "cobro": "pago", "precio": "S/ 50"}).inserted_id)
        self.c.post(f"/eventos/{eid}/update", data={"titulo": "E2", "fecha": "2026-12-01", "tipo_evento": "Tipo antiguo", "precio": "viejo"})
        ev = db.eventos_ipidet.find_one()
        self.assertEqual((ev["titulo"], ev["tipo_evento"], ev["precio"]), ("E2", "Tipo antiguo", "S/ 50"))
        db.companies.insert_one({"nombre": "Una", "ruc": "20000000001"})
        otra = db.companies.insert_one({"nombre": "Otra", "ruc": "20000000002", "grupo": "G"}).inserted_id
        r = self.c.post(f"/empresas/{otra}/update", data={"nombre": "Otra", "ruc": "20000000001"})
        self.assertIn("error=", r.headers["location"])
        self.assertEqual(db.companies.find_one({"_id": otra})["ruc"], "20000000002")
        pen = pdb.create_pendiente("T")
        pdb.update_pendiente(pen, "T", "", "media", "resuelto")
        antes = db.pendientes.find_one()["resuelto_at"]
        pdb.update_pendiente(pen, "T2", "", "media", "resuelto")
        self.assertEqual(db.pendientes.find_one()["resuelto_at"], antes)
        db.members.insert_one({"member_id": "IPIDET-0001", "nombres": "Ana", "apellidos": "PRUEBA", "celular": "999", "estado": "activo"})
        self.assertEqual(self.c.post("/members/IPIDET-0001/update", json={"centro_trabajo": "Y"}).status_code, 200)
        m = db.members.find_one()
        self.assertEqual((m["celular"], m["centro_trabajo"], m["nombres"]), ("999", "Y", "Ana"))

    def test_linea_de_otra_persona_no_hereda_vinculos(self):
        cid = self.comprobante({"producto_nombre": "P", "postulante_id": "a" * 24, "descuento_motivo": "Convenio"}, numero="E001-7", origen_emision="sol", fecha_emision="2026-12-01")
        cuerpo = {"numero": "E001-7", "tipo": "boleta", "fecha_emision": "2026-12-01", "monto_total": 100}
        with mock.patch.object(pdb, "validar_lineas_de_ingreso", lambda *a: ""):
            for mid, esperado in (("IPIDET-0001", "Convenio"), ("IPIDET-0002", None)):
                r = self.c.post(f"/comprobantes/{cid}/update", json={**cuerpo, "items": [{"member_id": mid, "producto_nombre": "P", "monto": 100, "tipo_afectacion": "20"}]})
                self.assertEqual(r.status_code, 200, r.text)
                it = db.comprobantes.find_one()["items"][0]
                self.assertEqual((it.get("descuento_motivo"), bool(it.get("postulante_id"))), (esperado, bool(esperado)))


if __name__ == "__main__":
    unittest.main()
