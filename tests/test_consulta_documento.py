"""Consulta de RUC y DNI: respuestas simuladas (nunca internet) y datos inventados."""
import tests  # noqa: F401  (base local, antes que webapp)
import base64
import json
import unittest
from unittest import mock

import httpx
import itsdangerous

from config import settings
from webapp import app as panel, auth, consulta_documento as cd, db as pdb

RUC, OTRO, DNI = "20100000009", "20100000017", "00000011"
FICHA = {"ruc": RUC, "razonSocial": "EMPRESA  DE PRUEBA S.A.C.", "nombreComercial": "-", "direccion": "AV. FICTICIA 123",
         "distrito": "LIMA", "provincia": "LIMA", "departamento": "LIMA", "estado": "ACTIVO", "condicion": "HABIDO"}


class TestConsulta(unittest.TestCase):
    def setUp(self):
        for c in (cd.cache_col, pdb.companies_col, pdb.members_col):
            c.delete_many({})
        cd._recientes.clear()
        p = mock.patch.object(settings, "APISPERU_DNIRUC_TOKEN", "token-inventado")
        p.start(); self.addCleanup(p.stop)

    def api(self, cuerpo, estado=200):
        p = mock.patch.object(cd.httpx, "get", return_value=httpx.Response(estado, json=cuerpo))
        self.addCleanup(p.stop)
        return p.start()

    def test_ruc_se_recuerda_y_no_crea_empresas(self):
        get = self.api(FICHA)
        r = cd.consultar(RUC)
        self.assertEqual((r["razon_social"], r["nombre_comercial"], r["direccion"], r["alerta"], r["empresa"]),
                         ("EMPRESA DE PRUEBA S.A.C.", "", "AV. FICTICIA 123, LIMA - LIMA - LIMA", "", None))
        cd.consultar(RUC)
        self.assertEqual(get.call_count, 1)
        self.assertNotIn("token", get.call_args.args[0])
        self.assertEqual(pdb.companies_col.count_documents({}), 0)

    def test_avisa_si_no_esta_habido(self):
        self.api({**FICHA, "estado": "BAJA DE OFICIO", "condicion": "NO HABIDO"})
        self.assertEqual(cd.consultar(RUC)["alerta"], "BAJA DE OFICIO y NO HABIDO")

    def test_empresa_registrada_aunque_falle_el_servicio(self):
        pdb.add_company("Prueba", RUC, "Empresa de Prueba")
        self.api({"message": "x"}, 500)
        r = cd.consultar(RUC)
        self.assertTrue(r["ok"] and r["error"])
        self.assertEqual(r["empresa"]["nombre"], "Prueba")

    def test_numero_malo_o_sin_token_no_consulta(self):
        get = self.api(FICHA)
        for n in ("20100000001", "123", ""):
            self.assertFalse(cd.consultar(n)["ok"])
        with mock.patch.object(settings, "APISPERU_DNIRUC_TOKEN", ""):
            self.assertTrue(cd.consultar(RUC)["sin_token"])
        get.assert_not_called()

    def test_respuesta_de_otro_numero_se_rechaza(self):
        self.api({**FICHA, "ruc": OTRO})
        self.assertFalse(cd.consultar(RUC)["ok"])
        self.assertEqual(cd.cache_col.count_documents({}), 0)

    def test_dni_socio_sale_del_padron_y_lo_demas_no_se_guarda(self):
        get = self.api({"dni": DNI, "nombres": "ANA", "apellidoPaterno": "PRUEBA", "apellidoMaterno": "FICTICIA"})
        self.assertEqual(cd.consultar(DNI)["nombre"], "PRUEBA FICTICIA ANA")
        self.assertEqual(cd.cache_col.count_documents({}), 0)
        pdb.members_col.insert_one({"member_id": "IPIDET-9101", "dni": DNI, "apellidos": "OTRA", "nombres": "Ana"})
        self.assertEqual(cd.consultar(DNI)["member_id"], "IPIDET-9101")
        self.assertEqual(get.call_count, 1)

    def test_el_nombre_de_la_boleta_es_el_del_dni(self):
        get = self.api({"dni": DNI, "nombres": "ANA MARÍA", "apellidoPaterno": "PRUEBA", "apellidoMaterno": "FICTICIA"})
        def rev(nombre, **k):
            return cd.revisar_nombre({"tipo": "boleta", "destinatario_nombre": nombre, "destinatario_dni": DNI, **k})["estado"]
        self.assertEqual(rev("Ana Maria Prueba  Ficticia"), "igual")
        self.assertEqual(rev("Ana Maria Prueba Prueba"), "parecido")
        self.assertEqual(rev("Beto Ejemplo"), "otro")
        self.assertEqual(rev("Beto Prueba Ficticia"), "otro")      # un hermano: mismos apellidos, otra persona
        self.assertEqual(rev("x", tipo="factura"), "")
        self.assertEqual(get.call_count, 1)
        cd._recientes.clear()
        self.api({}, 500)
        self.assertEqual(rev("Ana"), "sin_consulta")

    def factura(self, razon, **k):
        """Factura en borrador de una empresa registrada con esa razón social; devuelve su id y el de la empresa."""
        eid = pdb.companies_col.insert_one({"nombre": "Comercial", "razon_social": razon, "ruc": RUC, **k}).inserted_id
        cid = pdb.comprobantes_col.insert_one({
            "tipo": "factura", "estado": "pre_registrado", "numero": "", "origen_emision": "plataforma", "empresa": "Comercial",
            "empresa_id": str(eid), "ruc_empresa": RUC, "monto_total": 10.0, "socios": [], "fecha_emision": "",
            "items": [{"producto_nombre": "Servicio", "monto": 10.0, "tipo_afectacion": "20"}]}).inserted_id
        self.addCleanup(pdb.comprobantes_col.delete_many, {})
        return str(cid), eid

    def emitir(self, cid):
        """Emite con el envío a SUNAT simulado: (respuesta, razones sociales enviadas)."""
        from fastapi.testclient import TestClient
        enviados = []

        def envio(comp, empresa):
            enviados.append((empresa["razon_social"], empresa["ruc"]))
            return {"ok": True, "accepted": True, "cdr_code": "0"}
        with mock.patch("webapp.sunat_client.emitir_factura", side_effect=envio), \
                mock.patch("webapp.sunat_client.check_configured", return_value=True):
            sesion = base64.b64encode(json.dumps({"user_email": "admin@ejemplo.test", "user_role": "admin"}).encode())
            cookie = itsdangerous.TimestampSigner(str(panel.SECRET_KEY)).sign(sesion).decode()
            auth.users_col.update_one({"email": "admin@ejemplo.test"}, {"$set": {"role": "admin", "active": True}}, upsert=True)
            auth.invalidar_accesos()
            r = TestClient(panel.app, cookies={"session": cookie}).post(f"/comprobantes/{cid}/sunat/emitir")
        return r, enviados

    def test_factura_sale_con_la_razon_social_de_su_ruc(self):
        self.api(FICHA)
        cid, eid = self.factura("Empresa Prueba SAC")
        r, enviados = self.emitir(cid)
        self.assertTrue(r.status_code == 200 and r.json()["ok"], r.text)
        self.assertEqual(enviados, [("EMPRESA DE PRUEBA S.A.C.", RUC)])
        c, e = pdb.comprobantes_col.find_one({}), pdb.companies_col.find_one({"_id": eid})
        self.assertEqual((c["razon_social"], c["estado"]), ("EMPRESA DE PRUEBA S.A.C.", "emitido"))
        self.assertEqual((e["razon_social"], e["direccion"], e["nombre"]),
                         ("EMPRESA DE PRUEBA S.A.C.", "AV. FICTICIA 123, LIMA - LIMA - LIMA", "Comercial"))

    def test_factura_con_ruc_de_otra_empresa_no_sale(self):
        self.api(FICHA)
        cid, eid = self.factura("Transportes Lejanos S.A.C.")
        r, enviados = self.emitir(cid)
        self.assertFalse(r.json()["ok"])
        self.assertIn("es de EMPRESA DE PRUEBA", r.json()["error"])
        self.assertEqual((enviados, pdb.comprobantes_col.find_one({})["estado"]), ([], "pre_registrado"))
        self.assertEqual(pdb.companies_col.find_one({"_id": eid})["razon_social"], "Transportes Lejanos S.A.C.")

    def test_factura_sin_servicio_sale_con_lo_registrado_y_completa_el_ruc(self):
        self.api({}, 500)
        cid, eid = self.factura("Empresa Prueba SAC")
        self.assertEqual(self.emitir(cid)[1], [("Empresa Prueba SAC", RUC)])
        self.assertNotIn("direccion", pdb.companies_col.find_one({"_id": eid}))
        self.api(FICHA)
        pdb.companies_col.update_one({"_id": eid}, {"$unset": {"ruc": ""}})
        self.assertTrue(cd.completar_ficha(cid))
        self.assertEqual(pdb.companies_col.find_one({"_id": eid})["ruc"], RUC)

    def test_pdf_dice_lo_que_recibio_sunat(self):
        from webapp.pdf_builder import _razon_emitida
        u = "urn:oasis:names:specification:ubl:schema:xsd:"
        x = (f'<Invoice xmlns:a="{u}CommonAggregateComponents-2" xmlns:b="{u}CommonBasicComponents-2"><a:AccountingCustomerParty><a:Party>'
             "<a:PartyLegalEntity><b:RegistrationName>OFICIAL S.A.C.</b:RegistrationName></a:PartyLegalEntity></a:Party></a:AccountingCustomerParty></Invoice>")
        self.assertEqual(_razon_emitida({"sunat_xml": x}), "OFICIAL S.A.C.")
        self.assertEqual(_razon_emitida({"sunat_xml": base64.b64encode(x.encode()).decode()}), "OFICIAL S.A.C.")
        self.assertEqual((_razon_emitida({}), _razon_emitida({"sunat_xml": "roto"})), ("", ""))

    def test_la_web_solo_da_lo_publico_del_ruc(self):
        pdb.add_company("Prueba", RUC, "Empresa de Prueba")
        get = self.api(FICHA)
        self.assertEqual(set(cd.ruc_para_la_web(RUC)), {"encontrado", "razon_social", "direccion", "alerta"})
        self.assertEqual(cd.ruc_para_la_web(DNI), {"encontrado": False})
        self.assertEqual(get.call_count, 1)

    def test_la_web_pide_cuenta(self):
        from fastapi.testclient import TestClient
        get = self.api(FICHA)
        r = TestClient(panel.app).post("/web/api/ruc", json={"ruc": RUC})
        self.assertGreaterEqual(r.status_code, 400)
        get.assert_not_called()

    def test_ruta_de_egresos(self):
        self.assertEqual(auth.section_for_path("/egresos/api/consulta"), "egresos")

    def test_ruta_de_cobranzas(self):
        self.assertEqual(auth.section_for_path("/api/facturacion/consulta"), "billing")
        self.assertTrue(any(getattr(r, "path", "") == "/api/facturacion/consulta" for r in panel.app.routes))


if __name__ == "__main__":
    unittest.main()
