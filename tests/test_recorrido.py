"""Cobranzas, Fraccionamientos, la ficha y «Sin comprobante» leen el mismo recorrido de cada pago (pago → comprobante → banco)
y todos registran por el mismo lugar: el constructor de comprobantes, ya lleno."""
import unittest
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

from bson import ObjectId

from tests import db
from tests import test_por_facturar as _t

from config import catalogos  # noqa: E402
from webapp import fraccionamiento, por_facturar, recorrido  # noqa: E402

MID = _t.MID
DIA = lambda n: (date.today() + timedelta(days=n)).isoformat()


class Recorrido(unittest.TestCase):
    registrar, postulante = _t.PorFacturar.registrar, _t.PorFacturar.postulante
    pago, ver, emitir = _t.PorFacturar.pago, _t.PorFacturar.ver, _t.PorFacturar.emitir

    def setUp(self):
        _t.PorFacturar.setUp(self)

    def ficha(self, pid):
        catalogos.invalidar()
        r = self.c.get(f"/api/cobranza/pago/{pid}")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def lineas(self, url):
        """Lo que el constructor propone al abrir ese enlace."""
        catalogos.invalidar()
        q = parse_qs(urlsplit(url).query)
        return por_facturar.precarga(q["cobrar"][0], q.get("parte", [""])[0])

    def test_de_la_deuda_al_comprobante(self):
        pid = self.pago("2026")
        f = self.ficha(pid)
        self.assertEqual((f["saldo"], f["siguiente"]["texto"], f["siguiente"]["clase"]), (350.0, "Registrar el pago", "cobrar"))
        self.assertEqual([p["estado"] for p in f["pasos"]], ["falta"] * 3)
        pre = self.lineas(f["siguiente"]["url"])
        self.assertEqual((pre["personas"][0]["dni"], pre["empresa"], pre["avisos"]), ("12345678", None, []))
        borrador = self.emitir(pre["personas"][0]["lineas"][0], numero="").json()["id"]
        self.assertEqual(self.ficha(pid)["siguiente"]["url"], f"/comprobantes?emitir={borrador}")
        self.assertEqual(self.lineas(f["siguiente"]["url"])["personas"], [])     # ya no se puede registrar otra vez
        db.comprobantes.delete_many({})
        self.assertEqual(self.emitir(pre["personas"][0]["lineas"][0]).status_code, 200)
        f = self.ficha(pid)
        self.assertEqual((f["estado"], f["saldo"], [p["estado"] for p in f["pasos"]]), ("pagado", 0, ["listo", "listo", "falta"]))

    def test_paga_una_parte_y_despues_el_resto(self):
        pid = self.pago("2026")
        x = self.lineas(por_facturar.enlace(por_facturar.clave(pid), parte=100))["personas"][0]["lineas"][0]
        self.assertEqual((x["tipo_pago"], x["monto"], x["cuota_numero"]), ("parcial", 100.0, None))
        self.assertEqual(self.emitir(x).status_code, 200)
        f = self.ficha(pid)
        self.assertEqual((f["estado"], f["cobrado"], f["saldo"]), ("parcial", 100.0, 250.0))
        self.assertEqual([(p["titulo"], p["pagada"], bool(p["comprobante"])) for p in f["partes"]],
                         [("Pago a cuenta 1", True, True), ("Lo que falta", False, False)])
        resto = self.lineas(f["siguiente"]["url"])["personas"][0]["lineas"][0]
        self.assertEqual(resto["monto"], 250.0)
        self.assertEqual(self.emitir(resto, numero="E001-51").status_code, 200)
        f = self.ficha(pid)
        self.assertEqual((f["estado"], f["saldo"], f["siguiente"]["clase"] != "cobrar"), ("pagado", 0, True))
        self.assertEqual(len(db.payments.find_one()["pagos_parciales"]), 1)

    def test_parcial_ya_registrado_no_se_duplica(self):
        pid = self.pago("2026", "parcial", monto_total=350.0, pagos_parciales=[
            {"numero": 1, "monto": 100.0, "fecha_pago": "2026-12-05"}, {"numero": 2, "monto": 50.0, "fecha_pago": "2026-12-09"}])
        f = self.ficha(pid)
        self.assertEqual(f["siguiente"]["texto"], "Hacer su comprobante")
        x = self.lineas(f["partes"][1]["cobrar"])["personas"][0]["lineas"][0]
        self.assertEqual((x["cuota_numero"], x["monto"], x["pagado"]["fecha_pago"]), (2, 50.0, "2026-12-09"))
        self.assertEqual(self.emitir(x).status_code, 200)
        ps = db.payments.find_one()["pagos_parciales"]
        self.assertEqual([(p["numero"], bool(p.get("comprobante_id"))) for p in ps], [(1, False), (2, True)])
        self.assertEqual(self.emitir(x, numero="E001-52").status_code, 409)       # un pago, un comprobante
        self.assertEqual(self.c.post(f"/api/billing/{pid}/parciales/2/delete", json={}).status_code, 409)

    def test_fraccionamiento_de_punta_a_punta(self):
        pid = self.pago("2026", tipo="cuota_anual")
        v = self.c.get(f"/api/fraccionamientos/{pid}/calendario", params={"cuotas": 2, "primera": DIA(3), "meses": 1}).json()
        self.assertEqual([c["monto"] for c in v["cuotas"]], [390.0, 390.0])
        self.assertEqual(db.payments.find_one()["estado"], "debe")                 # la vista previa no guarda
        self.assertTrue(self.c.post(f"/api/fraccionamientos/{pid}/plan", json={"cuotas": "2", "primera": DIA(3), "meses": "1"}).json()["ok"])
        self.assertEqual([c["monto"] for c in db.payments.find_one()["cuotas"]], [390.0, 390.0])
        self.assertTrue(self.c.post(f"/api/fraccionamientos/{pid}/plan", json={"quitar": True}).json()["ok"])
        d = db.payments.find_one()
        self.assertEqual((d["estado"], d["cuotas"]), ("debe", []))
        self.c.post(f"/api/fraccionamientos/{pid}/plan", json={"cuotas": 2, "primera": DIA(3)})
        for i in (1, 2):
            f = self.ficha(pid)
            x = self.lineas(f["siguiente"]["url"])["personas"][0]["lineas"][0]
            self.assertEqual((x["tipo_pago"], x["cuota_numero"]), ("cuota", i))
            self.assertEqual(self.emitir(x, numero=f"E001-6{i}").status_code, 200)
            if i == 1:       # ya se empezó a pagar: no se deshace
                self.assertEqual(self.c.post(f"/api/fraccionamientos/{pid}/plan", json={"quitar": True}).status_code, 409)
        f = self.ficha(pid)
        self.assertEqual((f["estado"], f["pagadas"], f["saldo"]), ("pagado", 2, 0))

    def test_varios_asociados_de_una_empresa(self):
        e = str(db.companies.insert_one({"nombre": "Ejemplo", "razon_social": "EJEMPLO S.A.C.", "ruc": "20100070970"}).inserted_id)
        db.members.insert_one({"member_id": "IPIDET-7002", "apellidos": "OTRA", "nombres": "Ana", "estado": "activo", "emails": []})
        a = self.pago("2026", "pagado", fecha_pago="2026-12-10", medio_pago="Yape", empresa_id=e)
        b = str(db.payments.insert_one({"member_id": "IPIDET-7002", "periodo": "2026", "estado": "pagado", "fecha_pago": "2026-12-10",
                                        "medio_pago": "Yape", "empresa_id": e, "producto_id": self.p["cuota_anual", "2026"]}).inserted_id)
        self.assertEqual({x["payment_id"] for x in recorrido.sin_comprobante()}, {a, b})
        pre = self.lineas(por_facturar.enlace(por_facturar.clave(a), por_facturar.clave(b)))
        self.assertEqual((len(pre["personas"]), pre["empresa"]["ruc"], pre["pagado"]["medio_pago"]), (2, "20100070970", "Yape"))

    def test_tablero_cuenta_lo_que_abre(self):
        self.pago("2026", "fraccionamiento", "cuota_anual", monto_objetivo=780.0, cuotas=[
            {"numero": 1, "monto": 260.0, "estado": "pendiente", "fecha_venc": DIA(-4)},
            {"numero": 2, "monto": 260.0, "estado": "pendiente", "fecha_venc": DIA(4)},
            {"numero": 3, "monto": 260.0, "estado": "pendiente", "fecha_venc": DIA(40)}])
        db.payments.insert_one({"member_id": MID, "periodo": "2025", "estado": "pagado", "fecha_pago": "2026-12-01", "producto_id": self.p["cuota_provincia", "2025"]})
        catalogos.invalidar()
        t = recorrido.tablero()
        n = {x["clave"]: x for x in t["tareas"]}
        self.assertEqual((t["por_cobrar"], t["vencido"], t["socios"]), (780.0, 260.0, 1))
        self.assertEqual((n["vencidas"]["n"], n["proximas"]["n"], n["sin_comprobante"]["n"]), (1, 1, 1))
        for k in ("vencidas", "proximas", "sin_comprobante"):
            self.assertIn("PRUEBA", self.c.get(n[k]["url"]).text, k)
        self.assertEqual(recorrido.tablero(lambda s: False)["tareas"], [])
        self.assertIn("Qué toca hoy", self.c.get("/api/cobranza/hoy").text)

    def test_lo_que_no_se_cobra_al_asociado(self):
        pid = self.pago("2026")
        db.comprobantes.insert_one({"numero": "F001-00009", "tipo": "factura", "estado": "emitido", "empresa": "EJEMPLO S.A.C.", "monto_total": 350.0,
                                    "fecha_emision": "2026-12-01", "estado_credito": "pendiente", "fecha_vencimiento": DIA(20),
                                    "cuotas_credito": [{"numero": 1, "monto": 350.0, "fecha_venc": DIA(20), "estado": "pendiente"}],
                                    "items": [{"payment_id": pid, "tipo_pago": "principal", "member_id": MID, "monto": 350.0}]})
        f = self.ficha(pid)
        self.assertEqual((f["saldo"], f["a_cargo"]["numero"], f["siguiente"]["clase"]), (0, "F001-00009", "espera"))

    def test_pantallas_y_enlaces_viejos(self):
        self.pago("2026", "fraccionamiento", "cuota_anual")           # fraccionamiento sin cuotas armadas
        for u in ("/billing", "/fraccionamientos", "/billing/facturacion", "/billing/facturacion?ver=antiguos", f"/members/{MID}", "/billing/ingresos"):
            r = self.c.get(u)
            self.assertEqual(r.status_code, 200, u)
            self.assertEqual("ventanaPago()" in r.text, u != "/billing/ingresos", u)
        self.assertEqual(self.c.get("/billing/facturacion/empresa", follow_redirects=False).headers["location"], "/comprobantes?nuevo=1")
        for mala in ("x", "0" * 24 + "-principal", "-", f"{ObjectId()}-cuota-1", "<script>-principal"):
            self.assertEqual(por_facturar.precarga(mala)["personas"], [])
        self.assertEqual(self.c.get("/comprobantes", params={"nuevo": 1, "cobrar": "<script>"}).status_code, 200)
        self.assertEqual(self.c.get("/api/cobranza/pago/nada").status_code, 404)
        with self.assertRaises(fraccionamiento.Invalido):
            fraccionamiento.vista_previa("nada", 2)


if __name__ == "__main__":
    unittest.main()
