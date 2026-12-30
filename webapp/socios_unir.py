"""Fichas de socio duplicadas: detectarlas y unirlas en una sola.

Una persona cargada dos veces (por ejemplo IPIDET-0168 e IPIDET-0168-B, de una importación antigua del Excel)
rompe la página web —un correo en dos fichas activas no se reconoce como socio— y parte su historial de pagos.

`unir(conservar, duplicado)`:
- pasa a la ficha que se conserva todo lo que apunta a la duplicada: pagos, comprobantes, eventos, Zoom, consejo,
  órdenes de la web, correos de la cola, Público, postulaciones, crédito y foto (R8: por member_id, sin inferir);
- por período queda UN pago: el que tiene información (pagado, cuotas, parciales, comprobante, fecha, medio o el
  valor original del Excel) sobre uno recién generado sin nada. Si los dos tienen información distinta, no une:
  se corrige primero en Cobranzas;
- completa los campos vacíos de la ficha, suma correos, notas y comentarios;
- guarda una copia completa de la ficha y los pagos descartados en `members_unidos` (se puede revisar o deshacer a
  mano) y recién entonces borra la duplicada.
No cambia el estado de ningún pago (R3): solo decide cuál de los dos documentos queda.
"""
from datetime import datetime, timezone

from bson import ObjectId

from webapp import db as pdb

_db = pdb._db
unidos_col = _db.members_unidos

# Campos de la ficha que se completan desde la duplicada si en la conservada están vacíos.
_COMPLETAR = ("titulo", "centro_trabajo", "celular", "ubicacion", "tipo_socio", "dni", "wp_user_id", "fecha_ingreso",
              "fecha_nacimiento", "linkedin", "sexo", "empresa_id", "foto_at", "foto_origen")
# Pago «vacío»: solo lo que pone generar_cobros_periodo.
_SIN_INFO = {"_id", "member_id", "periodo", "producto_id", "estado", "created_at", "updated_at"}


def _info(p: dict) -> bool:
    """El pago tiene algo que no se puede perder."""
    if p.get("estado") not in ("debe", None, ""):
        return True
    return any(v not in (None, "", [], False) for k, v in p.items() if k not in _SIN_INFO)


def _referencias_a_pago(pid: str) -> int:
    return (_db.comprobantes.count_documents({"items.payment_id": pid})
            + _db.web_ordenes.count_documents({"$or": [{"payment_id": pid}, {"items.payment_id": pid}]})
            + _db.facturas_credito.count_documents({"payment_ids": pid}))


def posibles(member_id: str) -> list[dict]:
    """Otras fichas que parecen la misma persona: mismo correo, mismo DNI o mismo nombre completo."""
    m = pdb.members_col.find_one({"member_id": member_id})
    if not m:
        return []
    correos = [(e.get("email") or "").strip().lower() for e in m.get("emails") or [] if e.get("email")]
    o: list[dict] = []
    if correos:
        o.append({"emails.email": {"$in": correos}})
    if (m.get("dni") or "").strip():
        o.append({"dni": m["dni"].strip()})
    if m.get("apellidos") and m.get("nombres"):
        o.append({"apellidos": {"$regex": f"^\\s*{pdb._re.escape(m['apellidos'].strip())}\\s*$", "$options": "i"},
                  "nombres": {"$regex": f"^\\s*{pdb._re.escape(m['nombres'].strip())}\\s*$", "$options": "i"}})
    if not o:
        return []
    salida = []
    for x in pdb.members_col.find({"member_id": {"$ne": member_id}, "$or": o},
                                  {"member_id": 1, "apellidos": 1, "nombres": 1, "estado": 1, "emails": 1, "dni": 1}):
        suyos = {(e.get("email") or "").strip().lower() for e in x.get("emails") or []}
        mismo_nombre = (x.get("apellidos") or "").strip().lower() == (m.get("apellidos") or "").strip().lower() \
            and (x.get("nombres") or "").strip().lower() == (m.get("nombres") or "").strip().lower()
        motivos = []
        if mismo_nombre:
            motivos.append("mismo nombre")
        if (m.get("dni") or "").strip() and x.get("dni") == m.get("dni"):
            motivos.append("mismo DNI")
        compartidos = sorted(suyos & set(correos))
        if compartidos:
            motivos.append("comparten " + ", ".join(compartidos))
        salida.append({"member_id": x["member_id"], "nombre": f"{x.get('apellidos', '')} {x.get('nombres', '')}".strip(),
                       "estado": x.get("estado", ""), "motivos": motivos,
                       # Mismo nombre o DNI = probablemente la misma persona; solo un correo en común = puede ser otra
                       "misma_persona": mismo_nombre or "mismo DNI" in motivos})
    return salida


