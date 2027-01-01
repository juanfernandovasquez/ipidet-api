"""Medios de pago de la web, configurables en /sitio/metodos.

Hoy todos son manuales: la persona paga fuera de la web, informa su operación y el equipo confirma.

PASARELAS es la estructura para cobrar con tarjeta más adelante (decisión del usuario, 2026-11-22:
Niubiz se integra después). Al integrarla:
  1. implementar la creación del cobro y la verificación firmada del servidor de la pasarela;
  2. guardar su referencia en `web_ordenes.pasarela {proveedor, referencia}`;
  3. confirmar SIEMPRE con `ordenes.confirmar()`, el único camino que toca Cobranzas;
  4. recién entonces poner `disponible: True`.
La web nunca pide ni guarda números de tarjeta.
"""
import re
import uuid

from config import catalogos
from config.mongo_client import db

TIPOS = {
    "deposito":   "Transferencia o depósito bancario",
    "recaudacion": "Cuenta recaudadora (pago con DNI o RUC)",
    "yape":       "Yape",
    "plin":       "Plin",
    "billetera":  "Otra billetera digital",
    "presencial": "Pago presencial",
    "otro":       "Otro medio manual",
}
PASARELAS = {
    "niubiz": {"nombre": "Niubiz (tarjetas)", "disponible": False, "nota": "Estructura lista. Falta la integración."},
}
BILLETERAS = ("yape", "plin", "billetera")   # se pagan a un celular, con QR opcional

# Palabra con que se reconoce cada forma de pago de la página web en el catálogo `medios_pago` (Configuración)
_PALABRA_MEDIO = {"tarjeta": "niubiz", "deposito": "transferencia", "recaudacion": "recaudaci",
                  "yape": "yape", "plin": "plin"}
_MEDIO_POR_DEFECTO = {"tarjeta": "Niubiz", "deposito": "Transferencia bancaria",
                      "recaudacion": "Recaudación - BCP", "yape": "Yape", "plin": "Plin",
                      "billetera": "Billetera digital"}


def medio_de_catalogo(tipo: str) -> str:
    """El medio de pago con que queda en Cobranzas, Comprobantes y Bancos un pago hecho en la página web: el valor del
    catálogo `medios_pago` que corresponde a su forma de pago (R10). Así todo el sistema usa el mismo nombre y las
    listas de medios lo reconocen (decisión del usuario, 2026-12-23: «todo tiene que ser un ecosistema»)."""
    from config import catalogos
    palabra = _PALABRA_MEDIO.get(tipo or "")
    catalogo = catalogos.get_catalogo("medios_pago") or []
    if palabra:
        hallado = next((m for m in catalogo if palabra in str(m).lower()), None)
        if hallado:
            return hallado
    return _MEDIO_POR_DEFECTO.get(tipo or "", "")
MONEDAS = {"PEN": "Soles", "USD": "Dólares"}
PARA = {"eventos": "Eventos", "cuotas": "Cuotas de socios"}
_ID = "sitio_metodos_pago"


def todos() -> list[dict]:
    return catalogos._cached(_ID, lambda: (db.config.find_one({"_id": _ID}) or {}).get("valores") or [])


def disponibles(para: str) -> list[dict]:
    """Medios activos para «eventos» o «cuotas». Los cobros de la web son en soles."""
    return [m for m in todos()
            if m.get("activo") and m.get("tipo") in TIPOS and m.get("moneda") == "PEN" and para in (m.get("para") or [])]


def por_id(metodo_id: str) -> dict | None:
    return next((m for m in todos() if m.get("id") == metodo_id), None)


