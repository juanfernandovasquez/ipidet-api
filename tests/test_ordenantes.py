"""«Pagos recibidos» de Telecrédito: quién hizo cada abono, unido a su movimiento sin adivinar, y el DNI del depósito que
completa la ficha del asociado."""
import io
import unittest
from unittest import mock

import openpyxl

from tests import db, limpiar

from config import catalogos  # noqa: E402
from webapp import bancos, bancos_ordenantes as bo, consulta_documento, cruce  # noqa: E402

CTA = "193-1234567-0-12"
RUC = "20987654326"


def excel(filas):
    wb = openpyxl.Workbook()
    for f in filas:
        wb.active.append(f)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def banco(*filas):
    return ("movs.xlsx", excel([["Cuenta", f"{CTA} - PRUEBA"], ["Moneda", "Soles"], [],
                                ["Fecha", "Fecha valuta", "Descripción operación", "Monto", "Sucursal - agencia", "Nº operación", "Usuario"]]
                               + [[f, "", d, m, "111-008", op, "X"] for f, d, m, op in reversed(filas)]))


def interbancarias(*filas):
    return ("a.xlsx", excel([["Empresa", "PRUEBA"], [None], ["Tipo de Operación", "Fecha de Abono", "Banco origen", "Ordenante",
                                                            "Número - Operación", "Tipo - Moneda", "Monto Abonado"]] + [["ORDINARIAS", f, b, n, op, "S/", m] for f, b, n, op, m in filas]))


def transferencias(*filas):
    return ("b.xlsx", excel([["Empresa", "PRUEBA"], [None], ["Ordenante", "Fecha de Abono", "Cuenta - T", "Cuenta - M", "Cuenta - Número",
                                                            "Monto de operación - Moneda", "Monto de Operación", "T/C", "Monto abonado - Moneda", "Monto abonado"]]
                            + [[n, f, "C", "S/", CTA, "S/", m, "0.00", "S/", m] for n, f, m in filas]))


def proveedores(*filas):
    return ("c.xlsx", excel([["Empresa", "PRUEBA"], [None], ["Ordenante - Nombre o Razón Social", "Ordenante - RUC/DNI", "Ordenante - Número", "Documento - Tipo",
                                                            "N° de documento", "Fecha de pago", "Destino - T", "Destino - M", "Destino - Número", "Monto abonado - Moneda",
                                                            "Monto abonado", "Estado", "Observación"]]
                            + [[n, "RUC", ruc, None, doc, f, "C", "S/.", CTA, "S/.", m, est, "Ninguna"] for n, ruc, doc, f, m, est in filas]))


