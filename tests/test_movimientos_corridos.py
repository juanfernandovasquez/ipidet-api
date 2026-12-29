"""El BCP puede cambiarle la fecha a un movimiento entre dos descargas: es el mismo, no uno nuevo."""
import unittest
from unittest import mock

from tests import db, limpiar

from webapp import bancos, bancos_bcp  # noqa: E402
import migrate_movimientos_corridos as migrar  # noqa: E402

CTA = "000-PRUEBA"


def mov(fecha, monto, op, desc="EFECTIVO00000012345678"):
    return {"fecha": fecha, "descripcion": desc, "monto": monto, "operacion": op, "sucursal": "", "usuario": ""}


class Corridos(unittest.TestCase):
    def setUp(self):
        limpiar()
        bancos.asegurar_indices()
        db.bancos_estados.insert_one({"banco": "BCP", "cuenta": CTA, "moneda": "PEN", "desde": "2026-02-01", "hasta": "2026-02-28",
                                      "periodo": "2026-02", "huella": "feb", "resumen": {"saldo_final": 100.0}})

    def bajar(self, movs, saldo):
        with mock.patch.object(bancos_bcp, "leer_movimientos", return_value={
                "banco": "BCP", "cuenta": CTA, "moneda": "PEN", "saldo_contable": saldo, "movimientos": movs}):
            return bancos.cargar_movimientos(b"x", "m.xlsx", "prueba")

    def estado(self, periodo="2026-03"):
        return db.bancos_estados.find_one({"cuenta": CTA, "periodo": periodo})

    def test_cambia_la_fecha_y_conserva_la_conciliacion(self):
        self.bajar([mov("2026-03-10", 50.0, "7000001"), mov("2026-03-13", 780.0, "5914138"), mov("2026-03-13", 780.0, "5916764")], 1710.0)
        uno = db.bancos_movimientos.find_one({"operacion": "5914138"})
        db.bancos_movimientos.update_one({"_id": uno["_id"]}, {"$set": {"conciliacion.estado": "conciliado"}})
        segunda = [mov("2026-03-12", 5.0, "7000002"), mov("2026-03-16", 780.0, "5914138"), mov("2026-03-16", 780.0, "5916764"), mov("2026-03-16", 20.0, "7000003")]
        r = self.bajar(segunda, 1735.0)
        self.assertEqual((r["nuevos"], r["corridos"]), (2, 2))
        m = db.bancos_movimientos.find_one({"_id": uno["_id"]})
        self.assertEqual((m["fecha"], m["conciliacion"]["estado"], m["fechas_anteriores"]), ("2026-03-16", "conciliado", ["2026-03-13"]))
        self.assertEqual((self.estado()["resumen"]["saldo_final"], self.estado()["resumen"]["diferencia_con_banco"]), (1735.0, 0.0))
        r = self.bajar(segunda, 1735.0)
        self.assertEqual((r["nuevos"], r["corridos"], r["repetidos"]), (0, 0, 4))

    def test_no_une_lo_que_es_distinto(self):
        """Sigue en su fecha, número corto en un día descargado a medias, sin número, u otra operación: son otros."""
        self.bajar([mov("2026-03-11", 780.0, "0000104"), mov("2026-03-12", 780.0, "5914138"), mov("2026-03-12", -0.05, ""), mov("2026-03-12", 9.0, "6000001")], None)
        r = self.bajar([mov("2026-03-11", 1.0, "8000001"), mov("2026-03-12", 780.0, "5914138"), mov("2026-03-13", 780.0, "5914138"),
                        mov("2026-03-13", 780.0, "0000104"), mov("2026-03-13", -0.05, ""), mov("2026-03-13", 9.0, "6000002")], None)
        self.assertEqual((r["corridos"], r["nuevos"]), (0, 5))
        self.assertEqual({x["monto"] for x in self.estado()["cargas_previas"][-1]["ya_no_estan"]}, {-0.05, 9.0})

    def test_pasa_al_mes_siguiente(self):
        self.bajar([mov("2026-03-30", 10.0, "7000001"), mov("2026-03-31", 780.0, "5914138")], 890.0)
        self.bajar([mov("2026-03-30", 10.0, "7000001"), mov("2026-04-02", 780.0, "5914138")], 890.0)
        self.assertEqual(db.bancos_movimientos.count_documents({}), 2)
        self.assertEqual((self.estado()["resumen"]["saldo_final"], self.estado("2026-04")["resumen"]["saldo_final"]), (110.0, 890.0))

    def test_el_estado_de_cuenta_tambien_puede_traer_otra_fecha(self):
        previo = {**mov("2026-03-13", 780.0, "5914138"), "_id": 1}
        pdf = mov("2026-03-16", 780.0, "914138", "DEP EFECTIVO")
        self.assertIs(bancos._par_previo(pdf, [previo], [pdf]), previo)
        self.assertIsNone(bancos._par_previo(pdf, [previo], [pdf, mov("2026-03-13", 780.0, "914138")]))
        self.assertIsNone(bancos._par_previo({**pdf, "monto": 700.0}, [previo], [pdf]))
        # Otro depósito igual (misma persona y monto) en la fecha del PDF no le quita su lugar: manda la operación
        otro = {**mov("2026-03-16", 780.0, "5999999"), "_id": 2}
        self.assertIs(bancos._par_previo(mov("2026-03-16", 780.0, "914138"), [otro, previo], []), previo)

    def test_migracion_une_los_duplicados(self):
        self.bajar([mov("2026-03-13", 780.0, "5914138")], 880.0)
        with mock.patch.object(bancos, "_con_otra_fecha", return_value=None):   # como antes del arreglo
            self.bajar([mov("2026-03-16", 780.0, "5914138")], 880.0)
        self.assertEqual(self.estado()["resumen"]["diferencia_con_banco"], -780.0)
        self.assertEqual(len(migrar.unir(True)), 1)
        self.assertEqual(db.bancos_movimientos.count_documents({}), 2)
        self.assertEqual(migrar.unir(False), [("2026-03-13", "2026-03-16", 780.0)])
        self.assertEqual(migrar.unir(False), [])
        self.assertEqual((self.estado()["resumen"]["diferencia_con_banco"], db.bancos_movimientos_eliminados.count_documents({})), (0.0, 1))


if __name__ == "__main__":
    unittest.main()
