"""Egresos: el Excel lleva los mismos filtros que la lista, etiquetas (una por una o en lote) y vista de reembolsos."""
import base64
import io
import json
import re
import unittest

from tests import db, limpiar
import itsdangerous
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from webapp import app as panel
from webapp import egresos as eg

T = "Cargado en la plataforma"


class Egresos(unittest.TestCase):
    def setUp(self):
        limpiar()
        db.users.insert_one({"email": "admin@ejemplo.com", "role": "admin", "active": True, "permisos": []})
        panel.auth.invalidar_accesos()
        ck = itsdangerous.TimestampSigner(str(panel.SECRET_KEY)).sign(base64.b64encode(json.dumps(
            {"user_email": "admin@ejemplo.com", "user_role": "admin"}).encode())).decode()
        self.c = TestClient(panel.app, cookies={"session": ck}, follow_redirects=False, headers={"origin": "http://testserver"})
        prov = lambda n, t: str(db.proveedores.insert_one({"nombre": n, "tipo": t, "ruc": ""}).inserted_id)  # noqa: E731
        self.imprenta, self.ana, self.luis = prov("Imprenta Ejemplo", "empresa"), prov("Ana Pérez", "persona"), prov("Luis Ruiz", "persona")
        self.ids = {}
        for n, concepto, cat, estado, fdoc, fpago, provee, reemb, tags in (
                (1, "Volantes", "Eventos", "pagado", "2026-11-28", "2026-12-02", self.imprenta, "", [T]),
                (2, "Taxi al evento", "Eventos", "registrado", "2026-12-03", "", "", self.ana, []),
                (3, "Café", "Otros", "registrado", "2026-12-04", "", "", self.ana, [T]),
                (4, "Útiles", "Otros", "pagado", "2026-11-05", "", self.imprenta, self.luis, []),
                (5, "Error", "Otros", "anulado", "2026-12-05", "", "", self.ana, [])):
            self.ids[n] = str(db.egresos.insert_one({
                "numero": n, "concepto": concepto, "categoria": cat, "estado": estado, "fecha_documento": fdoc, "fecha_pago": fpago, "monto": 10.0 * n,
                "retencion": 0, "moneda": "PEN", "proveedor_id": provee, "reembolsar_a_id": reemb, "observaciones": ["x"] if n == 4 else [],
                "archivos": [], **({"etiquetas": tags} if tags else {})}).inserted_id)

    def _lista(self, **q):
        html = self.c.get("/egresos", params=q).text
        return {int(n) for n in re.findall(r'aria-label="Elegir egreso (\d+)"', html)}

    def _excel(self, ruta="/egresos/exportar/excel", **q):
        r = self.c.get(ruta, params=q)
        self.assertEqual(r.status_code, 200)
        return load_workbook(io.BytesIO(r.content)).active

    def test_excel_igual_a_la_lista(self):
        casos = [({}, {1, 2, 3, 4}), ({"vista": "pagados"}, {1, 4}), ({"vista": "por_pagar"}, {2, 3}), ({"vista": "revisar"}, {4}),
                 ({"mes": "2026-12"}, {1, 2, 3}), ({"mes": "2026-11"}, {4}), ({"categoria": "Otros"}, {3, 4}), ({"proveedor": self.imprenta}, {1, 4}),
                 ({"proveedor": self.ana}, {2, 3}), ({"buscar": "imprenta"}, {1, 4}), ({"etiqueta": T}, {1, 3}), ({"etiqueta": "sin:" + T}, {2, 4}),
                 ({"vista": "por_pagar", "mes": "2026-12", "categoria": "Otros", "proveedor": self.ana, "buscar": "caf", "etiqueta": T}, {3})]
        for q, esperado in casos:
            with self.subTest(q):
                ws = self._excel(**q)
                self.assertEqual(self._lista(**q), esperado)
                self.assertEqual({c.value for c in ws["A"][4:] if isinstance(c.value, int)}, esperado)
        self.assertIn(T, ws["A2"].value)   # dice con qué filtros se descargó
        self.assertIn("Imprenta", self._excel(proveedor=self.imprenta)["A2"].value)

    def test_el_boton_del_excel_envia_el_formulario_de_filtros(self):
        html = self.c.get("/egresos").text
        self.assertRegex(html, r'form="filtros-egresos" formaction="/egresos/exportar/excel"')
        formulario = re.search(r'<form id="filtros-egresos".*?</form>', html, re.S).group(0)
        for campo in eg.filtros_lista():
            self.assertIn(f'name="{campo}"', formulario)

    def test_etiquetar_uno_y_varios(self):
        r = self.c.post("/egresos/etiquetar", data={"id": self.ids[2], "etiqueta": T, "poner": "1"}, headers={"accept": "application/json"})
        self.assertEqual(r.json()["n"], 1)
        r = self.c.post("/egresos/etiquetar", data={"id": list(self.ids.values()), "etiqueta": T, "poner": "1", "volver": "/egresos?mes=2026-12"})
        self.assertTrue(r.headers["location"].startswith("/egresos?mes=2026-12&ok="))
        docs = {e["numero"]: e for e in db.egresos.find()}
        self.assertEqual({n for n, e in docs.items() if e.get("etiquetas") == [T]}, {1, 2, 3, 4})   # sin repetir; el anulado no
        self.assertEqual(len(docs[2]["historial"]), 1)
        self.assertEqual(docs[4]["estado"], "pagado")
        self.c.post("/egresos/etiquetar", data={"id": [self.ids[1], self.ids[2]], "etiqueta": T, "poner": "0"})
        self.assertEqual(self._lista(etiqueta="sin:" + T), {1, 2})
        r = self.c.post("/egresos/etiquetar", data={"id": self.ids[1], "etiqueta": "Inventada", "poner": "1"}, headers={"accept": "application/json"})
        self.assertEqual(r.status_code, 400)

    def test_guardar_la_ficha_no_borra_la_etiqueta(self):
        r = self.c.post("/egresos/guardar", headers={"accept": "application/json"}, data={
            "id": self.ids[3], "concepto": "Café", "fecha_documento": "2026-12-04", "monto": "30", "moneda": "PEN", "reembolsar_a_id": self.ana})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(db.egresos.find_one({"numero": 3})["etiquetas"], [T])
        self.assertEqual(self.c.get("/egresos/" + self.ids[3]).status_code, 200)
        self.assertEqual(eg._datos_form(db.egresos.find_one({"numero": 3}))["numero"], 3)   # para el nombre del archivo

    def test_reembolsos(self):
        d = eg.reembolsos()
        self.assertEqual([(g["tipo"], g["persona"]["nombre"], g["total"]) for g in d["grupos"]],
                         [("pendiente", "Ana Pérez", 50.0), ("sin_operacion", "Luis Ruiz", 40.0)])
        # Se registra la transferencia desde esta vista y se vuelve a ella
        r = self.c.post("/egresos/pagar", data={"id": [self.ids[2], self.ids[3]], "fecha_pago": "2026-12-10", "operacion": "0123456", "medio_pago": "Transferencia",
                                                "volver": "/egresos/reembolsos?persona=" + self.ana})
        self.assertTrue(r.headers["location"].startswith("/egresos/reembolsos?persona=" + self.ana + "&ok="), r.headers["location"])
        d = eg.reembolsos()
        self.assertEqual(d["totales"], {"pendiente": 0, "hecho": 50.0, "sin_operacion": 40.0})
        hecho = next(g for g in d["grupos"] if g["tipo"] == "hecho")
        self.assertEqual((hecho["fecha"], hecho["pago"]["operacion"], len(hecho["egresos"])), ("2026-12-10", "0123456", 2))
        n = lambda **q: sorted(e["numero"] for g in eg.reembolsos(**q)["grupos"] for e in g["egresos"])  # noqa: E731
        for q, esperado in (({"mes": "2026-12"}, [2, 3]), ({"mes": "2026-11"}, [4]), ({"persona": self.luis}, [4]), ({"estado": "hecho"}, [2, 3]),
                            ({"buscar": "cafe"}, [2, 3]), ({"buscar": "0123456"}, [2, 3]), ({"buscar": "luis"}, [4]), ({"buscar": "nada"}, [])):
            with self.subTest(q):
                self.assertEqual(n(**q), esperado)
                self.assertEqual(self.c.get("/egresos/reembolsos", params=q).status_code, 200)
                ws = self._excel("/egresos/reembolsos/excel", **q)
                self.assertEqual(sorted(c.value for c in ws["G"][4:] if isinstance(c.value, int)), esperado)


if __name__ == "__main__":
    unittest.main()
