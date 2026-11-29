"""
migrate_egresos_hoja.py — Pasa a Finanzas → Egresos la hoja «INGRESOS Y EGRESOS» (pestaña EGRESOS).

Los datos de la hoja NO van en el repositorio (tienen cuentas de proveedores): se leen de un JSON con una fila por egreso,
en este orden de columnas:
  id, fecha_registro, fecha_documento, concepto, moneda, monto_original, tipo_cambio, monto, id_documento, tipo_doc,
  archivo_nombre, proveedor, ruc_proveedor, banco, cci_proveedor, estado_del_pago, persona_a_reembolsar,
  correo_aprobacion («u0:<id de Gmail>» o texto), metodo_de_pago, cci_tercero

Cómo se copia (fiel a la hoja; lo dudoso queda en «Para revisar», nunca se corrige en silencio):
- N.º = el ID de la hoja. Estado: REALIZADO → pagado; PENDIENTE → aprobado (por pagar); EN REVISIÓN → por aprobar.
- Si en soles el monto pagado es menor que el monto original (500 → 460), la diferencia es la retención.
- Proveedor: el de la columna PROVEEDOR; y los recurrentes reconocibles por el concepto (Schreiber, COVESA, EPW), marcados
  `proveedor_auto`. Categoría: por palabras del concepto, marcada `categoria_auto` (la pantalla muestra «auto»).
- El nombre del archivo queda en `archivo_referencia` para enlazarlo luego al Drive.
Idempotente por `origen.fila`.
  python migrate_egresos_hoja.py ruta/egresos_hoja.json --probar
  python migrate_egresos_hoja.py ruta/egresos_hoja.json
"""
import json
import re
import sys
from datetime import date, datetime, timezone

from config.mongo_client import db
from webapp import egresos

PROBAR = "--probar" in sys.argv
ahora = datetime.now(timezone.utc)

TIPOS = {"RECIBOS POR HONORARIOS": "Recibo por honorarios", "FACTURA": "Factura", "FACTURA DEL EXTERIOR": "Factura del exterior",
         "TASA": "Tasa", "COMPROBANTE EGRESO": "Comprobante de egreso", "FOTO DEL GASTO POR APLICATIVO": "Foto del gasto por aplicativo",
         "CONTRATO DE PRÁCTICAS": "Contrato de prácticas", "ARCHIVO EXCEL": "Comprobante de egreso", "": ""}
ESTADOS = {"REALIZADO": "pagado", "PENDIENTE": "aprobado", "EN REVISIÓN": "registrado"}
# (palabras del concepto, categoría). El orden importa: un taxi al almacén es movilidad, no almacén.
CATEGORIAS = [
    (("TAXI", "CABIFY", "RAPPI", "MOVILIDAD", "ENVÍO DE LIBROS"), "Movilidad y mensajería"),
    (("PRACTICANTE",), "Prácticas"),
    (("ENTEL",), "Telefonía"),
    (("ZOOM", "GOOGLE", "CANVA", "NIUBIZ"), "Plataformas y suscripciones"),
    (("ILAD",), "Cuotas a instituciones"),
    (("REUNIÓN",), "Reuniones y representación"),
    (("COOLBOX", "EASY IMPORT", "POWER BANK", "BANDERA"), "Equipos y materiales"),
    (("SCHERIBER", "RENTA DE ESPACIO", "COVESA", "DEPOSEGURO"), "Oficina y almacén"),
    (("REGISTRAL", "NOTARI", "SUNARP", "COPIA LITERAL", "LEGALIZACION", "TOMA DE FIRMA", "COPIAS CERTIFICADAS",
      "RECTIFICACION", "TRAMITACIÓN", "TESTIMONIO"), "Trámites registrales y notariales"),
    (("SERVICIO CONTABLE", "SERVICIOS ADMINISTRATIVOS", "COORDINACIÓN", "REVISIÓN", "SERVICIO DE INSCRIPCIÓN", "LOGÍSTICO"),
     "Servicios profesionales"),
]
RECURRENTES = [("SCHERIBER", "Schreiber Business Center S.A.C."), ("RENTA DE ESPACIO", "COVESA PERU E.I.R.L."),
               ("CONTRATO CON COVESA", "COVESA PERU E.I.R.L."), ("SERVICIO CONTABLE", "EPW")]


def fecha(v: str) -> str:
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", (v or "").strip())
    return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat() if m else ""


def num(v: str) -> float:
    try:
        return round(float((v or "0").replace(",", "")), 4)
    except ValueError:
        return 0.0


def categoria(concepto: str) -> str:
    c = concepto.upper()
    return next((cat for palabras, cat in CATEGORIAS if any(p in c for p in palabras)), "Otros")


def proveedor_id(nombre: str, banco: str, cci: str, cache: dict) -> str:
    nombre = nombre.strip()
    if not nombre:
        return ""
    if nombre in cache:
        return cache[nombre]
    doc = db.proveedores.find_one({"nombre": nombre})
    if doc:
        cache[nombre] = str(doc["_id"])
        return cache[nombre]
    datos = {"nombre": nombre, "ruc": "", "banco": banco.strip().upper().replace("INTERBANK", "Interbank"), "cuenta": "", "cci": "",
             "email": "", "notas": "Creado al importar la hoja de egresos.", "created_at": ahora, "updated_at": ahora}
    digitos = re.sub(r"\D", "", cci)
    if len(digitos) == 20:
        datos["cci"] = digitos
    elif digitos:
        datos["cuenta"] = digitos
    if PROBAR:
        cache[nombre] = f"(nuevo {nombre})"
        return cache[nombre]
    cache[nombre] = str(db.proveedores.insert_one(datos).inserted_id)
    return cache[nombre]