class Ordenantes(unittest.TestCase):
    def setUp(self):
        limpiar()
        consulta_documento._recientes.clear()
        catalogos.set_catalogo("bancos", ["BBVA", "Interbank", "BanBif"])

    def comp(self, numero, monto, **k):
        return str(db.comprobantes.insert_one({"numero": numero, "tipo": "factura", "estado": "emitido", "monto_total": monto, "fecha_emision": "2026-12-20",
                                               "socios": [], "items": [], **k}).inserted_id)

    def quien(self, op):
        return (db.bancos_movimientos.find_one({"operacion": op}).get("ordenante") or {}).get("nombre")

    def test_cada_abono_con_su_ordenante(self):
        archivos = [
            interbancarias(("10/12/2026", "BBVA", "ANA INVENTADA RIOS", "0675959", "350.00"),
                           ("12/12/2026", "BANCO RARO", "ZETA FICTICIA SAC", "0000280", "780.00")),
            transferencias(("COMPANIA FICTICIA DEL NORTE S.A.", "23/12/2026", "1,780.00")),
            proveedores(("OMEGA SUPUESTA S.A.C.", RUC, "0000000E0010012", "28/12/2026", "900.0", "Procesada"),
                        ("RECHAZADA SAC", RUC, "", "28/12/2026", "900.0", "Rechazada")),
            banco(("10/12/2026", "TRANSF.BCO.BBVA", 350, "2752495"), ("12/12/2026", "BCO.INTEABONO PROVEEDO", 780, "0000280"),
                  ("23/12/2026", "DE COMPANIA FICTICIA D", 1780, "2132897"), ("28/12/2026", "0000000E0010012 OMEGA", 900, "3481313"))]
        bancos.cargar_archivos(archivos, "prueba")
        self.assertEqual([self.quien(o) for o in ("2752495", "0000280", "2132897", "3481313")],
                         ["ANA INVENTADA RIOS", "ZETA FICTICIA SAC", "COMPANIA FICTICIA DEL NORTE S.A.", "OMEGA SUPUESTA S.A.C."])
        self.assertEqual(db.bancos_ordenantes.count_documents({}), 4)      # lo rechazado no es un abono
        bancos.cargar_archivos(archivos, "prueba")                         # repetirlos no duplica
        self.assertEqual(db.bancos_ordenantes.count_documents({}), 4)

    def test_da_igual_que_llegue_primero(self):
        bancos.cargar_archivos([interbancarias(("26/12/2026", "BBVA", "ANA INVENTADA RIOS", "0675959", "350.00"))], "prueba")
        bancos.cargar_archivos([banco(("28/12/2026", "TRANSF.BCO.BBVA", 350, "2752495"))], "prueba")   # y el banco lo fecha dos días después
        self.assertEqual(self.quien("2752495"), "ANA INVENTADA RIOS")

    def test_si_hay_duda_no_elige(self):
        bancos.cargar_archivos([
            banco(("10/12/2026", "TRANSF.BCO.BBVA", 350, "1000001"), ("10/12/2026", "TRANSF.BCO.BBVA", 350, "1000002")),
            interbancarias(("10/12/2026", "BBVA", "ANA INVENTADA RIOS", "0675959", "350.00"), ("10/12/2026", "BBVA", "LUIS SUPUESTO DIAZ", "0675960", "350.00"))], "prueba")
        self.assertEqual([self.quien("1000001"), self.quien("1000002")], [None, None])

    def test_el_nombre_identifica_el_comprobante(self):
        db.members.insert_many([{"member_id": "IPIDET-9001", "apellidos": "INVENTADA RIOS", "nombres": "Ana Lucía"},
                                {"member_id": "IPIDET-9002", "apellidos": "OTRA PERSONA", "nombres": "Ana"}])
        suyo = self.comp("F001-00001", 350.0, empresa="Estudio Cualquiera SAC", items=[{"member_id": "IPIDET-9001", "monto": 350.0}], socios=["IPIDET-9001"])
        self.comp("F001-00002", 350.0, empresa="Otro Cliente SAC", items=[{"member_id": "IPIDET-9002", "monto": 350.0}], socios=["IPIDET-9002"])
        bancos.cargar_archivos([banco(("10/12/2026", "TRANSF.BCO.BBVA", 350, "2752495")),
                                interbancarias(("10/12/2026", "BBVA", "ANA INVENTADA RIOS", "0675959", "350.00"))], "prueba")
        m = db.bancos_movimientos.find_one({})
        self.assertNotEqual(m["conciliacion"]["estado"], "conciliado")     # un nombre no es una llave
        s = bancos.sugerencias(m, {})
        self.assertEqual((s[0]["vinculos"][0]["id"], s[0]["fuerte"], sum(x["fuerte"] for x in s)), (suyo, True, 1))

    def test_llaves_nuevas(self):
        """Liga solo: la operación del banco de origen anotada de la constancia, o N.º de factura + RUC + monto."""
        a = self.comp("F001-00001", 350.0, empresa="Alfa SAC", constancias=[{"operacion": "0675959", "operacion_n": "675959", "monto": 350.0, "fecha": "2026-12-10"}])
        b = self.comp("E001-10012", 900.0, empresa="Omega", ruc_empresa=RUC)
        self.comp("E001-10013", 900.0, empresa="Omega", ruc_empresa=RUC)
        bancos.cargar_archivos([
            banco(("10/12/2026", "TRANSF.BCO.BBVA", 350, "2752495"), ("28/12/2026", "000000E00110012 OMEGA", 900, "3481313"),
                  ("28/12/2026", "000000E00110013 OMEGA", 500, "3481314")),
            interbancarias(("10/12/2026", "BBVA", "PERSONA X CUALQUIERA", "0675959", "350.00")),
            proveedores(("OMEGA SUPUESTA S.A.C.", RUC, "000000E00110012", "28/12/2026", "900.0", "Procesada"),
                        ("OMEGA SUPUESTA S.A.C.", RUC, "000000E00110013", "28/12/2026", "500.0", "Procesada"))], "prueba")
        ligado = lambda op: cruce._comprobantes_de(db.bancos_movimientos.find_one({"operacion": op}), cruce.con_lote(None))  # noqa: E731
        self.assertEqual([ligado("2752495"), ligado("3481313"), ligado("3481314")], [[a], [b], []])    # otro monto: lo decide una persona

    def test_banco_que_no_se_conoce(self):
        self.assertIsNone(cruce.mismo_banco("BCO.INTEABONO PROVEEDO", "BBVA"))        # «interabono», no Interbank
        self.assertTrue(cruce.mismo_banco({"descripcion": "BCO.INTEABONO PROVEEDO", "ordenante": {"banco": "B.I.F."}}, "BanBif"))

    def test_dni_del_deposito(self):
        db.members.insert_many([{"member_id": "IPIDET-9001", "apellidos": "INVENTADA RIOS", "nombres": "Ana"},
                                {"member_id": "IPIDET-9002", "apellidos": "SUPUESTO DIAZ", "nombres": "Luis"}])
        c = self.comp("F001-00001", 700.0, empresa="Alfa SAC", items=[{"member_id": "IPIDET-9001", "monto": 350.0}, {"member_id": "IPIDET-9002", "monto": 350.0}])
        bancos.cargar_archivos([banco(("10/12/2026", "EFECTIVO00000011112222", 700, "5005519"))], "prueba")
        mid = str(db.bancos_movimientos.find_one({})["_id"])
        bancos.conciliar(mid, [{"tipo": "comprobante", "id": c}], usuario="prueba")
        dni = lambda i: db.members.find_one({"member_id": i}).get("dni")  # noqa: E731
        ana = {"nombres": "ANA LUCIA", "apellidos": "INVENTADA RIOS", "nombre": "INVENTADA RIOS ANA LUCIA"}
        with mock.patch.object(consulta_documento, "persona_de_dni", return_value=ana):
            r = bancos.dni_del_deposito(mid, "", "x@ejemplo.pe")
            self.assertEqual((r["socio"]["member_id"], dni("IPIDET-9001")), ("IPIDET-9001", None))   # solo pregunta
            self.assertFalse(bancos.dni_del_deposito(mid, "IPIDET-9002", "x@ejemplo.pe")["ok"])
            self.assertTrue(bancos.dni_del_deposito(mid, "IPIDET-9001", "x@ejemplo.pe")["guardado"])
        self.assertEqual((dni("IPIDET-9001"), dni("IPIDET-9002")), ("11112222", None))
        self.assertIsNone(bancos.dni_del_deposito(mid, "", "x@ejemplo.pe")["socio"])                 # ya no hay qué preguntar

    def test_dni_de_otra_persona_no_toca_la_ficha(self):
        db.members.insert_one({"member_id": "IPIDET-9001", "apellidos": "INVENTADA RIOS", "nombres": "Ana"})
        c = self.comp("F001-00001", 350.0, items=[{"member_id": "IPIDET-9001", "monto": 350.0}])
        bancos.cargar_archivos([banco(("10/12/2026", "EFECTIVO00000011112222", 350, "5005519"))], "prueba")
        m = db.bancos_movimientos.find_one({})
        bancos.conciliar(str(m["_id"]), [{"tipo": "comprobante", "id": c}], usuario="prueba")
        otro = {"nombres": "MARIO", "apellidos": "DISTINTO SOTO", "nombre": "DISTINTO SOTO MARIO"}
        with mock.patch.object(consulta_documento, "persona_de_dni", return_value=otro):
            self.assertIsNone(bancos.dni_del_deposito(str(m["_id"]), "IPIDET-9001", "x@ejemplo.pe")["socio"])
        self.assertIsNone(db.members.find_one({}).get("dni"))
        d = bancos.detalle_estado(str(m["estado_id"]))["movimientos"][0]
        self.assertEqual(d["dni_de"], [])


if __name__ == "__main__":
    unittest.main()
