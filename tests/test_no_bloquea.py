"""El frontend no se detiene por lo que hace el backend: guardar corre aparte, los guardados no se cruzan, lo largo sigue en
segundo plano y el pulso de la página solo cuenta lo que cada cuenta puede ver."""
import asyncio
import threading
import time
import unittest
from unittest import mock

import tests  # noqa: F401 — base temporal, antes que webapp
from fastapi import APIRouter, FastAPI, File, Form, Request, UploadFile
from fastapi.testclient import TestClient

from config import catalogos
from config.mongo_client import db
import webapp.app as panel
from webapp import auth, bucle, envios, mailer, tiempos, trabajos
import webapp.db as pdb


def _app():
    app, sub = FastAPI(), APIRouter()
    traza = []

    @app.post("/lento")
    async def lento(request: Request):
        datos = await request.json()
        traza.append(("entra", datos["n"]))
        time.sleep(0.4)                       # como una consulta a la base dentro de un `async def`
        traza.append(("sale", datos["n"]))
        return {"hilo": threading.current_thread().name}

    @app.get("/rapido")
    async def rapido_async():
        return {"hilo": threading.current_thread().name}

    @app.get("/lectura")
    def lectura():
        return {"hilo": threading.current_thread().name}

    @sub.post("/archivo")
    async def archivo(request: Request, nombre: str = Form(""), archivo: UploadFile = File(...)):
        otra_vez = (await request.form()).get("nombre")
        return {"nombre": nombre, "otra": otra_vez, "bytes": len(await archivo.read())}

    @sub.post("/crudo")
    async def crudo(request: Request):
        return {"largo": len(await request.body()), "form": dict(await request.form())}

    @sub.post("/falla")
    async def falla():
        raise ValueError("no se pudo")

    app.include_router(sub)
    return app, traza


class GuardarAparte(unittest.TestCase):
    def setUp(self):
        self.app, self.traza = _app()
        self.c = TestClient(self.app)

    def test_lo_que_guarda_no_corre_en_el_bucle_del_servidor(self):
        self.assertEqual(self.c.post("/lento", json={"n": 1}).json()["hilo"], "guardado")
        self.assertNotEqual(self.c.get("/lectura").json()["hilo"], "guardado")

    def test_mientras_uno_guarda_otro_lee(self):
        async def prueba():
            import httpx
            async with httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url="http://x") as c:
                guardar = asyncio.create_task(c.post("/lento", json={"n": 1}))
                await asyncio.sleep(0.1)
                antes = time.perf_counter()
                await c.get("/lectura")
                tardo = time.perf_counter() - antes
                self.assertFalse(guardar.done())
                await guardar
                return tardo
        self.assertLess(asyncio.run(prueba()), 0.2)

    def test_dos_guardados_no_se_cruzan(self):
        async def prueba():
            import httpx
            async with httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url="http://x") as c:
                await asyncio.gather(*(c.post("/lento", json={"n": n}) for n in (1, 2)))
        asyncio.run(prueba())
        self.assertEqual([p for p, _ in self.traza], ["entra", "sale", "entra", "sale"])

    def test_formularios_archivos_y_cuerpo_crudo(self):
        r = self.c.post("/archivo", data={"nombre": "Ana"}, files={"archivo": ("a.txt", b"x" * 3_000_000)}).json()
        self.assertEqual(r, {"nombre": "Ana", "otra": "Ana", "bytes": 3_000_000})
        self.assertEqual(self.c.post("/crudo", data={"a": "1"}).json(), {"largo": 3, "form": {"a": "1"}})

    def test_un_error_llega_igual(self):
        with self.assertRaisesRegex(ValueError, "no se pudo"):
            self.c.post("/falla")


class Memoria(unittest.TestCase):
    def setUp(self):
        catalogos.invalidar()

    def test_pasado_el_minuto_no_se_espera_la_consulta(self):
        valores = iter(["viejo", "nuevo"])
        leer = lambda: next(valores)   # noqa: E731
        self.assertEqual(catalogos._cached("x", leer), "viejo")
        catalogos._cache["x"] = (time.monotonic() - 90, "viejo")
        self.assertEqual(catalogos._cached("x", leer), "viejo")
        for _ in range(50):
            if catalogos._cached("x", leer) == "nuevo":
                break
            time.sleep(0.02)
        self.assertEqual(catalogos._cached("x", leer), "nuevo")

    def test_lo_de_deudas_nunca_se_entrega_viejo(self):
        catalogos._cache["d"] = (time.monotonic() - 90, "viejo")
        self.assertEqual(catalogos._cached("d", lambda: "nuevo", al_dia=True), "nuevo")

    def test_una_lectura_anterior_al_cambio_no_repone_lo_viejo(self):
        def leer():
            catalogos.invalidar()      # alguien guarda mientras se leía
            return "viejo"
        catalogos._cached("y", leer)
        self.assertEqual(catalogos._cached("y", lambda: "nuevo"), "nuevo")


