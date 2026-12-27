"""Filtros del padrón: cada columna filtra lo que muestra y se combinan sin pisarse."""
import itertools
import unittest

from tests import db, limpiar

from webapp import db as pdb  # noqa: E402

ESTADOS = ("", "habilitado", "rebotado", "inhabilitado")


def correos(m, principal):
    return [e["estado"] for e in m.get("emails") or [] if bool(e.get("principal")) is principal]


MALOS = {"rebotado", "inhabilitado"}
PRINCIPAL = {
    "habilitado": lambda m: "habilitado" in correos(m, True),
    "rebotado": lambda m: "rebotado" in correos(m, True),
    "problema": lambda m: bool(MALOS & set(correos(m, True))),
    "sin_valido": lambda m: "habilitado" not in correos(m, True) + correos(m, False),
    "sin_email": lambda m: not m.get("emails"),
}
ALTERNO = {
    "con_alt": lambda m: bool(correos(m, False)),
    "alt_ok": lambda m: "habilitado" in correos(m, False),
    "alt_rebotado": lambda m: bool(MALOS & set(correos(m, False))),
    "sin_alt": lambda m: not correos(m, False),
}


class Filtros(unittest.TestCase):
    def setUp(self):
        limpiar()
        self.socios = []
        for n, (pr, alt) in enumerate(itertools.product(ESTADOS, ESTADOS)):
            emails = [{"email": f"p{n}@ejemplo.pe", "estado": pr, "principal": True}] if pr else []
            emails += [{"email": f"a{n}@ejemplo.pe", "estado": alt, "principal": False}] if alt else []
            m = {"member_id": f"IPIDET-9{n:03d}", "apellidos": f"PRUEBA {n}", "nombres": "Ana", "estado": "activo", "emails": emails,
                 "dni": [None, "", "12345678"][n % 3], "celular": ["", "999"][n % 2], "tipo_socio": [None, "ordinario", "filial"][n % 3],
                 "ubicacion": ["Lima", "La Libertad"][n % 2]}
            if n == 0:
                del m["emails"], m["dni"]
            self.socios.append(m)
        db.members.insert_many([dict(m) for m in self.socios])

    def test_excel_trae_lo_mismo_que_la_tabla(self):
        """El enlace que arma la pantalla (el del botón «Exportar Excel») respeta todos los filtros puestos."""
        import io
        import json
        import re
        from unittest import mock
        from urllib.parse import parse_qsl, urlencode, urlsplit

        import openpyxl
        from starlette.requests import Request

        from webapp import app as a, auth
        admin = {"email": "x@ejemplo.test", "role": "admin", "permisos": {}, "acciones": [], "propios": {}, "por_cargo": []}

        def pedir(ruta, f):
            return Request({"type": "http", "method": "GET", "path": ruta, "raw_path": ruta.encode(), "query_string": urlencode(f).encode(),
                            "headers": [], "session": {"user_email": admin["email"], "user_role": "admin"}, "app": a.app,
                            "server": ("l", 80), "client": ("127.0.0.1", 1), "scheme": "http", "root_path": ""})

        for f in ({"tiene_dni": "no", "tipo_socio": "ordinario"}, {"tiene_celular": "si", "ubicacion": "La Libertad"},
                  {"email_est": "rebotado", "alt_email_est": "alt_ok"}, {"search": "PRUEBA 1", "tiene_dni": "si"}, {}):
            with self.subTest(f), mock.patch.object(auth, "acceso", return_value=admin):
                html = a.members_list(pedir("/members", f), **f).body.decode()
                enlace = json.loads(re.search(r'window\.location\.href = (".*?") \+', html).group(1))
                q = dict(parse_qsl(urlsplit(enlace).query))
                self.assertEqual({k: v for k, v in q.items() if v}, f)
                r = a.members_export(pedir("/members/export", q), **{**q, "cols": "id"})

                async def leer():
                    return b"".join([x async for x in r.body_iterator]) if hasattr(r, "body_iterator") else r.body
                import asyncio
                hoja = openpyxl.load_workbook(io.BytesIO(asyncio.run(leer()))).active
                self.assertEqual(sorted(c.value for c in hoja["A"][1:]), self.ids(**f))

    def ids(self, **f):
        docs, total = pdb.get_members(per_page=100, **f)
        self.assertEqual(len(docs), total)
        return sorted(d["member_id"] for d in docs)

    def esperado(self, *conds):
        return sorted(m["member_id"] for m in self.socios if all(c(m) for c in conds))

    def test_cada_filtro_y_todas_las_combinaciones_de_correo(self):
        for a, ca in PRINCIPAL.items():
            self.assertEqual(self.ids(email_est=a), self.esperado(ca), a)
            for b, cb in ALTERNO.items():
                self.assertEqual(self.ids(alt_email_est=b), self.esperado(cb), b)
                self.assertEqual(self.ids(email_est=a, alt_email_est=b, tiene_dni="no", tiene_celular="si", search="PRUEBA"),
                                 self.esperado(ca, cb, lambda m: not m.get("dni"), lambda m: bool(m["celular"])), (a, b))

    def test_lugar_y_categoria(self):
        self.assertEqual(self.ids(ubicacion="La Libertad"), self.esperado(lambda m: m["ubicacion"] == "La Libertad"))
        self.assertEqual(self.ids(ubicacion="Li"), [])
        self.assertEqual(self.ids(tipo_socio="sin_categoria"), self.esperado(lambda m: not m["tipo_socio"]))

    def test_pantalla(self):
        from starlette.requests import Request
        from webapp import app as a
        req = Request({"type": "http", "method": "GET", "path": "/members", "headers": [], "query_string": b"",
                       "session": {"user_email": "a@ejemplo.pe", "user_role": "admin"}, "server": ("x", 80), "scheme": "http", "app": a.app})
        args = dict(search="A & B", estado="", pago="", ubicacion="La Libertad", tipo_socio="", email_est="rebotado", tiene_dni="",
                    tiene_celular="", alt_email_est="", page=1, sort="nombre", sort_dir="asc", vista="")
        html = a.members_list(req, **args).body.decode()
        for texto in ("Correo principal: Rebotó", "Lugar: La Libertad", "search=A+%26+B", "ubicacion=La+Libertad"):
            self.assertIn(texto, html)


if __name__ == "__main__":
    unittest.main()
