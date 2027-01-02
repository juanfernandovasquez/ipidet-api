"""En enero, el BCP descarga los movimientos de diciembre con el año nuevo: van a su año, sin duplicar."""
import io
import unittest
from datetime import date
from unittest import mock

import openpyxl

from tests import db, limpiar

from webapp import bancos, bancos_bcp  # noqa: E402
import migrate_movimientos_anio as migrar  # noqa: E402

CTA = "000-0000000-0-00"
real = bancos_bcp.fecha_real
HOY = date(2027, 1, 1)


def excel(filas, saldo):
    wb = openpyxl.Workbook()
    ws = wb.active
    for f in (["Cuenta", f"{CTA} - PRUEBA"], ["Moneda", "Soles"], ["Saldo contable (A+B)"], [saldo],
              ["Fecha", "Fecha valuta", "Descripción operación", "Monto", "Sucursal - agencia", "Nº operación", "Usuario"],
              *([f, f, d, m, "", op, ""] for f, d, m, op in filas)):
        ws.append(f)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


class Anio(unittest.TestCase):
    def setUp(self):
        limpiar()
        bancos.asegurar_indices()
        db.bancos_estados.insert_one({"banco": "BCP", "cuenta": CTA, "moneda": "PEN", "desde": "2026-11-01", "hasta": "2026-11-30",
                                      "periodo": "2026-11", "huella": "nov", "resumen": {"saldo_final": 100.0}})
        bancos.cargar_movimientos(excel([("30/12/2026", "TRANSF A", 50.0, "7000001")], 150.0), "a.xlsx", "prueba")
        self.segunda = excel([("31/12/2027", "TRANSF B", 20.0, "7000002"), ("30/12/2027", "TRANSF A", 50.0, "7000001")], 170.0)

    def revisar(self):
        self.assertEqual([e["periodo"] for e in db.bancos_estados.find().sort("periodo", 1)], ["2026-11", "2026-12"])
        self.assertEqual([m["fecha"] for m in db.bancos_movimientos.find().sort("fecha", 1)], ["2026-12-30", "2026-12-31"])
        e = db.bancos_estados.find_one({"periodo": "2026-12"})
        self.assertEqual((e["resumen"]["saldo_final"], e["resumen"]["diferencia_con_banco"]), (170.0, 0.0))

    def test_fecha_real(self):
        for f, esperado in (("2027-12-31", "2026-12-31"), ("2026-12-31", "2026-12-31"), ("2027-01-04", "2027-01-04"),
                            ("2030-05-01", "2030-05-01")):
            self.assertEqual(real(f, HOY), esperado)
        self.assertEqual(real("2027-12-31", date(2028, 1, 5)), "2027-12-31")

    def test_la_descarga_va_a_su_anio_sin_duplicar(self):
        with mock.patch.object(bancos_bcp, "fecha_real", lambda f: real(f, HOY)):
            r = bancos.cargar_movimientos(self.segunda, "b.xlsx", "prueba")
        self.assertEqual((r["nuevos"], r["repetidos"], r["anio_corregido"]), (1, 1, 2))
        self.revisar()

    def test_diciembre_y_enero_en_el_mismo_archivo(self):
        """Lo que se sube en enero: lo de enero queda en 2027 y lo de diciembre en 2026, aunque el banco diga 2027."""
        hoy = date(2027, 1, 8)
        raw = excel([("07/01/2027", "TRANSF C", 30.0, "7000003"), ("31/12/2027", "TRANSF B", 20.0, "7000002"),
                     ("30/12/2027", "TRANSF A", 50.0, "7000001")], 200.0)
        with mock.patch.object(bancos_bcp, "fecha_real", lambda f: real(f, hoy)):
            bancos.cargar_movimientos(raw, "c.xlsx", "prueba")
            r = bancos.cargar_movimientos(raw, "c.xlsx", "prueba")
        self.assertEqual((r["nuevos"], r["repetidos"]), (0, 3))
        self.assertEqual([m["fecha"] for m in db.bancos_movimientos.find().sort("fecha", 1)], ["2026-12-30", "2026-12-31", "2027-01-07"])
        ene = db.bancos_estados.find_one({"periodo": "2027-01"})["resumen"]
        self.assertEqual((ene["saldo_anterior"], ene["saldo_final"], ene["diferencia_con_banco"]), (170.0, 200.0, 0.0))

    def test_niubiz(self):
        from webapp import bancos_niubiz
        with mock.patch.object(bancos_bcp, "fecha_real", lambda f: real(f, date(2027, 1, 8))):
            self.assertEqual(bancos_niubiz._fecha_reporte("31-12-2026 20:47:34"), ("2026-12-31", "2026-12-31T20:47:34"))
            self.assertEqual(bancos_niubiz._fecha_reporte("05-01-2027")[0], "2027-01-05")
            self.assertEqual(bancos_niubiz._fecha_reporte("31-12-2027 20:47:34")[1], "2026-12-31T20:47:34")

    def test_migracion_corrige_lo_ya_cargado(self):
        with mock.patch.object(bancos_bcp, "fecha_real", lambda f: f):      # como se cargó antes
            bancos.cargar_movimientos(self.segunda, "b.xlsx", "prueba")
        self.assertEqual(db.bancos_movimientos.count_documents({"fecha": {"$regex": "^2027"}}), 2)
        with mock.patch.object(bancos_bcp, "fecha_real", lambda f: real(f, HOY)):
            r = migrar.corregir(True)
            self.assertEqual((len(r["movidos"]), len(r["repetidos"]), db.bancos_estados.count_documents({})), (1, 1, 3))
            migrar.corregir(False)
            self.revisar()
            self.assertEqual(db.bancos_movimientos_eliminados.count_documents({}), 1)
            r = migrar.corregir(False)
        self.assertEqual((r["movidos"], r["repetidos"]), ([], []))


if __name__ == "__main__":
    unittest.main()
