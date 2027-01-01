"""Comprobantes y Cobranzas conectados: el comprobante dice siempre de quién es el pago (también si aún no es socio),
Cobranzas muestra a quien recién ingresa y el pago toma del comprobante su fecha y su método. Todo por llaves."""
import io
import unittest

import openpyxl
from bson import ObjectId

from tests import db
from tests import test_cuota_ingreso as _t

from webapp import comprobantes_excel, mailer  # noqa: E402
from webapp import db as pdb  # noqa: E402
from webapp.pdf_builder import build_comprobante_pdf  # noqa: E402


class CobranzaYComprobantes(unittest.TestCase):
    postulante, linea, registrar, alta = (
        _t.PagoDeIngreso.postulante, _t.PagoDeIngreso.linea, _t.PagoDeIngreso.registrar, _t.PagoDeIngreso.alta)

    def setUp(self):
        _t.PagoDeIngreso.setUp(self)
        self.anual26 = str(db.productos.insert_one({"nombre": "Cuota Lima 2026", "tipo": "cuota_anual", "precio": 780.0,
                                                    "periodo": "2026", "activo": True, "tipo_afectacion": "20"}).inserted_id)
        db.config.insert_one({"_id": "periodo_actual", "valor": "2026"})
        from config import catalogos
        catalogos.invalidar()

    def socio(self, mid, **pago):
        db.members.insert_one({"member_id": mid, "apellidos": f"SOCIO{mid[-1]}", "nombres": "Eva", "estado": "activo",
                               "emails": [{"email": f"{mid.lower()}@ejemplo.test", "estado": "habilitado", "principal": True}]})
        return db.payments.insert_one({"member_id": mid, "periodo": "2026", "estado": "debe",
                                       "producto_id": self.anual26, **pago}).inserted_id

    def linea_socio(self, mid):
        return {"member_id": mid, "producto_id": self.anual26, "producto_nombre": "Cuota Lima 2026", "monto": 780.0}

    def correo(self, cid):
        info = pdb.get_comprobante_email_info(cid)
        comp = db.comprobantes.find_one({"_id": ObjectId(cid)})
        return info, mailer.tpl_comprobante_pago(comp, info["socios_info"]), mailer.asunto_comprobante(comp, info["socios_info"])

    def factura(self, lineas, numero="E001-90"):
        r = self.registrar(lineas, numero, tipo="factura", empresa="Empresa Ejemplo SAC", empresa_ruc="20100070970",
                           destinatario_nombre="", destinatario_dni="")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def test_factura_de_un_admitido_dice_de_quien_es(self):
        cid = self.factura([self.linea("cuota_ingreso_filial"), self.linea("cuota_provincia")])
        for momento in ("antes del alta", "después del alta"):
            info, html, asunto = self.correo(cid)
            with self.subTest(momento):
                self.assertIn("la cuota de ingreso y la cuota de asociado 2027 de <strong>Ana Prueba</strong>", html)
                self.assertNotIn("Estimados señores", html)
                self.assertEqual(html.count("Asociado: Ana Prueba"), 2)
                self.assertIn("Ingreso y cuota 2027 de Ana Prueba", asunto)
            if momento == "antes del alta":
                self.assertEqual(info["para_sugeridos"], ["ana@ejemplo.test"])
                self.assertNotIn(" · </", html)       # sin un N.º de asociado vacío
                mid = self.alta()
        self.assertIn(f"Ana Prueba · {mid}", html)

    def test_factura_por_varios_mezcla_socios_y_admitidos(self):
        otro = self.postulante("Beto", "NUEVO", "provincia")
        self.socio("IPIDET-0001")
        cid = self.factura([self.linea("cuota_ingreso_filial"), self.linea("cuota_provincia"),
                            self.linea("cuota_provincia", otro), self.linea_socio("IPIDET-0001")])
        info, html, asunto = self.correo(cid)
        self.assertEqual(len(info["socios_info"]), 3)
        for quien in ("Ana Prueba", "Beto Nuevo", "Eva Socio1 · IPIDET-0001"):
            self.assertIn(f"Asociado: {quien}", html)
        self.assertIn("3 asociados", asunto)
        self.assertIn("pagó las cuotas detalladas abajo de ", html)    # no todos pagan ingreso
        self.assertTrue(build_comprobante_pdf(db.comprobantes.find_one({"_id": ObjectId(cid)}), info["socios_info"]))
        # Lista: todos con su nombre, y se encuentra buscando a cualquiera
        pagina = self.c.get("/comprobantes").text
        for quien in ("PRUEBA Ana", "NUEVO Beto", "SOCIO1 Eva"):
            self.assertIn(f'title="{quien}"', pagina)
        for q in ("Beto", "SOCIO1"):
            self.assertEqual(pdb.get_comprobantes_unified(search=q)[1], 1, q)
        hoja = comprobantes_excel._datos("2026-12")
        self.assertEqual(len(hoja["filas"][0]["doc"]["postulantes_info"]), 2)
        sel = self.c.get("/api/comprobantes/search?q=E001-90").json()["comprobantes"][0]
        self.assertEqual((sel["fecha_pago"], sel["medio_pago"], len(sel["socios_info"])), ("2026-12-20", "Transferencia bancaria", 3))

    def test_socio_nuevo_ya_pagado_aparece_en_cobranzas(self):
        self.socio("IPIDET-0001")
        self.assertNotIn("Primera cuota de los socios nuevos", self.c.get("/billing").text)
        self.registrar([self.linea("cuota_ingreso_filial"), self.linea("cuota_provincia")])
        mid = self.alta()
        filas, total = pdb.get_payments_grouped()
        self.assertEqual(total, 2)
        fila = next(f for f in filas if f["member_id"] == mid)
        self.assertEqual((fila["pagos"]["2026"], fila["pagos"]["2027"]["periodo"], fila["pagos"]["2027"]["estado"],
                          fila["pagos"]["2027"]["medio_pago"]), (None, "2027", "pagado", "Transferencia bancaria"))
        self.assertEqual([f["member_id"] for f in pdb.get_payments_grouped(estados={"2027": "pagado"})[0]], [mid])
        self.assertEqual([f["member_id"] for f in pdb.get_payments_grouped(estados={"2026": "debe"})[0]], ["IPIDET-0001"])
        self.assertEqual(pdb.get_conteos_cobranza()["2027"]["pagado"], 1)
        for q in ("", "?estado_2027=pagado", "?estado=pagado&periodo=2027", "?search=PRUEBA"):
            r = self.c.get("/billing" + q)
            self.assertEqual(r.status_code, 200)
            self.assertIn(mid, r.text)
        ws = openpyxl.load_workbook(io.BytesIO(self.c.get("/billing/export").content)).active
        cab = [c.value for c in ws[1]]
        self.assertIn("Pagado", [r[cab.index("Estado 2027")].value for r in ws.iter_rows(min_row=2)])

    def test_pago_ya_marcado_toma_fecha_y_metodo_del_comprobante(self):
        pid = self.socio("IPIDET-0001", estado="pagado")
        cid = self.registrar([self.linea_socio("IPIDET-0001")]).json()["id"]
        leer = lambda: (lambda p: (p["estado"], p["comprobante_id"], p["fecha_pago"], p["medio_pago"],
                                   p["fecha_emision_comprobante"]))(db.payments.find_one({"_id": pid}))
        self.assertEqual(leer(), ("pagado", cid, "2026-12-20", "Transferencia bancaria", "2026-12-20"))
        # Corregirlo en el comprobante llega al pago; guardar otra cosa no pisa lo que se corrigió en Cobranzas
        comp = db.comprobantes.find_one({"_id": ObjectId(cid)})
        cuerpo = {k: comp.get(k) for k in ("numero", "tipo", "fecha_emision", "fecha_pago", "monto_total", "items", "medio_pago")}
        r = self.c.post(f"/comprobantes/{cid}/update", json={**cuerpo, "medio_pago": "Niubiz"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(leer()[3], "Niubiz")
        db.payments.update_one({"_id": pid}, {"$set": {"medio_pago": "Yape"}})
        self.c.post(f"/comprobantes/{cid}/update", json={**cuerpo, "medio_pago": "Niubiz", "concepto": "nota"})
        self.assertEqual(leer()[3], "Yape")
        pdb.backfill_resync_comprobantes_with_payment_id()
        self.assertEqual(leer()[3], "Yape")

    def test_cuota_pagada_toma_el_metodo(self):
        frac = str(db.productos.insert_one({"nombre": "Fraccionamiento", "tipo": "fraccionamiento", "precio": 390.0, "periodo": "",
                                            "activo": True, "tipo_afectacion": "20"}).inserted_id)
        pid = self.socio("IPIDET-0001", estado="fraccionamiento", monto_objetivo=780, cuotas=[
            {"numero": 1, "monto": 390, "estado": "pagado", "fecha_pago": "2026-12-01"}, {"numero": 2, "monto": 390, "estado": "pendiente"}])
        d = self.c.get(f"/api/billing/find-payment?member_id=IPIDET-0001&producto_id={frac}").json()
        self.assertEqual((d["payment_id"], [c["numero"] for c in d["cuotas"]]), (None, [1, 2]))
        self.registrar([{"member_id": "IPIDET-0001", "producto_id": frac, "producto_nombre": "Fraccionamiento", "monto": 390.0,
                         "payment_id": str(pid), "tipo_pago": "cuota", "cuota_numero": 1}])
        c1 = db.payments.find_one({"_id": pid})["cuotas"][0]
        self.assertEqual((c1["fecha_pago"], c1["medio_pago"], c1["num_comprobante"]), ("2026-12-01", "Transferencia bancaria", "E001-10"))   # su fecha se respeta
        d = self.c.get(f"/api/billing/find-payment?member_id=IPIDET-0001&producto_id={frac}").json()
        self.assertEqual([c["numero"] for c in d["cuotas"]], [2])

    def test_editar_un_borrador_o_un_credito_no_marca_pagado(self):
        pid = self.socio("IPIDET-0001")
        cid = self.registrar([self.linea_socio("IPIDET-0001")], numero="").json()["id"]
        self.assertIn("Emitir su comprobante", self.c.get("/billing").text)   # el pago dice que falta emitirlo
        comp = db.comprobantes.find_one({"_id": ObjectId(cid)})
        cuerpo = {k: comp.get(k) for k in ("numero", "tipo", "fecha_emision", "monto_total", "items")}
        self.assertEqual(self.c.post(f"/comprobantes/{cid}/update", json={**cuerpo, "medio_pago": "Niubiz"}).status_code, 200)
        self.assertEqual(db.payments.find_one({"_id": pid})["estado"], "debe")
        self.assertEqual(db.comprobantes.find_one({"_id": ObjectId(cid)})["medio_pago"], "Niubiz")
        pid2 = self.socio("IPIDET-0002")
        credito = {"es_credito": True, "cuotas_credito": [{"monto": 780, "fecha_venc": "2027-01-30"}]}
        r = self.registrar([self.linea_socio("IPIDET-0002")], "E001-91", tipo="factura", empresa="Empresa Ejemplo SAC",
                           empresa_ruc="20100070970", destinatario_nombre="", destinatario_dni="", fecha_pago="", **credito)
        self.assertEqual(r.status_code, 200, r.text)
        comp = db.comprobantes.find_one({"_id": ObjectId(r.json()["id"])})
        cuerpo = {k: comp.get(k) for k in ("numero", "tipo", "fecha_emision", "monto_total", "items", "empresa")}
        e = self.c.post(f"/comprobantes/{comp['_id']}/update", json={**cuerpo, "concepto": "nota", **credito})
        self.assertEqual(e.status_code, 200, e.text)
        self.assertEqual(db.payments.find_one({"_id": pid2})["estado"], "debe")


if __name__ == "__main__":
    unittest.main()