def plan(conservar: str, duplicado: str) -> dict:
    """Qué haría la unión, sin escribir nada: {pagos: [...], conflictos: [...]}"""
    if conservar == duplicado:
        raise ValueError("Elige otra ficha.")
    a = pdb.members_col.find_one({"member_id": conservar})
    b = pdb.members_col.find_one({"member_id": duplicado})
    if not a or not b:
        raise ValueError("Alguna de las dos fichas ya no existe.")
    pa = {p["periodo"]: p for p in pdb.payments_col.find({"member_id": conservar})}
    pb = {p["periodo"]: p for p in pdb.payments_col.find({"member_id": duplicado})}
    pagos, conflictos = [], []
    for per in sorted(set(pa) | set(pb)):
        x, y = pa.get(per), pb.get(per)
        if not x or not y:
            pagos.append({"periodo": per, "queda": "conservada" if x else "duplicada", "borra": None,
                          "estado": (x or y).get("estado")})
            continue
        ix, iy = _info(x), _info(y)
        if ix and iy and (x.get("estado") != y.get("estado") or y.get("cuotas") or y.get("pagos_parciales")
                          or y.get("comprobante_id") or _referencias_a_pago(str(y["_id"]))):
            conflictos.append(f"{per}: aquí «{x.get('estado')}» y en {duplicado} «{y.get('estado')}»")
            continue
        queda, borra = (y, x) if (iy and not ix) else (x, y)
        if _referencias_a_pago(str(borra["_id"])):
            conflictos.append(f"{per}: el pago que sobra tiene comprobantes u órdenes vinculadas")
            continue
        pagos.append({"periodo": per, "queda": "duplicada" if queda is y else "conservada", "borra": str(borra["_id"]),
                      "estado": queda.get("estado")})
    return {"a": a, "b": b, "pagos": pagos, "conflictos": conflictos}


def unir(conservar: str, duplicado: str, usuario: str) -> dict:
    p = plan(conservar, duplicado)
    if p["conflictos"]:
        raise ValueError("No se unieron: los pagos no coinciden (" + "; ".join(p["conflictos"])
                         + "). Corrige el pago que no corresponde en Cobranzas y vuelve a intentarlo.")
    a, b = p["a"], p["b"]
    ahora = datetime.now(timezone.utc)
    borrar = [ObjectId(x["borra"]) for x in p["pagos"] if x["borra"]]
    unidos_col.insert_one({"conservada": conservar, "duplicada": duplicado, "ficha": b, "usuario": usuario,
                           "pagos_descartados": list(pdb.payments_col.find({"_id": {"$in": borrar}})), "fecha": ahora})
    pdb.payments_col.delete_many({"_id": {"$in": borrar}})
    pdb.payments_col.update_many({"member_id": duplicado}, {"$set": {"member_id": conservar}})

    # Todo lo que apunta a la ficha duplicada pasa a la conservada (por FK).
    simple = [("comprobantes", "destinatario_id"), ("consejo_directivo", "member_id"), ("web_ordenes", "member_id"),
              ("correos", "member_id"), ("correos", "posible_member_id"), ("publico", "member_id"),
              ("postulantes", "member_id"), ("pendientes", "member_id")]
    for col, campo in simple:
        _db[col].update_many({campo: duplicado}, {"$set": {campo: conservar}})
    for col, arreglo in (("comprobantes", "socios"), ("facturas_credito", "socios")):
        _db[col].update_many({arreglo: duplicado}, {"$set": {f"{arreglo}.$[x]": conservar}}, array_filters=[{"x": duplicado}])
    for col, arreglo in (("comprobantes", "items"), ("eventos_ipidet", "inscritos"), ("eventos_ipidet", "zoom_registrants"),
                         ("web_ordenes", "items")):
        _db[col].update_many({f"{arreglo}.member_id": duplicado}, {"$set": {f"{arreglo}.$[x].member_id": conservar}},
                             array_filters=[{"x.member_id": duplicado}])
    if not _db.members_fotos.find_one({"member_id": conservar}):
        _db.members_fotos.update_one({"member_id": duplicado}, {"$set": {"member_id": conservar}})
    _db.members_fotos.delete_many({"member_id": duplicado})

    # Ficha: completa vacíos, suma correos (sin repetir; el principal sigue siendo el de la conservada), notas y comentarios.
    cambios = {k: b[k] for k in _COMPLETAR if b.get(k) not in (None, "") and a.get(k) in (None, "")}
    if "celular" in cambios and b.get("celular_malo"):
        cambios["celular_malo"] = b["celular_malo"]
    correos = list(a.get("emails") or [])
    vistos = {(e.get("email") or "").strip().lower() for e in correos}
    for e in b.get("emails") or []:
        if (e.get("email") or "").strip().lower() not in vistos:
            correos.append({**e, "principal": False})
            vistos.add((e.get("email") or "").strip().lower())
    cambios["emails"] = correos
    notas = [n for n in ((a.get("notas") or "").strip(), (b.get("notas") or "").strip()) if n]
    cambios["notas"] = " | ".join(dict.fromkeys(notas))
    resumen = ", ".join(f"{x['periodo']} {x['estado']}" for x in p["pagos"]) or "sin pagos"
    comentario = {"_id": ObjectId(), "fecha": datetime.now().strftime("%Y-%m-%d %H:%M"),
                  "texto": f"Se unió la ficha duplicada {duplicado} ({usuario}). Pagos que quedan: {resumen}."}
    pdb.members_col.update_one({"member_id": conservar}, {
        "$set": cambios, "$push": {"comentarios": {"$each": list(b.get("comentarios") or []) + [comentario]}}})
    pdb.members_col.delete_one({"member_id": duplicado})
    return {"pagos": p["pagos"], "completados": sorted(k for k in cambios if k not in ("emails", "notas"))}