def validar(datos: dict) -> dict:
    """Devuelve el medio limpio o lanza ValueError."""
    t = lambda k, n=120: re.sub(r"\s+", " ", str(datos.get(k) or "")).strip()[:n]  # noqa: E731
    m = {
        "tipo": t("tipo"), "nombre": t("nombre", 80), "banco": t("banco", 80), "titular": t("titular", 160),
        "moneda": t("moneda") or "PEN", "numero": t("numero", 40), "cci": re.sub(r"[\s-]", "", t("cci", 40)),
        "instrucciones": str(datos.get("instrucciones") or "").strip()[:600],
        "para": [p for p in datos.get("para") or [] if p in PARA],
        "activo": bool(datos.get("activo")),
        # Solo cuenta recaudadora: con qué nombres se busca en el banco. Quien paga se identifica con su DNI o RUC.
        "convenio": t("convenio", 80), "servicio": t("servicio", 80),
        "qr_id": str(datos.get("qr_id") or "") if re.fullmatch(r"[0-9a-f]{24}", str(datos.get("qr_id") or "")) else "",
    }
    if m["tipo"] not in TIPOS:
        raise ValueError("Elige un tipo de medio de pago disponible.")
    if not m["nombre"]:
        raise ValueError("Falta el nombre que verá la persona.")
    if m["moneda"] not in MONEDAS:
        raise ValueError("Moneda no válida.")
    if m["numero"] and not re.fullmatch(r"[0-9 +-]{5,40}", m["numero"]):
        raise ValueError("El número solo puede tener dígitos, espacios y guiones.")
    if m["cci"] and not re.fullmatch(r"\d{20}", m["cci"]):
        raise ValueError("El CCI debe tener 20 dígitos.")
    if m["tipo"] == "deposito" and not ((m["numero"] or m["cci"]) and m["banco"] and m["titular"]):
        raise ValueError("Un depósito necesita banco, titular y número de cuenta o CCI.")
    if m["tipo"] == "recaudacion" and not (m["banco"] and m["convenio"] and m["servicio"]):
        raise ValueError("La cuenta recaudadora necesita el banco, la empresa que se busca en «Empresas varias» y el nombre de la cuenta.")
    if m["tipo"] in BILLETERAS and not (m["numero"] and m["titular"]):
        raise ValueError(f"{TIPOS[m['tipo']]} necesita el celular y el nombre del titular que verá quien paga.")
    if not m["para"]:
        raise ValueError("Marca si sirve para eventos, para cuotas o para ambos.")
    return m


def guardar(datos: dict, metodo_id: str = "") -> dict:
    m = validar(datos)
    lista = [dict(x) for x in todos()]
    pos = next((n for n, x in enumerate(lista) if metodo_id and x.get("id") == metodo_id), None)
    if metodo_id and pos is None:
        raise ValueError("Ese medio de pago ya no existe.")
    m["id"] = metodo_id or uuid.uuid4().hex[:10]
    if pos is None:
        lista.append(m)
    else:
        lista[pos] = m
    db.config.replace_one({"_id": _ID}, {"_id": _ID, "valores": lista}, upsert=True)
    catalogos.invalidar()
    return m


def datos_cuentas() -> list[dict]:
    """Cuentas activas para mostrar: {titulo, titular, filas: [(etiqueta, valor)]}. Única lectura para correos y el agente."""
    salida = []
    for m in todos():
        if not m.get("activo"):
            continue
        titulo, filas = m.get("nombre") or TIPOS.get(m.get("tipo"), ""), []
        if m.get("tipo") == "recaudacion":
            filas += [("Empresas varias", m.get("convenio")), ("Cuenta", m.get("servicio")),
                      ("Código de usuario", "DNI (para boleta) o RUC (para factura)")]
        filas += [("Banco", m.get("banco") if (m.get("banco") or "").lower() not in titulo.lower() else ""), ("Celular" if m.get("tipo") in BILLETERAS else "N.º de cuenta", m.get("numero")), ("CCI", m.get("cci")),
                  ("Moneda", "Dólares" if m.get("moneda") == "USD" else "")]
        salida.append({"titulo": titulo, "titular": m.get("titular") or "",
                       "filas": [(k, v) for k, v in filas if v]})
    return salida


def texto_cuentas() -> list[str]:
    """Las mismas cuentas, una línea por cuenta (para el agente de correos)."""
    return [" · ".join([c["titulo"]] + [f"{k}: {v}" for k, v in c["filas"] + ([("Titular", c["titular"])] if c["titular"] else [])])
            for c in datos_cuentas()]


def eliminar(metodo_id: str) -> None:
    db.config.update_one({"_id": _ID}, {"$pull": {"valores": {"id": metodo_id}}})
    catalogos.invalidar()
