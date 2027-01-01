"""Lectura en bloque para la conciliación de Bancos.

Cada consulta a Atlas tarda ~0,2 s. Abrir un mes con 25 movimientos pendientes hacía unas 450 (una por registro
posible y por movimiento) y tardaba 40 segundos. `Lote` trae cada colección una sola vez, la primera vez que se
necesita, y responde lo mismo desde la memoria.

- Vive lo que dura una pantalla o una pasada de conciliación (`cache["lote"]`); nunca se comparte entre visitas.
- Solo lee. Quien escribe (`bancos.conciliar`) valida siempre contra la base, sin lote. Después de una escritura que
  cambie lo ligable se empieza un lote nuevo (`bancos.auto_conciliar`).
- Los documentos son los de la memoria: no se modifican."""
from bson import ObjectId

from config.mongo_client import db
from webapp.paralelo import a_la_vez

# Lo que usa casi siempre cada pantalla; lo demás se lee si hace falta
DEL_MES = ("payments", "comprobantes", "members", "productos", "web_ordenes", "ingresos_depositos", "egresos", "egresos_pagos",
           "proveedores", "bancos_avisos", "bancos_niubiz_ops", "companies", "bancos_movimientos")
DE_TARJETAS = ("payments", "comprobantes", "members", "productos", "web_ordenes", "ingresos_depositos", "bancos_avisos", "bancos_niubiz_ops", "bancos_movimientos")

_SIN_XML = {"xml_raw": 0, "sunat_xml": 0}
_CAMPOS = {
    "members": {"member_id": 1, "apellidos": 1, "nombres": 1, "dni": 1},
    "productos": {"nombre": 1},
    "comprobantes": _SIN_XML,
}


def entre(valor, desde: str, hasta: str) -> bool:
    """El rango de fechas de MongoDB: solo textos (un campo vacío o ausente no entra)."""
    return isinstance(valor, str) and desde <= valor <= hasta


class Lote:
    def __init__(self):
        self._docs: dict[str, dict] = {}
        self._indices: dict[str, dict] = {}

    def _coleccion(self, nombre: str) -> dict:
        if nombre not in self._docs:
            self._docs[nombre] = {d["_id"]: d for d in db[nombre].find({}, _CAMPOS.get(nombre))}
        return self._docs[nombre]

    def precargar(self, *nombres: str) -> "Lote":
        """Las colecciones que la pantalla va a necesitar, todas a la vez (en fila eran uno o dos segundos)."""
        a_la_vez({n: (lambda n=n: self._coleccion(n)) for n in nombres})
        return self

    def todos(self, nombre: str) -> list[dict]:
        return list(self._coleccion(nombre).values())

    def por_id(self, nombre: str, oid: ObjectId | None) -> dict | None:
        return self._coleccion(nombre).get(oid)

    def _indice(self, clave: str, armar) -> dict:
        if clave not in self._indices:
            self._indices[clave] = armar()
        return self._indices[clave]

    def socio(self, member_id: str) -> dict:
        return self._indice("socios", lambda: {m.get("member_id"): m for m in self.todos("members")}).get(member_id) or {}

    def depositos_vigentes_de(self, comprobante_id: str) -> list[dict]:
        def armar():
            idx: dict[str, list] = {}
            for d in self.todos("ingresos_depositos"):
                if d.get("estado") == "vigente":
                    for cid in dict.fromkeys(p.get("comprobante_id") for p in d.get("partes") or []):
                        idx.setdefault(cid, []).append(d)
            return idx
        return self._indice("depositos_de", armar).get(str(comprobante_id)) or []

    def movimientos_de_clave(self, clave: str) -> set:
        """Movimientos del banco que ya tienen reservada esa clave."""
        def armar():
            idx: dict[str, set] = {}
            for m in self.todos("bancos_movimientos"):
                for k in m.get("claves") or []:
                    idx.setdefault(k, set()).add(m["_id"])
            return idx
        return self._indice("claves", armar).get(clave) or set()


def de(cache: dict | None) -> Lote | None:
    return cache.get("lote") if cache else None


def leer(cache: dict | None, coleccion, oid: ObjectId | None, campos: dict | None = None) -> dict | None:
    """`find_one` por _id: desde el lote si la pantalla lo tiene; si no, desde la base."""
    lote = de(cache)
    return lote.por_id(coleccion.name, oid) if lote else coleccion.find_one({"_id": oid}, campos)