def main() -> None:
    ruta = next(a for a in sys.argv[1:] if not a.startswith("--"))
    filas = json.load(open(ruta, encoding="utf-8"))
    cache: dict = {}
    resumen: dict = {}
    norm = lambda s: re.sub(r"\s+", "", s or "").upper()  # noqa: E731
    por_doc: dict = {}
    for f in filas:
        if norm(f[8]):
            por_doc.setdefault(norm(f[8]), []).append(f)
    for f in filas:
        (id_, f_reg, f_doc, concepto, moneda, m_orig, tc, monto, id_doc, tipo, archivo, prov, ruc, banco, cci,
         estado, reembolsar, correo, metodo, cci_t) = f
        if db.egresos.find_one({"origen.fila": int(id_)}, {"_id": 1}):
            resumen["ya importados"] = resumen.get("ya importados", 0) + 1
            continue
        usd = moneda.strip().upper().startswith("DOLAR")
        e = {"numero": int(id_), "concepto": concepto.strip(), "fecha_documento": fecha(f_doc), "fecha_registro": fecha(f_reg),
             "tipo_doc": TIPOS.get(tipo.strip().upper(), tipo.strip().title()), "numero_doc": re.sub(r"^([A-Z]+\d*)\s+(\d+)$", r"\g<1>-\g<2>", re.sub(r"\s*-\s*", "-", id_doc.strip())),
             "moneda": "USD" if usd else "PEN", "categoria": categoria(concepto), "categoria_auto": True,
             "archivos": [], "archivo_referencia": archivo.strip(), "reembolsar_a": reembolsar.strip().title(),
             "cci_tercero": re.sub(r"\D", "", cci_t), "medio_pago": metodo.strip().capitalize(), "evento_id": "",
             "estado": ESTADOS.get(estado.strip().upper(), "registrado"), "registrado_por": "hoja de egresos",
             "origen": {"hoja": "INGRESOS Y EGRESOS", "fila": int(id_)}, "created_at": ahora, "updated_at": ahora,
             "historial": [{"fecha": ahora, "accion": "importado de la hoja", "usuario": "migración", "detalle": f"fila {id_}"}]}
        notas = []
        if usd:
            e.update(monto_original=num(m_orig), tipo_cambio=num(tc), monto=round(num(m_orig) * num(tc), 2), retencion=0)
        else:
            original, pagado = num(m_orig) or num(monto), num(monto)
            e.update(monto_original=original, tipo_cambio=1, monto=round(original, 2),
                     retencion=round(original - pagado, 2) if 0 < pagado < original else 0)
            if e["retencion"]:
                notas.append(f"En la hoja: monto {original} y pagado {pagado}; la diferencia quedó como retención.")
        if e["estado"] != "registrado":
            e.update(aprobado_por="hoja de egresos (Katarzyna)", aprobado_at=ahora)
        m = re.fullmatch(r"u(\d):(\w+)", correo.strip())
        if m:
            e["correo_aprobacion"] = f"https://mail.google.com/mail/u/{m.group(1)}/#inbox/{m.group(2)}"
        elif correo.strip():
            notas.append(f"Aprobación: {correo.strip()}")
        pid = proveedor_id(prov, banco, cci, cache)
        if not pid:
            nombre = next((n for clave, n in RECURRENTES if clave in concepto.upper()), "")
            if nombre:
                pid = proveedor_id(nombre, "", "", cache)
                e["proveedor_auto"] = True
        e["proveedor_id"] = pid if not str(pid).startswith("(") else ""
        e["notas"] = "\n".join(notas)
        obs = egresos.observaciones_de(e)
        # Mismo N.º de comprobante con otro archivo (una factura con varias líneas comparte archivo y no se marca).
        # Los recibos por honorarios no: cada persona numera los suyos desde E001-1.
        if norm(id_doc) and e["tipo_doc"] != "Recibo por honorarios":
            otros = [g for g in por_doc.get(norm(id_doc), []) if g[0] != id_ and (not archivo.strip() or g[10].strip() != archivo.strip())]
            if otros:
                obs.append(f"El N.º de comprobante {id_doc.strip()} también está en el egreso N.º {', '.join(g[0] for g in otros)}.")
        if archivo and re.search(r"(?i)taxi", archivo) and not re.search(r"(?i)taxi|rappi|cabify|movilidad", concepto):
            obs.append(f"El archivo de la hoja («{archivo.strip()[:60]}») parece de otro gasto.")
        en_archivo = re.search(r"([A-Z]\d{3}-\d+)", archivo.upper().replace(" ", ""))
        if en_archivo and e["numero_doc"] and not en_archivo.group(1).replace("-", "").startswith(norm(e["numero_doc"]).replace("-", "")):
            obs.append(f"El archivo de la hoja es de otro comprobante ({en_archivo.group(1)[:12]}).")
        e["observaciones"] = obs
        resumen[e["estado"]] = resumen.get(e["estado"], 0) + 1
        if obs:
            resumen["para revisar"] = resumen.get("para revisar", 0) + 1
        if not PROBAR:
            db.egresos.insert_one(e)
    print("Haría:" if PROBAR else "Hecho:", resumen, "· proveedores:", list(cache))


if __name__ == "__main__":
    main()