class Trabajos(unittest.TestCase):
    def esperar(self, usuario):
        for _ in range(100):
            t = trabajos.de(usuario)[-1]
            if t["estado"] != "en_curso":
                return t
            time.sleep(0.02)
        self.fail("no terminó")

    def test_avisa_el_resultado_y_el_error(self):
        trabajos.lanzar("Uno", "a@example.com", lambda: ("Hecho", "/bancos"))
        t = self.esperar("a@example.com")
        self.assertEqual((t["estado"], t["texto"], t["enlace"]), ("listo", "Hecho", "/bancos"))

        def mal():
            raise ValueError("El archivo no sirve")
        trabajos.lanzar("Dos", "b@example.com", mal)
        self.assertEqual(self.esperar("b@example.com")["texto"], "El archivo no sirve")

    def test_dos_clics_no_lo_hacen_dos_veces(self):
        seguir, veces = threading.Event(), []
        f = lambda: (veces.append(1), seguir.wait(2), "ok")[2]   # noqa: E731
        self.assertTrue(trabajos.lanzar("T", "c@example.com", f, clave="k"))
        self.assertFalse(trabajos.lanzar("T", "c@example.com", f, clave="k"))
        seguir.set()
        self.esperar("c@example.com")
        self.assertEqual(len(veces), 1)


class EnvioMasivo(unittest.TestCase):
    DATOS = {"asunto": "Aviso inventado", "cuerpo": "<p>Hola</p>", "filtros": {"modo": "publico"}}

    def setUp(self):
        db.comunicaciones_programadas.delete_many({})
        db.comunicaciones.delete_many({})
        self.gente = [{"email": f"p{i}@example.com", "nombre": f"P{i}"} for i in range(25)]

    def test_sale_en_segundo_plano_y_queda_registrado(self):
        salidos = []

        async def falso(mensajes, attachments=None, etiqueta="", avance=None):
            for n, m in enumerate(mensajes):
                avance(n)
                salidos.append(m["to"])
            return len(mensajes), 0, [], []
        with mock.patch.object(mailer, "send_bulk", falso):
            self.assertTrue(envios.enviar_ahora(self.DATOS, self.gente, "envia@example.com"))
            for _ in range(150):
                doc = db.comunicaciones_programadas.find_one({})
                if doc["estado"] != "enviando":
                    break
                time.sleep(0.02)
        self.assertEqual((doc["estado"], doc["avance"], len(salidos)), ("enviado", 25, 25))
        self.assertEqual(db.comunicaciones.count_documents({"asunto": "Aviso inventado"}), 1)
        self.assertIn("25 personas", trabajos.de("envia@example.com")[-1]["texto"])

    def test_cortado_a_la_mitad_no_se_repite(self):
        from datetime import datetime, timedelta, timezone
        hace = datetime.now(timezone.utc) - timedelta(minutes=30)
        eid = envios._guardar(self.DATOS, self.gente, "x", "2026-12-01T00:00:00", estado="enviando", latido=hace, avance=20)
        self.assertEqual(envios.cerrar_interrumpidos(), 1)
        self.assertEqual(db.comunicaciones_programadas.find_one({"_id": pdb.ObjectId(eid)})["estado"], "interrumpido")
        reg = db.comunicaciones.find_one({"asunto": "Aviso inventado"})
        self.assertEqual(len(pdb.ya_recibieron(str(reg["_id"]))[1]), 20)
        self.assertEqual(envios.cerrar_interrumpidos(), 0)

    def test_uno_que_avanza_no_se_da_por_cortado(self):
        from datetime import datetime, timezone
        envios._guardar(self.DATOS, self.gente, "x", "2026-12-01T00:00:00", estado="enviando", latido=datetime.now(timezone.utc))
        self.assertEqual(envios.cerrar_interrumpidos(), 0)

    def test_programado_se_toma_una_sola_vez(self):
        eid = envios._guardar(self.DATOS, self.gente, "x", "2026-12-01T00:00:00")
        self.assertEqual([pdb.tomar_envio_programado(eid), pdb.tomar_envio_programado(eid)], [True, False])


class Pulso(unittest.TestCase):
    def entrar(self, email, permisos, rol="viewer"):
        db.users.delete_many({"email": email})
        db.users.insert_one({"email": email, "role": rol, "active": True, "permisos": permisos, "password_hash": auth.hash_password("clave-inventada-1")})
        auth.invalidar_accesos()
        c = TestClient(panel.app, base_url="https://localhost")
        r = c.post("/login", data={"email": email, "password": "clave-inventada-1"}, follow_redirects=False)
        self.assertIn(r.status_code, (302, 303))
        return c

    def test_solo_sus_secciones_y_sus_trabajos(self):
        c = self.entrar("solo@example.com", ["inbox:ver"])
        trabajos.lanzar("De otra persona", "otra@example.com", lambda: "ok")
        r = c.get("/api/estado")
        self.assertEqual(list(r.json()["contadores"]), ["/inbox"])
        self.assertEqual(r.json()["trabajos"], [])
        self.assertNotIn("set-cookie", r.headers)      # no pisa la sesión de otra respuesta

    def test_sin_sesion_no_responde(self):
        r = TestClient(panel.app, base_url="https://localhost").get("/api/estado", follow_redirects=False)
        self.assertEqual(r.status_code, 302)


class Tiempos(unittest.TestCase):
    def test_sin_identificadores_ni_busquedas(self):
        tiempos._rutas.clear()
        for ruta in ("/members/IPIDET-0001", "/members/IPIDET-0002", "/bancos/65f0c0ffee65f0c0ffee65f0"):
            tiempos.anotar("GET", ruta, 1.0)
        self.assertEqual(sorted(tiempos._rutas), ["/bancos/…", "/members/…"])


if __name__ == "__main__":
    unittest.main()
