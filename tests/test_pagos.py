"""Pagos y comprobantes: el estado se calcula (R3) y todo se une por llave (R8, R16)."""
import unittest

from tests import db, limpiar

from webapp import db as pdb  # noqa: E402


def producto(tipo="cuota_anual", periodo="2026", precio=500.0):
    return str(db.productos.insert_one({"nombre": f"Cuota {periodo}", "tipo": tipo, "precio": precio, "periodo": periodo,
                                        "activo": True}).inserted_id)


def pago(member_id="IPIDET-9001", periodo="2026", estado="debe", **campos):
    return str(db.payments.insert_one({"member_id": member_id, "periodo": periodo, "estado": estado, **campos}).inserted_id)


def leer(payment_id):
    return db.payments.find_one({"_id": pdb.ObjectId(payment_id)})


class Pagos(unittest.TestCase):
    def setUp(self):
        limpiar()
        db.members.insert_one({"member_id": "IPIDET-9001", "apellidos": "PRUEBA", "nombres": "Ana", "estado": "activo"})
        self.prod = producto()

    def test_parciales_calculan_el_estado(self):
        pid = pago(producto_id=self.prod)
        pdb.set_monto_total(pid, 500)
        pdb.add_pago_parcial(pid, 200, fecha_pago="2026-02-01")
        self.assertEqual(leer(pid)["estado"], "parcial")
        pdb.add_pago_parcial(pid, 300, fecha_pago="2026-03-01")
        self.assertEqual(leer(pid)["estado"], "pagado")

    def test_fraccionamiento_se_paga_solo_con_la_ultima_cuota(self):
        pid = pago(producto_id=self.prod)
        pdb.add_cuotas_batch(pid, [{"monto": 250, "fecha_venc": "2026-03-01"}, {"monto": 250, "fecha_venc": "2026-04-01"}])
        self.assertEqual(leer(pid)["estado"], "fraccionamiento")
        pdb.update_cuota(pid, 1, "pagado", fecha_pago="2026-03-01")
        self.assertEqual(leer(pid)["estado"], "fraccionamiento")
        pdb.update_cuota(pid, 2, "pagado", fecha_pago="2026-04-01")
        self.assertEqual((leer(pid)["estado"], leer(pid)["fecha_pago"]), ("pagado", "2026-04-01"))

    def test_estado_desconocido_se_rechaza(self):
        pid = pago()
        with self.assertRaises(ValueError):
            pdb.update_payment(pid, estado="inventado")
        self.assertEqual(leer(pid)["estado"], "debe")

    def _comprobante(self, pid, **k):
        linea = {"member_id": "IPIDET-9001", "producto_nombre": "Cuota 2026", "monto": 500.0}
        if pid:
            linea |= {"payment_id": pid, "tipo_pago": "principal"}
        cid = pdb.create_comprobante(numero=k.get("numero", "EB01-1"), tipo="boleta", fecha_emision="2026-02-02", monto_total=500.0,
                                      producto_nombre="Cuota 2026", concepto="", empresa="", socios=["IPIDET-9001"],
                                      items=[linea], fecha_pago="2026-02-01")
        # Igual que la ruta que registra comprobantes: crear y luego cruzar con sus pagos
        self.cruce = pdb.sync_comprobante_to_payments([linea], k.get("numero", "EB01-1"), "boleta", "2026-02-02",
                                                      comprobante_id=cid, fecha_pago="2026-02-01")
        return cid

    def test_comprobante_salda_el_pago_por_llave(self):
        pid = pago(producto_id=self.prod)
        cid = self._comprobante(pid)
        p = leer(pid)
        self.assertEqual((p["estado"], p["comprobante_id"], p["fecha_pago"]), ("pagado", cid, "2026-02-01"))
        self.assertEqual(db.comprobantes.find_one()["items"][0]["producto_id"], self.prod)

    def test_sin_llave_no_se_adivina_el_pago(self):
        pid = pago(producto_id=self.prod)
        self._comprobante(None)
        self.assertEqual([r["status"] for r in self.cruce], ["no_fk"])
        self.assertEqual(leer(pid)["estado"], "debe")

    def test_lista_de_comprobantes_no_trae_xml(self):
        self._comprobante(pago(producto_id=self.prod))
        db.comprobantes.update_one({}, {"$set": {"sunat_xml": "<xml/>", "xml_raw": "<xml/>"}})
        docs, total = pdb.get_comprobantes_unified()
        self.assertEqual(total, 1)
        self.assertFalse({"sunat_xml", "xml_raw"} & set(docs[0]))
        detalle = pdb.detalle_comprobantes_de_pagos(list(db.payments.find()))
        self.assertTrue(next(iter(detalle.values()))[0]["comprobante"]["tiene_xml"])


class Empresas(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.eid = str(db.companies.insert_one({"nombre": "Empresa Inventada", "ruc": "20000000001"}).inserted_id)

    def test_no_se_elimina_una_empresa_en_uso(self):
        usos = (("payments", {"empresa_id": self.eid}), ("comprobantes", {"ruc_empresa": "20000000001"}),
                ("members", {"empresa_id": self.eid}), ("web_ordenes", {"empresa": {"id": self.eid}}))
        for coleccion, doc in usos:
            with self.subTest(coleccion):
                _id = db[coleccion].insert_one(dict(doc)).inserted_id
                with self.assertRaises(ValueError):
                    pdb.delete_company(self.eid)
                self.assertEqual(db.companies.count_documents({}), 1)
                db[coleccion].delete_one({"_id": _id})

    def test_al_eliminar_queda_copia(self):
        pdb.delete_company(self.eid)
        self.assertEqual((db.companies.count_documents({}), db.companies_eliminadas.count_documents({})), (0, 1))


if __name__ == "__main__":
    unittest.main()
