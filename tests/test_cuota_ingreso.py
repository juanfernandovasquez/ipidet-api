"""Pago de ingreso de un admitido: cuota de ingreso (ordinario S/ 780, filial S/ 50) + su primera cuota anual, juntas o
por separado. Se registra solo en Comprobantes (línea con `postulante_id`) o lo paga en la página web; la postulación lo
lee de ahí y, al darle de alta, su primera cuota queda como diga ese comprobante. Nunca se emite nada solo."""
import base64
import json
import unittest
from unittest import mock

import itsdangerous
from bson import ObjectId
from fastapi.testclient import TestClient

from tests import db, limpiar

from webapp import app as appmod, auth  # noqa: E402
from webapp import db as pdb  # noqa: E402
from webapp.sitio import ordenes  # noqa: E402

ADMIN = {"email": "admin@ejemplo.test", "role": "admin", "permisos": {s[0]: "editar" for s in auth.SECCIONES},
         "acciones": [], "propios": {}, "por_cargo": []}


class PagoDeIngreso(unittest.TestCase):
    def setUp(self):
        limpiar()
        db.config.insert_one({"_id": "medios_pago", "valores": ["Transferencia bancaria"]})
        db.config.insert_one({"_id": "requisitos_admision", "valores": [{"id": "cv", "label": "Currículum", "corto": "CV"}]})
        self.prod = {}
        for nombre, tipo, precio, periodo in (("Ingreso ordinario", "cuota_ingreso", 780.0, ""),
                                              ("Ingreso filial", "cuota_ingreso_filial", 50.0, ""),
                                              ("Cuota Lima 2027", "cuota_anual", 780.0, "2027"),
                                              ("Cuota provincia 2027", "cuota_provincia", 350.0, "2027")):
            self.prod[tipo] = str(db.productos.insert_one(
                {"nombre": nombre, "tipo": tipo, "precio": precio, "periodo": periodo, "activo": True,
                 "tipo_afectacion": "20"}).inserted_id)
        self.conv = str(db.convocatorias.insert_one({"nombre": "Convocatoria", "anio": "2026", "periodo_cuota": "2027",
                                                         "fecha_ingreso": "2026-12-31"}).inserted_id)
        self.pos = self.postulante("Ana", "PRUEBA", "provincia")
        p = mock.patch.object(auth, "acceso", lambda email: ADMIN if email else None)
        p.start()
        self.addCleanup(p.stop)
        self.c = TestClient(appmod.app, base_url="https://testserver", headers={"origin": "https://testserver"})
        datos = base64.b64encode(json.dumps({"user_email": ADMIN["email"], "user_role": "admin"}).encode())
        self.c.cookies.set("session", itsdangerous.TimestampSigner(str(appmod.SECRET_KEY)).sign(datos).decode())

    def postulante(self, nombre, apellido, sede, etapa="aprobado"):
        pub = db.publico.insert_one({"nombre": nombre, "apellido": apellido, "email": f"{nombre.lower()}@ejemplo.test",
                                     "dni": f"{10000000 + db.publico.count_documents({})}",
                                     "ciudad": "Piura"}).inserted_id
        return str(db.postulantes.insert_one({"prospecto_id": str(pub), "etapa": etapa, "sede": sede,
                                              "convocatoria_id": self.conv, "historial": []}).inserted_id)

    def linea(self, tipo, pos=None):
        p = db.productos.find_one({"_id": ObjectId(self.prod[tipo])})
        return {"member_id": "", "producto_id": self.prod[tipo], "producto_nombre": p["nombre"], "monto": p["precio"],
                "postulante_id": pos or self.pos}

    def registrar(self, lineas, numero="E001-10", **extra):
        return self.c.post("/comprobantes/add", json={
            "tipo": "boleta", "numero": numero, "origen_emision": "sol" if numero else "plataforma",
            "fecha_emision": "2026-12-20", "fecha_pago": "2026-12-20", "medio_pago": "Transferencia bancaria",
            "monto_total": sum(x["monto"] for x in lineas), "items": lineas,
            "destinatario_nombre": "Ana PRUEBA", "destinatario_dni": "12345678", **extra})

    def pagos(self):
        return pdb.pagos_de_ingreso([db.postulantes.find_one({"_id": ObjectId(self.pos)})])[self.pos]

    def alta(self, **k):
        return pdb.alta_postulante_como_socio(self.pos, None, "prueba", **k)

    def pago_anual(self, mid):
        return [(p["periodo"], p["estado"], p.get("comprobante_id")) for p in db.payments.find({"member_id": mid})]

    def test_fecha_de_ingreso(self):
        fecha = lambda mid: str(db.members.find_one({"member_id": mid})["fecha_ingreso"])[:10]
        self.assertEqual(fecha(self.alta(sin_pago=True)), "2026-12-31")                     # la de su convocatoria
        self.pos = self.postulante("Beto", "OTRO", "lima")
        self.assertEqual(self.c.get(f"/postulantes/{self.pos}").text.count('value="2026-12-31"'), 1)
        self.assertEqual(fecha(self.alta(sin_pago=True, fecha_ingreso="2026-12-30")), "2026-12-30")   # la elegida
        db.convocatorias.update_one({}, {"$unset": {"fecha_ingreso": ""}})
        self.pos = self.postulante("Caro", "SIN", "lima")
        with self.assertRaises(ValueError):
            self.alta(sin_pago=True)
        r = self.c.post("/postulantes/convocatorias/guardar", data={
            "id": self.conv, "nombre": "Convocatoria", "anio": "2026", "periodo_cuota": "2027", "fecha_ingreso": "2026-12-31",
            "h_tipo": "recepcion", "h_nombre": "", "h_desde": "2026-11-05", "h_hasta": "", "h_nota": ""}, follow_redirects=False)
        self.assertIn("ok=", r.headers["location"])
        self.assertIn('value="2026-12-31"', self.c.get("/postulantes/convocatorias").text)
        self.assertEqual(self.c.get("/postulantes?etapa=aprobado").status_code, 200)
        self.assertEqual(fecha(self.alta(sin_pago=True)), "2026-12-31")

    def test_detalle_por_categoria(self):
        d = ordenes.detalle_ingreso(db.postulantes.find_one({"_id": ObjectId(self.pos)}))
        self.assertEqual((d["categoria"], d["total"], d["periodo"]), ("filial", 400.0, "2027"))
        db.postulantes.update_one({}, {"$set": {"sede": "lima"}})
        self.assertEqual(ordenes.detalle_ingreso(db.postulantes.find_one({}))["total"], 1560.0)

    def test_comprobante_con_los_dos_pagos_y_alta(self):
        db.publico.update_one({}, {"$unset": {"dni": ""}})       # su ficha no lo tenía: llega con el comprobante
        r = self.registrar([self.linea("cuota_ingreso_filial"), self.linea("cuota_provincia")])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual({k: self.pagos()[k]["estado"] for k in ("ingreso", "anual")}, {"ingreso": "emitido", "anual": "emitido"})
        self.assertEqual(db.payments.count_documents({}), 0)          # aún no es socio: Cobranzas no se toca
        self.assertEqual(db.publico.find_one({})["dni"], "12345678")
        otra = self.registrar([self.linea("cuota_provincia")], numero="E001-11")
        self.assertEqual(otra.status_code, 409)                       # no se cobra dos veces
        mid = self.alta()
        socio = db.members.find_one({"member_id": mid})
        self.assertEqual((socio["tipo_socio"], socio["cuota_desde"], socio["dni"]), ("filial", "2027", "12345678"))
        comp = db.comprobantes.find_one({})
        self.assertEqual(self.pago_anual(mid), [("2027", "pagado", str(comp["_id"]))])
        self.assertEqual([bool(i.get("payment_id")) for i in comp["items"]], [False, True])   # el ingreso no salda cuotas
        self.assertEqual({i["member_id"] for i in comp["items"]}, {mid})
        with self.assertRaises(ValueError):
            self.alta()

    def test_solo_la_cuota_de_ingreso(self):
        with self.assertRaises(ValueError):                           # sin pago no hay alta
            self.alta()
        self.registrar([self.linea("cuota_ingreso_filial")])
        d = ordenes.detalle_ingreso(db.postulantes.find_one({}))
        self.assertEqual(([i["concepto"] for i in d["por_pagar"]], d["total_por_pagar"]), (["anual"], 350.0))
        with self.assertRaises(ValueError):                           # falta la anual: solo si el equipo lo decide
            self.alta()
        mid = self.alta(sin_pago=True)
        self.assertEqual(self.pago_anual(mid), [("2027", "debe", None)])
        # La cuota llega después: se registra igual y marca su pago
        r = self.registrar([self.linea("cuota_provincia")], numero="E001-11")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.pago_anual(mid)[0][1], "pagado")

    def test_alta_sin_pago_decidida_por_el_equipo(self):
        mid = self.alta(sin_pago=True)
        self.assertEqual(self.pago_anual(mid)[0][1], "debe")
        self.assertIn("sin completar: su cuota", db.postulantes.find_one({})["historial"][-1]["detalle"])

    def test_borrador_no_marca_pagada_la_cuota(self):
        self.registrar([self.linea("cuota_ingreso_filial"), self.linea("cuota_provincia")], numero="")
        self.assertEqual(self.pagos()["anual"]["estado"], "borrador")
        with self.assertRaises(ValueError):                           # primero se emite
            self.alta()
        mid = self.alta(sin_pago=True)
        self.assertEqual(self.pago_anual(mid)[0][1], "debe")
        self.assertTrue(db.comprobantes.find_one({})["items"][1]["payment_id"])   # al emitirse marcará su pago

    def test_anulado_deja_de_contar(self):
        self.registrar([self.linea("cuota_ingreso_filial")])
        db.comprobantes.update_one({}, {"$set": {"estado": "anulado"}})
        self.assertIsNone(self.pagos()["ingreso"])

    def test_empresa_paga_al_credito_por_dos(self):
        beto = self.postulante("Beto", "EJEMPLO", "provincia")
        emp = str(db.companies.insert_one({"nombre": "Empresa", "ruc": "20100070970", "activo": True}).inserted_id)
        r = self.registrar([self.linea("cuota_ingreso_filial"), self.linea("cuota_provincia"),
                            self.linea("cuota_ingreso_filial", beto), self.linea("cuota_provincia", beto)],
                           tipo="factura", empresa="Empresa", empresa_id=emp, empresa_ruc="20100070970",
                           destinatario_nombre="", destinatario_dni="", fecha_pago="", medio_pago="",
                           es_credito=True, cuotas_credito=[{"numero": 1, "monto": 800.0, "fecha_venc": "2027-01-20"}])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.pagos()["anual"]["estado"], "credito")
        mid = self.alta()
        self.assertEqual(self.pago_anual(mid)[0][1], "debe")
        self.assertTrue(pdb.pagos_a_cargo_de_empresa())
        self.assertEqual(db.comprobantes.find_one({})["items"][2]["member_id"], "")   # a la otra persona no la toca

    def test_validaciones(self):
        self.assertEqual(self.registrar([self.linea("cuota_ingreso")]).status_code, 409)    # producto de otra categoría
        db.postulantes.update_one({}, {"$set": {"etapa": "evaluacion"}})
        self.assertEqual(self.registrar([self.linea("cuota_ingreso_filial")]).status_code, 409)
        self.assertEqual(db.comprobantes.count_documents({}), 0)

    def test_editar_un_borrador_conserva_de_quien_es(self):
        cid = self.registrar([self.linea("cuota_ingreso_filial")], numero="").json()["id"]
        linea = {k: v for k, v in self.linea("cuota_ingreso_filial").items() if k != "postulante_id"}
        r = self.c.post(f"/comprobantes/{cid}/update", json={"tipo": "boleta", "numero": "", "fecha_emision": "2026-12-21",
                                                             "monto_total": 50.0, "items": [linea]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.pagos()["ingreso"]["comprobante_id"], cid)

    def test_vincular_uno_ya_registrado(self):
        linea = self.linea("cuota_ingreso_filial")
        linea.pop("postulante_id")
        cid = self.registrar([linea]).json()["id"]
        self.assertIsNone(self.pagos()["ingreso"])
        self.assertIn("Es el suyo", self.c.get(f"/postulantes/{self.pos}").text)
        self.c.post(f"/postulantes/{self.pos}/vincular-comprobante", data={"comprobante_id": cid})
        self.assertEqual(self.pagos()["ingreso"]["comprobante_id"], cid)

    def test_web_cobra_solo_lo_que_falta(self):
        persona = {"id": "1", "email": "ana@ejemplo.test", "nombre_completo": "Ana PRUEBA"}
        self.registrar([self.linea("cuota_ingreso_filial")])
        with mock.patch.object(ordenes, "postulacion_aprobada", lambda p: db.postulantes.find_one({"_id": ObjectId(self.pos)})):
            o, _ = ordenes.pagar_ingreso(persona)
            self.assertEqual((o["monto"], [i["concepto"] for i in o["items"]]), (350.0, ["anual"]))
            self.registrar([self.linea("cuota_provincia")], numero="E001-11")
            self.assertEqual(db.web_ordenes.find_one({"_id": ObjectId(str(o["_id"]))})["estado"], "anulada")
            with self.assertRaises(ordenes.Invalido):
                ordenes.pagar_ingreso(persona)

    def test_editar_datos_y_dni_en_la_boleta(self):
        from webapp import consulta_documento
        gente = {"00000011": ("ANA MARÍA", "PRUEBA FICTICIA"), "00000012": ("BETO", "OTRO DISTINTO")}
        def oficial(dni):
            n, a = gente[dni]
            return {"nombres": n, "apellidos": a, "nombre": f"{a} {n}"}
        def guardar(**k):
            return self.c.post(f"/postulantes/{self.pos}/datos", json={"nombre": "Ana", "apellido": "Prueba", "ciudad": "Piura", **k})
        with mock.patch.object(consulta_documento, "persona_de_dni", oficial):
            self.assertIn("dni", guardar(dni="123").json()["errores"])
            self.assertIn("Beto", guardar(dni="00000012").json()["errores"]["dni"])
            self.assertIn("nombre", guardar(nombre="").json()["errores"])
            self.assertEqual(guardar(dni="00000011", celular="999").status_code, 200)
        pe = pdb.get_postulante(self.pos)["persona"]
        self.assertEqual((pe["dni"], pe["nombre"], pe["apellido"], pe["celular"]), ("00000011", "Ana María", "Prueba Ficticia", "999"))
        p = appmod._precarga_ingreso(self.pos)["personas"][0]
        self.assertEqual((p["dni"], p["nombre"]), ("00000011", p["nombre"]))
        self.assertIn("Ana María", p["nombre"])
        db.members.insert_one({"member_id": "IPIDET-9001", "dni": "00000013"})
        self.assertIn("IPIDET-9001", guardar(dni="00000013").json()["errores"]["dni"])

    def test_entra_con_cualquiera_de_sus_correos(self):
        """Como un asociado: una cuenta por correo, el mismo DNI, la misma deuda y un solo pago."""
        from webapp import consulta_documento
        from webapp.sitio import cuentas
        db.config.insert_one({"_id": "sitio_config", "publicada": True})
        pdb.agregar_correo_alterno(self.pos, "ana.trabajo@ejemplo.test", "equipo")
        of = {"nombres": "ANA", "apellidos": "PRUEBA", "nombre": "PRUEBA ANA"}
        webs = {}
        with mock.patch.object(consulta_documento, "persona_de_dni", lambda d: of):
            for e in ("ana@ejemplo.test", "ana.trabajo@ejemplo.test", "extrana@ejemplo.test"):
                cid = db.web_cuentas.insert_one({"email": e, "nombre": "", "apellido": "", "perfil_completo": False}).inserted_id
                webs[e] = TestClient(appmod.app, cookies={"ipidet_web": cuentas.abrir_sesion(cid)})
                r = webs[e].post("/web/api/perfil", json={"tipo_documento": "dni", "numero_documento": "00000011", "acepta": True})
                self.assertEqual(r.status_code, 400 if e.startswith("extrana") else 200, e)
        uno, dos, extrana = webs.values()
        for w in (uno, dos):
            self.assertIn("Pagar todo", w.get("/web/cuenta").text)
        self.assertEqual(db.publico.count_documents({}), 1)
        ir = uno.post("/web/api/ingreso/pagar", json={}).json()["ir"]
        self.assertEqual(dos.post("/web/api/ingreso/pagar", json={}).json()["ir"], ir)     # la misma, no otra
        self.assertEqual(dos.get(ir).status_code, 200)
        self.assertNotEqual(extrana.get(ir, follow_redirects=False).status_code, 200)
        self.assertEqual(db.web_ordenes.count_documents({}), 1)

    def test_dos_comprobantes_y_alta(self):
        """Ordinario: ingreso y cuota anual valen lo mismo, cada uno con su comprobante, y recién el alta."""
        self.pos = self.postulante("Beto", "ORDINARIO", "lima")
        def lineas(pago):
            import re
            t = self.c.get(f"/comprobantes?nuevo=1&postulante={self.pos}&pago={pago}").text
            pre = json.loads(re.search(r'id="editor-ingreso"[^>]*>(.*?)</script>', t, re.S).group(1))
            return [x["producto_id"] for p in pre["personas"] for x in p["lineas"]], pre["avisos"]
        self.assertEqual(lineas("ingreso")[0], [self.prod["cuota_ingreso"]])
        self.registrar([self.linea("cuota_ingreso")], numero="")
        self.assertEqual(pdb.falta_para_alta(self.pagos())[0], "emitir el comprobante de su cuota de ingreso")
        r = self.registrar([self.linea("cuota_anual")], numero="E001-20")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(pdb.borradores_ya_emitidos(), [])            # mismo monto y persona, pero es otro pago
        db.comprobantes.update_one({"estado": "pre_registrado"}, {"$set": {"estado": "emitido", "numero": "B001-1"}})
        self.assertEqual(pdb.falta_para_alta(self.pagos()), [])
        self.assertEqual(lineas("anual")[0], [])
        mid = self.alta()
        anual = db.comprobantes.find_one({"numero": "E001-20"})
        self.assertEqual(self.pago_anual(mid), [("2027", "pagado", str(anual["_id"]))])
        self.assertTrue(all(c["socios"] == [mid] for c in db.comprobantes.find({})))

    def test_web_paga_en_dos_partes(self):
        persona = {"id": "1", "email": "ana@ejemplo.test", "nombre_completo": "Ana PRUEBA"}
        with mock.patch.object(ordenes, "postulacion_aprobada", lambda p: db.postulantes.find_one({"_id": ObjectId(self.pos)})):
            todo, _ = ordenes.pagar_ingreso(persona)
            self.assertEqual(todo["monto"], 400.0)
            o, _ = ordenes.pagar_ingreso(persona, "ingreso")          # cambia de idea: la anterior se anula
            self.assertEqual((o["monto"], db.web_ordenes.find_one({"_id": ObjectId(todo["_id"])})["estado"]), (50.0, "anulada"))
            self.assertEqual(ordenes.pagar_ingreso(persona, "ingreso")[0]["_id"], o["_id"])
            ordenes.confirmar(o["_id"], "prueba", fecha_pago="2026-12-20", medio="Niubiz")
            with self.assertRaises(ordenes.Invalido):
                ordenes.pagar_ingreso(persona, "ingreso")
            o2, _ = ordenes.pagar_ingreso(persona)
            self.assertEqual((o2["monto"], [i["concepto"] for i in o2["items"]]), (350.0, ["anual"]))
            ordenes.confirmar(o2["_id"], "prueba", fecha_pago="2026-12-28", medio="Transferencia bancaria")
            with self.assertRaises(ordenes.Invalido):
                ordenes.pagar_ingreso(persona)
        self.assertEqual(db.comprobantes.count_documents({"estado": "pre_registrado"}), 2)      # un borrador por pago
        self.assertEqual(db.postulantes.find_one({"_id": ObjectId(self.pos)})["pago_ingreso"]["monto"], 400.0)
        self.assertEqual({k: self.pagos()[k]["fecha_pago"] for k in ("ingreso", "anual")},
                         {"ingreso": "2026-12-20", "anual": "2026-12-28"})
        db.comprobantes.update_many({}, {"$set": {"estado": "emitido"}})
        mid = self.alta()
        p = db.payments.find_one({"member_id": mid})
        self.assertEqual((p["estado"], p["fecha_pago"], p["medio_pago"]), ("pagado", "2026-12-28", "Transferencia bancaria"))

    def test_correo_del_comprobante_va_al_postulante(self):
        cid = self.registrar([self.linea("cuota_ingreso_filial")]).json()["id"]
        self.assertEqual(pdb.get_comprobante_email_info(cid)["para_sugeridos"], ["ana@ejemplo.test"])
        enviados = []

        async def falso(**k):
            enviados.append(k)
        with mock.patch.object(appmod.mailer, "send_email", falso):
            for ruta, cuerpo in ((f"/comprobantes/{cid}/enviar-sunat-docs", {"pdf": True, "xml": False}),
                                 (f"/comprobantes/{cid}/enviar-email", {"to": ["ana@ejemplo.test"], "pdf": True, "xml": False})):
                r = self.c.post(ruta, json=cuerpo)
                self.assertEqual(r.status_code, 200, (ruta, r.text))
                self.assertTrue(r.json()["ok"], (ruta, r.text))
        self.assertEqual(len(enviados), 2)
        self.assertIn("Ana PRUEBA", enviados[0]["html_body"])

    def test_nombre_del_dni_en_la_boleta_y_en_el_padron(self):
        from webapp import consulta_documento as cd
        of = {"nombres": "ANA MARIA", "apellidos": "PRUEBA FICTICIA", "nombre": "PRUEBA FICTICIA ANA MARIA"}
        otra = {"nombres": "BETO", "apellidos": "DISTINTO LEJANO", "nombre": "DISTINTO LEJANO BETO"}
        enviados, de_quien = [], [otra]

        def emitir(comp, socio):
            enviados.append(comp["destinatario_nombre"])
            return {"ok": True, "accepted": True, "cdr_code": "0"}
        with mock.patch.object(cd, "persona_de_dni", lambda dni: de_quien[0]), \
                mock.patch("webapp.sunat_client.check_configured", return_value=True), \
                mock.patch("webapp.sunat_client.emitir_boleta", side_effect=emitir):
            cid = self.registrar([self.linea("cuota_ingreso_filial")], numero="").json()["id"]
            pre = self.c.get(f"/api/sunat/preflight/{cid}").json()
            self.assertFalse(pre["puede_emitir"])                    # el DNI es de otra persona: no sale
            self.assertFalse(self.c.post(f"/comprobantes/{cid}/sunat/emitir").json()["ok"])
            self.assertEqual(enviados, [])
            de_quien[0] = of                                         # la misma persona: sale con el nombre de su DNI
            pre = self.c.get(f"/api/sunat/preflight/{cid}").json()
            self.assertFalse(any("DNI" in e for e in pre["errores"]), pre["errores"])
            self.assertTrue(any(of["nombre"] in a for a in pre["advertencias"]))
            self.assertEqual(self.c.get(f"/comprobantes/{cid}/pdf?previa=1").status_code, 200)
            self.assertNotEqual(db.comprobantes.find_one({})["destinatario_nombre"], of["nombre"])   # ver no guarda
            r = self.c.post(f"/comprobantes/{cid}/sunat/emitir").json()
            self.assertTrue(r["ok"], r)
            self.assertEqual((enviados, db.comprobantes.find_one({})["destinatario_nombre"]), ([of["nombre"]], of["nombre"]))
            self.c.post(f"/postulantes/{self.pos}/alta", data={"sin_pago": "1"})
        socio = db.members.find_one({})
        self.assertEqual((socio["apellidos"].upper(), socio["nombres"]), ("PRUEBA FICTICIA", "Ana Maria"))

    def test_nota_de_credito_permite_registrar_de_nuevo(self):
        cid = self.registrar([self.linea("cuota_ingreso_filial")]).json()["id"]
        pdb.registrar_nota_credito(cid, "E001-90", "2026-12-25", "01", "Error en el nombre", 50.0, None, "reemplazo")
        self.assertIsNone(self.pagos()["ingreso"])
        self.assertEqual(self.registrar([self.linea("cuota_ingreso_filial")], numero="E001-12").status_code, 200)

    def test_alta_sin_documento_lo_pide(self):
        db.publico.update_one({}, {"$unset": {"dni": ""}})
        self.assertIn('name="dni" required', self.c.get(f"/postulantes/{self.pos}").text)
        self.c.post(f"/postulantes/{self.pos}/alta", data={"sin_pago": "1"})
        self.assertEqual(db.members.count_documents({}), 0)
        self.c.post(f"/postulantes/{self.pos}/alta", data={"sin_pago": "1", "dni": "00000031"})
        self.assertEqual(db.members.find_one({})["dni"], "00000031")

    def test_nuevo_socio_en_el_panel(self):
        datos = {"apellidos": "PRUEBA", "nombres": "Carla", "ubicacion": "Lima", "categoria": "ordinario", "cuota_desde": "2027"}
        self.assertIn("error=", self.c.post("/members/nuevo", data=datos, follow_redirects=False).headers["location"])
        r = self.c.post("/members/nuevo", data={**datos, "dni": "00000032"}, follow_redirects=False)
        self.assertIn("/members/IPIDET-", r.headers["location"])

    def test_pantallas(self):
        t = self.c.get(f"/postulantes/{self.pos}").text
        self.assertIn("Espera su pago de", t)
        self.assertIn(f"/comprobantes?nuevo=1&postulante={self.pos}", t.replace("&amp;", "&"))
        t = self.c.get(f"/comprobantes?nuevo=1&postulante={self.pos}").text
        self.assertIn('"categoria": "filial"', t)
        self.registrar([self.linea("cuota_ingreso_filial")])
        t = self.c.get(f"/postulantes/{self.pos}").text
        self.assertIn("&pago=anual", t.replace("&amp;", "&"))
        self.assertNotIn("Dar de alta como socio", t)
        self.assertIn("Pago en curso", self.c.get("/postulantes").text)
        self.registrar([self.linea("cuota_provincia")], numero="E001-11")
        self.assertIn("Dar de alta como socio", self.c.get(f"/postulantes/{self.pos}").text)
        self.assertIn("Listos para dar de alta", self.c.get("/postulantes").text)
        for et in ("consulta", "documentos", "evaluacion", "socio", "desistio"):
            db.postulantes.update_one({}, {"$set": {"etapa": et}})
            self.assertEqual(self.c.get(f"/postulantes/{self.pos}").status_code, 200, et)
            for u in ("/postulantes", "/postulantes?etapa=todas", "/postulantes?accion=entrevista", "/postulantes/export"):
                self.assertEqual(self.c.get(u).status_code, 200, (et, u))

    def test_resumen_y_que_toca_hoy(self):
        """Arriba de Postulantes: cuánto se cobró a los admitidos, y cada aviso abre justo a las personas que cuenta."""
        db.convocatorias.update_one({}, {"$set": {"hitos": [
            {"tipo": "recepcion", "nombre": "Recepción", "desde": "2025-01-01", "hasta": "2025-01-31"},
            {"tipo": "asamblea", "nombre": "Asamblea", "desde": "2025-02-10", "hasta": ""}]}})
        self.registrar([self.linea("cuota_ingreso_filial")])                 # Ana, filial: pagó 50 de 400
        beto = self.postulante("Beto", "EJEMPLO", "lima")                    # ordinario: debe 1560
        db.publico.update_one({"nombre": "Beto"}, {"$set": {"dni": ""}})
        carla = self.postulante("Carla", "EJEMPLO", "lima", "consulta")
        docs = pdb.get_postulantes(etapa="todas")[0]
        r = appmod._resumen_admision(appmod._convocatorias.por_id(self.conv), docs)
        self.assertEqual((r["admitidos"], r["socios"], r["parte"], r["sin_pago"]), (2, 0, 1, 1))
        self.assertEqual((r["cobrado"], r["esperado"]), (50.0, 1960.0))
        self.assertEqual([d["_id"] for d in docs if "sin_dni" in d["acciones"]], [beto])
        avisos = appmod._convocatorias.resumen()["alertas"]
        enlace = next(a["enlace"] for a in avisos if "no llegaron a postular" in a["texto"])
        t = self.c.get(enlace).text
        self.assertIn(f'href="/postulantes/{carla}"', t)
        self.assertNotIn(f'href="/postulantes/{beto}"', t)                   # los aprobados no son «sin completar»
        self.assertTrue(any(a.get("clave") == "crear" for a in avisos))      # ninguna recibe postulaciones
        otra = str(db.convocatorias.insert_one({"nombre": "Convocatoria siguiente", "anio": "2099", "hitos": [
            {"tipo": "recepcion", "nombre": "Recepción", "desde": "2099-01-01", "hasta": "2099-01-31"}]}).inserted_id)
        self.assertFalse(any(a.get("clave") == "crear" for a in appmod._convocatorias.resumen()["alertas"]))
        self.assertEqual(self.c.post("/postulantes/etapa", json={"ids": [carla], "convocatoria_id": otra}).json()["hechos"], 1)
        c = db.postulantes.find_one({"_id": ObjectId(carla)})
        self.assertEqual((c["convocatoria_id"], c["etapa"]), (otra, "consulta"))
        self.assertEqual(self.c.post("/postulantes/etapa", json={"ids": [carla], "convocatoria_id": "x"}).status_code, 400)

    def test_varios_a_la_vez(self):
        db.postulantes.update_one({}, {"$set": {"etapa": "evaluacion"}})
        otro = self.postulante("Beto", "EJEMPLO", "lima", "evaluacion")
        r = self.c.post("/postulantes/etapa", json={"ids": [self.pos, otro], "etapa": "aprobado"})
        self.assertEqual(r.json()["hechos"], 2)
        self.assertEqual(self.c.post("/postulantes/etapa", json={"ids": [otro], "etapa": "socio"}).status_code, 400)
        self.assertEqual(self.c.post("/postulantes/etapa", json={"ids": [otro], "etapa": "rechazado"}).status_code, 400)

    def test_productos_de_ingreso_llevan_codigo_en_la_linea(self):
        from webapp import db as pdb
        db.productos.update_many({}, {"$set": {"codigo_sunat": None}})
        db.productos.update_one({"tipo": "cuota_provincia"}, {"$set": {"codigo_sunat": "PROPIO"}})
        pdb._sync_productos_codigo_sunat()
        cod = {p["tipo"]: p for p in db.productos.find({})}
        self.assertEqual([cod[t]["codigo_sunat"] for t in ("cuota_ingreso", "cuota_ingreso_filial", "cuota_provincia")],
                         ["INGRESO", "INGRESO-F", "PROPIO"])     # lo que escribió el equipo no se pisa
        linea = pdb.completar_lineas([{"producto_id": str(cod["cuota_ingreso"]["_id"]), "monto": 780.0}])[0]
        self.assertEqual(linea["codigo_sunat"], "INGRESO")


if __name__ == "__main__":
    unittest.main()
