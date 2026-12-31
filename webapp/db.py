import re as _re
import time as _time_mod
import unicodedata as _unicodedata
from urllib.parse import quote as _quote, urlsplit as _urlsplit
from datetime import datetime, timezone, date as _date, timedelta as _timedelta
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from config import catalogos
from config.settings import DB_NAME
from webapp import forma_pago, tributos


def _sf(val, default: float = 0.0) -> float:
    """Conversión segura a float — devuelve default si el valor es inválido."""
    try:
        return float(val) if val not in (None, "", "None") else default
    except (ValueError, TypeError):
        return default


def _clean(obj):
    """Convierte ObjectId y datetime a tipos serializables por JSON."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    if isinstance(obj, ObjectId):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj

from webapp.mongo_client import db as _db

members_col = _db.members
payments_col = _db.payments
faqs_col = _db.faqs
companies_col = _db.companies
productos_col = _db.productos
comprobantes_col = _db.comprobantes
config_col = _db.config
publico_col = _db.publico
postulantes_col = _db.postulantes

redes_cuentas_col    = _db.redes_cuentas
redes_metricas_col   = _db.redes_metricas
redes_posts_col      = _db.redes_posts
redes_cronograma_col = _db.redes_cronograma

def get_medios_pago() -> list:
    return catalogos.get_catalogo("medios_pago")


def get_bancos() -> list:
    return catalogos.get_catalogo("bancos")


get_periodo_actual = catalogos.get_periodo_actual
get_periodo_anterior = catalogos.get_periodo_anterior
get_periodos = catalogos.get_periodos


def _periodo_o_actual(periodo: str | None) -> str:
    """None → período de trabajo. "" se respeta: en varios filtros significa «todos»."""
    return catalogos.get_periodo_actual() if periodo is None else periodo


# ── Stats ─────────────────────────────────────────────────────────────────────


def cuotas_vencidas() -> list[dict]:
    """Cuotas de fraccionamiento pendientes con vencimiento pasado: [{payment, cuota}] (Inicio)."""
    hoy = _date.today().isoformat()
    res = []
    for pmt in payments_col.find(
            {"cuotas": {"$elemMatch": {"estado": "pendiente", "fecha_venc": {"$lt": hoy, "$ne": None}}}},
            {"member_id": 1, "cuotas": 1}):
        for cuota in pmt.get("cuotas") or []:
            if cuota.get("estado") == "pendiente" and (cuota.get("fecha_venc") or "") and cuota["fecha_venc"] < hoy:
                res.append({"payment": pmt, "cuota": cuota})
    return res


def buscar_global(q: str, limite: int = 5) -> list:
    """Socios, público, empresas y comprobantes que coinciden con el texto."""
    q = q.strip()
    if len(q) < 2:
        return []
    rx = {"$regex": _re.escape(q), "$options": "i"}
    salida: list = []
    palabras = [{"$or": [{"apellidos": {"$regex": _re.escape(p), "$options": "i"}},
                         {"nombres": {"$regex": _re.escape(p), "$options": "i"}}]}
                for p in q.split()]
    socios = members_col.find(
        {"$or": [{"$and": palabras}, {"member_id": rx}, {"dni": rx}, {"emails.email": rx}]},
        {"member_id": 1, "apellidos": 1, "nombres": 1, "emails": 1, "estado": 1},
    ).limit(limite)
    for m in socios:
        correo = next((e["email"] for e in m.get("emails", []) if e.get("principal")), "")
        salida.append({"grupo": "Socio", "titulo": f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip(),
                       "detalle": " · ".join(x for x in (m["member_id"], "Retirado del padrón" if m.get("estado") != "activo" else "", correo) if x),
                       "url": f"/members/{m['member_id']}", "icono": "fa-solid fa-user"})
    for e in companies_col.find({"$or": [{"nombre": rx}, {"razon_social": rx}, {"ruc": rx}]},
                                {"nombre": 1, "ruc": 1}).limit(limite):
        salida.append({"grupo": "Empresa", "titulo": e.get("nombre", ""), "detalle": e.get("ruc") or "",
                       "url": f"/empresas?search={_quote(e.get('nombre', ''))}", "icono": "fa-solid fa-building"})
    for c in comprobantes_col.find({"$or": [{"numero": rx}, {"empresa": rx}]},
                                   {"numero": 1, "empresa": 1, "monto_total": 1}).sort("fecha_emision", -1).limit(limite):
        salida.append({"grupo": "Comprobante", "titulo": c.get("numero", ""), "detalle": c.get("empresa") or "",
                       "url": f"/comprobantes?search={_quote(c.get('numero', ''))}", "icono": "fa-solid fa-receipt"})
    for p in publico_col.find({"$or": [{"nombre": rx}, {"apellido": rx}, {"email": rx}]},
                              {"nombre": 1, "apellido": 1, "email": 1}).limit(limite):
        salida.append({"grupo": "Público", "titulo": f"{p.get('nombre', '')} {p.get('apellido', '')}".strip(),
                       "detalle": p.get("email") or "", "url": f"/publico/{p['_id']}",
                       "icono": "fa-solid fa-address-book"})
    for a in alianzas_col.find({"$or": [{"nombre": rx}, {"siglas": rx}]},
                               {"nombre": 1, "pais": 1}).limit(limite):
        salida.append({"grupo": "Alianza", "titulo": a.get("nombre", ""), "detalle": a.get("pais") or "",
                       "url": f"/alianzas?search={_quote(a.get('nombre', ''))}", "icono": "fa-solid fa-handshake"})
    for p in ponentes_col.find({"$or": [{"nombre": rx}, {"institucion": rx}]},
                               {"nombre": 1, "institucion": 1}).limit(limite):
        salida.append({"grupo": "Ponente", "titulo": p.get("nombre", ""), "detalle": p.get("institucion") or "",
                       "url": f"/ponentes?search={_quote(p.get('nombre', ''))}", "icono": "fa-solid fa-person-chalkboard"})
    return salida


# ── Members ───────────────────────────────────────────────────────────────────

def _push_or(query: dict, or_conditions: list) -> None:
    """Agrega una condición $or obligatoria sin pisar un $or existente."""
    new_clause = {"$or": or_conditions}
    if "$or" in query:
        query.setdefault("$and", []).extend([{"$or": query.pop("$or")}, new_clause])
    elif "$and" in query:
        query["$and"].append(new_clause)
    else:
        query["$or"] = or_conditions


def _con_correo(**campos) -> dict:
    return {"emails": {"$elemMatch": campos}}


_FILTRO_CORREO = {      # correo principal
    "habilitado": _con_correo(principal=True, estado="habilitado"),
    "rebotado":   _con_correo(principal=True, estado="rebotado"),
    "problema":   _con_correo(principal=True, estado={"$in": ["rebotado", "inhabilitado"]}),
    "sin_valido": {"emails": {"$not": {"$elemMatch": {"estado": "habilitado"}}}},     # ninguno sirve: hay que pedirle uno
    "sin_email":  {"emails.0": {"$exists": False}},
}
_FILTRO_CORREO_ALT = {  # los demás correos
    "con_alt":      _con_correo(principal={"$ne": True}),
    "alt_ok":       _con_correo(principal={"$ne": True}, estado="habilitado"),
    "alt_rebotado": _con_correo(principal={"$ne": True}, estado={"$in": ["rebotado", "inhabilitado"]}),
    "sin_alt":      {"emails": {"$not": {"$elemMatch": {"principal": {"$ne": True}}}}},
}


def get_members(search: str = "", estado: str = "", pago: str = "",
                ubicacion: str = "", wp: str = "", page: int = 1, per_page: int = 50,
                sort: str = "nombre", sort_dir: str = "asc",
                email_est: str = "", tiene_dni: str = "", tiene_celular: str = "",
                tipo_socio: str = "", alt_email_est: str = "", ingreso_web: str = ""):
    from pymongo import ASCENDING, DESCENDING
    query = {}
    if search:
        words = [w for w in search.split() if len(w) >= 2]
        if len(words) > 1:
            query["$and"] = [
                {"$or": [
                    {"apellidos": {"$regex": _re.escape(w), "$options": "i"}},
                    {"nombres":   {"$regex": _re.escape(w), "$options": "i"}},
                ]}
                for w in words
            ]
        else:
            query["$or"] = [
                {"apellidos":   {"$regex": _re.escape(search), "$options": "i"}},
                {"nombres":     {"$regex": _re.escape(search), "$options": "i"}},
                {"emails.email": {"$regex": _re.escape(search), "$options": "i"}},
                {"member_id":   {"$regex": _re.escape(search), "$options": "i"}},
                {"dni":         {"$regex": _re.escape(search), "$options": "i"}},
            ]
    # El padrón son los asociados activos: el retirado no aparece salvo que se pida («retirar» o «todos»)
    if estado != "todos":
        query["estado"] = estado or "activo"
    if ubicacion:
        query["ubicacion"] = {"$regex": f"^{_re.escape(ubicacion.strip())}$", "$options": "i"}
    if wp == "con":
        query["wp_user_id"] = {"$exists": True}
    elif wp == "sin":
        query["wp_user_id"] = {"$exists": False}

    periodo_actual = catalogos.get_periodo_actual()

    # Filtro por estado de pago del período de trabajo
    if pago:
        paying_ids = [
            p["member_id"] for p in
            payments_col.find({"periodo": periodo_actual, "estado": pago}, {"member_id": 1})
        ]
        if paying_ids:
            query["member_id"] = {"$in": paying_ids}
        else:
            return [], 0

    if tipo_socio == "sin_categoria":
        query["tipo_socio"] = {"$in": [None, ""]}
    elif tipo_socio:
        query["tipo_socio"] = tipo_socio

    # Correos: cada columna filtra lo que muestra (el principal o los alternos) y las dos se combinan.
    from webapp import conexion_web
    for cond in (_FILTRO_CORREO.get(email_est), _FILTRO_CORREO_ALT.get(alt_email_est), conexion_web.condicion(ingreso_web)):
        if cond:
            query.setdefault("$and", []).append(cond)

    if tiene_dni == "si":
        query["dni"] = {"$exists": True, "$nin": [None, ""]}
    elif tiene_dni == "no":
        query["dni"] = {"$in": [None, ""]}

    if tiene_celular in ("si", "no_sirve"):
        query["celular"] = {"$exists": True, "$nin": [None, ""]}
        query["celular_malo"] = {"$exists": tiene_celular == "no_sirve"}
    elif tiene_celular == "sin_valido":      # no tiene o el que tiene no sirve: hay que pedirle uno
        query.setdefault("$and", []).append({"$or": [{"celular": {"$in": [None, ""]}}, {"celular_malo": {"$exists": True}}]})
    elif tiene_celular == "no":
        query["celular"] = {"$in": [None, ""]}

    # Orden
    sort_key   = "apellidos" if sort == "nombre" else "member_id"
    sort_order = ASCENDING if sort_dir == "asc" else DESCENDING

    total = members_col.count_documents(query)
    skip = (page - 1) * per_page
    docs = list(members_col.find(query).sort(sort_key, sort_order).skip(skip).limit(per_page))

    # Estado de pago del período de trabajo
    member_ids = [d["member_id"] for d in docs]
    pago_map = {
        p["member_id"]: p
        for p in payments_col.find({"member_id": {"$in": member_ids}, "periodo": periodo_actual})
    }
    for d in docs:
        d["pago_actual"] = pago_map.get(d["member_id"], {})
    todas = conexion_web.cuentas([e.get("email") for d in docs for e in d.get("emails") or []])
    for d in docs:
        d["conexion_web"] = conexion_web.de_socio(d, todas)

    return [_clean(d) for d in docs], total


def get_members_export(search: str = "", estado: str = "", pago: str = "",
                       ubicacion: str = "", tipo_socio: str = "",
                       email_est: str = "", tiene_dni: str = "",
                       tiene_celular: str = "", alt_email_est: str = "", ingreso_web: str = "") -> list:
    """Igual que get_members pero sin paginación — devuelve todos los docs."""
    docs, _ = get_members(
        search=search, estado=estado, pago=pago, ubicacion=ubicacion,
        tipo_socio=tipo_socio, email_est=email_est,
        tiene_dni=tiene_dni, tiene_celular=tiene_celular,
        alt_email_est=alt_email_est, ingreso_web=ingreso_web,
        page=1, per_page=9999,
    )
    return docs


def _next_member_id() -> str:
    """Devuelve el siguiente IPIDET-XXXX disponible."""
    docs = members_col.find(
        {"member_id": {"$regex": r"^IPIDET-\d+$"}},
        {"member_id": 1},
    )
    nums = []
    for d in docs:
        try:
            nums.append(int(d["member_id"].split("-")[1]))
        except (IndexError, ValueError):
            pass
    return f"IPIDET-{(max(nums) + 1 if nums else 1):04d}"


def documento_de_socio(valor: str) -> str:
    """DNI de 8 dígitos o, si es extranjero, carné o pasaporte (6 a 12 letras o números, con al menos 9 si son solo
    números: así un DNI incompleto no pasa por otro documento). ValueError si falta o no es válido."""
    n = _re.sub(r"[^0-9A-Za-z]", "", str(valor or "")).upper()
    if not n:
        raise ValueError("Falta su DNI: todo socio nuevo se registra con su documento")
    if n == "00000000" or not (_re.fullmatch(r"[0-9]{8}|[0-9]{9,12}", n) or (_re.fullmatch(r"[0-9A-Z]{6,12}", n) and not n.isdigit())):
        raise ValueError("Revisa el documento: el DNI tiene 8 dígitos")
    return n


def create_member(
    apellidos: str,
    nombres: str,
    titulo: str = "",
    email: str = "",
    celular: str = "",
    centro_trabajo: str = "",
    ubicacion: str = "",
    fecha_ingreso: str = "",
    notas: str = "",
    periodo_actual: str | None = None,
    linkedin: str = "",
    extranjero: bool = False,
    categoria: str = "",
    cuota_desde: str | None = None,
    dni: str = "",
) -> str:
    """Crea un socio nuevo y su registro de pago del período actual. Devuelve el member_id.
    Todo socio nuevo entra con su documento (decisión del usuario, 2026-12-25); los anteriores pueden no tenerlo.
    La ubicación debe ser un departamento del Perú o, con `extranjero`, el país (ValueError si no). La categoría se
    fija aquí, al inscribirse: la elegida o, si no viene, la de su ubicación (Lima o extranjero = ordinario)."""
    dni = documento_de_socio(dni)
    ya = members_col.find_one({"dni": dni}, {"member_id": 1})
    if ya:
        raise ValueError(f"Ese documento ya es del socio {ya['member_id']}")
    linkedin = normalizar_linkedin(linkedin)
    ubicacion = normalizar_ubicacion(ubicacion, extranjero)
    categoria = (categoria or "").strip().lower() or categoria_al_inscribirse(ubicacion)
    # Primera cuota: el primer año que paga (quien ingresa en la Asamblea de fin de año paga desde el siguiente)
    cuota_desde = (cuota_desde or periodo_actual or "").strip()
    if not _re.fullmatch(r"\d{4}", cuota_desde):
        raise ValueError("Elige el año de su primera cuota.")
    if categoria and categoria not in CATEGORIA_CUOTA and categoria not in catalogos.get_valores_validos("tipos_socio"):
        raise ValueError("Elige la categoría de la lista.")
    periodo_actual = periodo_actual or catalogos.get_periodo_actual()
    member_id = _next_member_id()
    # Guard against race condition where two requests call _next_member_id() simultaneously
    if member_id != "IPIDET-?" and members_col.find_one({"member_id": member_id}, {"_id": 1}):
        return member_id
    emails = []
    if email.strip():
        emails = [{"email": email.strip().lower(), "estado": "habilitado", "principal": True}]

    fecha_ing = None
    if fecha_ingreso:
        try:
            fecha_ing = datetime.strptime(fecha_ingreso, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    members_col.insert_one({
        "member_id":       member_id,
        "apellidos":       apellidos.strip().upper(),
        "nombres":         nombres.strip().title(),
        "dni":             dni,
        "titulo":          titulo.strip(),
        "celular":         celular.strip(),
        "centro_trabajo":  centro_trabajo.strip(),
        "ubicacion":       ubicacion.strip(),
        "fecha_ingreso":   fecha_ing,
        "fecha_nacimiento": None,
        "estado":          "activo",
        "emails":          emails,
        "notas":           notas.strip(),
        "linkedin":        linkedin,
        "comentarios":     [],
        "created_at":      datetime.now(timezone.utc),
        **({"tipo_socio": categoria} if categoria else {}),
        "cuota_desde":     cuota_desde,
    })

    # Un cobro por cada año desde su primera cuota hasta el de trabajo (o solo el de su primera cuota, si es posterior)
    tipo = CATEGORIA_CUOTA.get(categoria) or _tipo_cuota(ubicacion)
    hasta = max(cuota_desde, periodo_actual)
    for per in sorted(set(catalogos.get_periodos_cobro()) | {cuota_desde}):
        if not (cuota_desde <= per <= hasta):
            continue
        pago = {"member_id": member_id, "periodo": per, "estado": "debe"}
        producto_id = _producto_cuota_id(per, tipo)
        if producto_id:
            pago["producto_id"] = producto_id
        payments_col.update_one({"member_id": member_id, "periodo": per}, {"$setOnInsert": pago}, upsert=True)
    catalogos.invalidar()

    return member_id


def correo_principal(socio: dict | None) -> str:
    """El correo para escribirle a un socio: el principal si está habilitado; si no, otro habilitado; si no, «».
    Única regla: nunca devuelve uno rebotado o inhabilitado."""
    habil = [e for e in (socio or {}).get("emails") or [] if e.get("estado") == "habilitado" and e.get("email")]
    return next((e["email"] for e in habil if e.get("principal")), habil[0]["email"] if habil else "")


def get_member(member_id: str) -> dict | None:
    doc = members_col.find_one({"member_id": member_id})
    if not doc:
        return None
    doc["payments"] = list(payments_col.find({"member_id": member_id}).sort("periodo", 1))
    return _clean(doc)


def detalle_comprobantes_de_pagos(payments: list[dict]) -> dict[str, list[dict]]:
    """Comprobantes de cada pago del socio, para la ficha: {payment_id: [entradas]}.

    Solo por FK (R8): `comprobante_id` del pago, de sus cuotas y de sus parciales, más los comprobantes
    cuyas líneas apuntan al pago (`items.payment_id`). Cada entrada dice de qué parte del pago es
    (pago, cuota n, parcial n) y trae solo las líneas de ese pago."""
    ids: set[str] = set()
    for p in payments:
        ids.update(x for x in [p.get("comprobante_id")]
                   + [c.get("comprobante_id") for c in p.get("cuotas") or []]
                   + [c.get("comprobante_id") for c in p.get("pagos_parciales") or []] if x)
    pay_ids = [str(p["_id"]) for p in payments]
    oids = [ObjectId(i) for i in ids if ObjectId.is_valid(i)]
    # Se trae si tiene XML, no el XML (pesa más que todo lo demás)
    comps = {str(c["_id"]): c for c in comprobantes_col.aggregate([
        {"$match": {"$or": [{"_id": {"$in": oids}}, {"items.payment_id": {"$in": pay_ids}}]}},
        {"$addFields": {"_con_xml": {"$ne": [{"$ifNull": ["$sunat_xml", ""]}, ""]}}},
        {"$project": {"xml_raw": 0, "sunat_xml": 0}}])}
    con_xml = {i for i, c in comps.items() if c.pop("_con_xml")}

    def entrada(comp_id: str | None, parte: str, pid: str, extra: dict) -> dict:
        c = comps.get(comp_id or "")
        if not c:
            return {"parte": parte, "comprobante": None, **extra}
        lineas = [i for i in c.get("items") or [] if i.get("payment_id") == pid]
        return {"parte": parte, **extra, "comprobante": {
            **_clean({k: v for k, v in c.items() if k != "items"}),
            "lineas": [_clean(i) for i in lineas],
            "num_lineas": len(c.get("items") or []),
            "tiene_xml": comp_id in con_xml,
        }}

    out: dict[str, list[dict]] = {}
    for p in payments:
        pid = str(p["_id"])
        lista: list[dict] = []
        vistos: set[str] = set()
        if p.get("comprobante_id") or p.get("num_comprobante"):
            lista.append(entrada(p.get("comprobante_id"), "Pago", pid, {
                "num_texto": p.get("num_comprobante") or "", "fecha_pago": p.get("fecha_pago") or ""}))
            vistos.add(p.get("comprobante_id") or "")
        for etiqueta, clave in (("Cuota", "cuotas"), ("Pago parcial", "pagos_parciales")):
            for c in p.get(clave) or []:
                if not (c.get("comprobante_id") or c.get("num_comprobante")):
                    continue
                lista.append(entrada(c.get("comprobante_id"), f"{etiqueta} {c.get('numero', '')}".strip(), pid, {
                    "num_texto": c.get("num_comprobante") or "", "fecha_pago": c.get("fecha_pago") or "",
                    "monto_parte": c.get("monto")}))
                vistos.add(c.get("comprobante_id") or "")
        # Comprobantes que apuntan al pago desde sus líneas, aunque el pago no los tenga anotados.
        for cid, c in comps.items():
            if cid not in vistos and any(i.get("payment_id") == pid for i in c.get("items") or []):
                lista.append(entrada(cid, "Pago", pid, {"num_texto": c.get("numero", ""), "fecha_pago": ""}))
        out[pid] = lista
    return out


def update_email_status(member_id: str, email: str, nuevo_estado: str):
    members_col.update_one(
        {"member_id": member_id, "emails.email": email},
        {"$set": {"emails.$.estado": nuevo_estado}},
    )
    if nuevo_estado in ("inhabilitado", "rebotado"):
        _maybe_promote_secondary(member_id)


def _maybe_promote_secondary(member_id: str):
    """Si el principal está inhabilitado/rebotado y hay un secundario habilitado, lo promueve."""
    member = members_col.find_one({"member_id": member_id}, {"emails": 1})
    if not member:
        return
    emails = member.get("emails") or []
    principal = next((e for e in emails if e.get("principal")), None)
    if not principal or principal.get("estado") == "habilitado":
        return
    candidate = next((e for e in emails if not e.get("principal") and e.get("estado") == "habilitado"), None)
    if candidate:
        set_email_principal(member_id, candidate["email"])


def set_email_principal(member_id: str, email: str):
    """Solo uno que funcione puede ser el principal: es a donde se le escribe."""
    if not members_col.find_one({"member_id": member_id, "emails": {"$elemMatch": {"email": email, "estado": "habilitado"}}}, {"_id": 1}):
        raise ValueError("Ese correo no está habilitado: habilítalo antes de hacerlo principal.")
    # Quita principal de todos, luego lo pone solo en el indicado
    members_col.update_one(
        {"member_id": member_id},
        {"$set": {"emails.$[].principal": False}},
    )
    members_col.update_one(
        {"member_id": member_id, "emails.email": email},
        {"$set": {"emails.$.principal": True}},
    )


_INVISIBLES = _re.compile("[\u200b-\u200f\u2060\ufeff\u00a0\\s]")   # llegan al pegar un correo desde Word o una web


def _correo_para_ficha(member_id: str, email: str, propios: list[dict]) -> str:
    """El correo limpio, listo para la ficha. ValueError si no es válido o ya está en esta ficha o en la de otro socio
    (compartido, la página web no sabría de quién es y no reconocería a ninguno)."""
    limpio = _INVISIBLES.sub("", email or "").lower()
    if members_col.find_one({"member_id": member_id, "asistente.email": limpio}, {"_id": 1}):
        raise ValueError(f"{limpio} es de su asistente. Con él entre sus correos, la página web la tomaría por el socio: "
                         "quítalo primero de «Asistente».")
    if not _re.fullmatch(r"[a-z0-9._%+'-]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}", limpio):
        raise ValueError(f"«{(email or '').strip()}» no es un correo válido.")
    if any((e.get("email") or "").strip().lower() == limpio for e in propios):
        raise ValueError(f"{limpio} ya está en esta ficha.")
    otro = members_col.find_one({"member_id": {"$ne": member_id}, "emails.email": _rx_email(limpio)},
                                {"member_id": 1, "apellidos": 1, "nombres": 1})
    if otro:
        raise ValueError(f"{limpio} ya está en la ficha de {otro.get('apellidos', '')}, {otro.get('nombres', '')} "
                         f"({otro['member_id']}). Elimínalo primero de esa ficha si no es suyo.")
    return limpio


def _con_principal(emails: list[dict]) -> list[dict]:
    """Un solo principal y, si se puede, que funcione (uno habilitado)."""
    actual = next((e for e in emails if e.get("principal")), None)
    if not actual or actual.get("estado") != "habilitado":
        actual = next((e for e in emails if e.get("estado") == "habilitado"), actual or (emails[0] if emails else None))
    return [{**e, "principal": e is actual} for e in emails]


def _guardar_emails(member_id: str, cambiar, extra: dict | None = None) -> list[dict]:
    """Lee los correos de la ficha, aplica `cambiar(lista) -> lista nueva` y guarda solo si nadie los cambió mientras."""
    for _ in range(3):
        m = members_col.find_one({"member_id": member_id}, {"emails": 1})
        if not m:
            raise ValueError("No se encontró al socio.")
        nuevos = _con_principal(cambiar([dict(e) for e in m.get("emails") or []]))
        filtro = {"_id": m["_id"], "emails": m["emails"] if "emails" in m else {"$exists": False}}
        if members_col.update_one(filtro, {"$set": {"emails": nuevos}, **(extra or {})}).matched_count:
            return nuevos
    raise ValueError("Los correos cambiaron mientras guardabas. Vuelve a intentarlo.")


def add_email(member_id: str, email: str) -> str:
    """Agrega un correo habilitado. Devuelve la dirección guardada; ValueError si no se puede."""
    guardado = ""

    def cambiar(emails):
        nonlocal guardado
        guardado = _correo_para_ficha(member_id, email, emails)
        return emails + [{"email": guardado, "estado": "habilitado", "principal": False}]
    _guardar_emails(member_id, cambiar)
    return guardado


def rename_email(member_id: str, old_email: str, new_email: str) -> str:
    """Corrige la dirección y conserva si es el principal. Es otra dirección: el rebote de la anterior ya no cuenta."""
    guardado = ""

    def cambiar(emails):
        nonlocal guardado
        i = next((n for n, e in enumerate(emails) if e.get("email") == old_email), None)
        if i is None:
            raise ValueError("Ese correo ya no está en la ficha.")
        guardado = _correo_para_ficha(member_id, new_email, emails[:i] + emails[i + 1:])
        e = {k: v for k, v in emails[i].items() if not k.startswith("bounce_")}
        emails[i] = {**e, "email": guardado, "estado": "habilitado" if e.get("estado") == "rebotado" else e.get("estado", "habilitado")}
        return emails
    _guardar_emails(member_id, cambiar)
    return guardado


def delete_email(member_id: str, email: str, usuario: str = "") -> dict:
    """Quita un correo de la ficha. Devuelve {principal, quedan}: el principal que queda ("" si ninguno).

    Si era el principal, pasa a serlo otro que funcione. Queda copia en `emails_eliminados` y un comentario. Con el mismo
    correo dos veces en la ficha, quita solo la repetición (se conserva la que funciona)."""
    quitado: dict = {}

    def cambiar(emails):
        iguales = [n for n, e in enumerate(emails) if e.get("email") == email]
        if not iguales:
            raise ValueError("Ese correo ya no está en la ficha.")
        malo = min(iguales, key=lambda n: (emails[n].get("estado") == "habilitado", bool(emails[n].get("principal"))))
        quitado.clear()
        quitado.update(emails.pop(malo))
        return emails
    quedan = _guardar_emails(member_id, cambiar)
    members_col.update_one({"member_id": member_id}, {"$push": {"emails_eliminados": {
        **quitado, "eliminado_at": datetime.now(timezone.utc), "eliminado_por": usuario}}})
    add_comentario(member_id, f"Se eliminó el correo {quitado.get('email')}.", usuario)
    return {"principal": next((e["email"] for e in quedan if e.get("principal")), ""), "quedan": len(quedan)}


def _rx_email(email: str) -> dict:
    return {"$regex": f"^{_re.escape(email.strip())}$", "$options": "i"}


def email_en_uso(email: str) -> bool:
    """¿Se le sigue escribiendo a esta dirección? (habilitada en algún socio o en Público)"""
    rx = _rx_email((email or "").strip().lower())
    return bool(members_col.find_one({"emails": {"$elemMatch": {"email": rx, "estado": "habilitado"}}}, {"_id": 1})
                or publico_col.find_one({"email": rx, "email_estado": {"$ne": "rebotado"}}, {"_id": 1}))


def registrar_rebote(email: str, tipo: str, motivo: str = "", origen: str = "", cambiar_principal: bool = True) -> dict:
    """Un correo no se pudo entregar a `email` (aviso de Gmail o webhook de Brevo).

    hard → el email del socio queda «rebotado» (no recibe comunicaciones) y, si era el principal, pasa a
    principal el siguiente habilitado; en Público la ficha queda con `email_estado: rebotado`.
    soft (buzón lleno) → el email sigue habilitado, pero si era el principal y el socio tiene otro
    habilitado, ese otro pasa a principal (salvo cambiar_principal=False). En Público solo se anota.
    Devuelve qué se tocó."""
    email = (email or "").strip().lower()
    res: dict = {"email": email, "tipo": tipo, "socios": [], "publico": []}
    if not email or tipo not in ("hard", "soft"):
        return res
    ahora = datetime.now(timezone.utc).isoformat()
    for m in members_col.find({"emails.email": _rx_email(email)}, {"member_id": 1, "emails": 1}):
        actual = next((e for e in m.get("emails") or [] if (e.get("email") or "").lower() == email), {})
        cambios = {"emails.$.bounce_type": tipo if not (tipo == "soft" and actual.get("bounce_type") == "hard") else "hard",
                   "emails.$.bounce_at": ahora, "emails.$.bounce_reason": motivo[:300],
                   "emails.$.bounce_origen": origen}
        if tipo == "hard":
            cambios["emails.$.estado"] = "rebotado"
        members_col.update_one({"member_id": m["member_id"], "emails.email": actual.get("email", email)},
                               {"$set": cambios, "$inc": {"emails.$.bounce_count": 1}})
        era_principal = bool(actual.get("principal"))
        nuevo = ""
        if tipo == "soft" and era_principal and cambiar_principal:
            # Buzón lleno: no se inhabilita (puede liberarse), pero se escribe al otro email si lo hay.
            otro = next((e for e in m.get("emails") or [] if e.get("estado") == "habilitado"
                         and (e.get("email") or "").lower() != email and e.get("bounce_type") != "soft"), None)
            if otro:
                set_email_principal(m["member_id"], otro["email"])
        if tipo == "hard" or era_principal:
            if tipo == "hard":
                _maybe_promote_secondary(m["member_id"])
            doc = members_col.find_one({"member_id": m["member_id"]}, {"emails": 1}) or {}
            p = next((e for e in doc.get("emails") or [] if e.get("principal")), {})
            nuevo = p.get("email", "") if p.get("estado") == "habilitado" and p.get("email", "").lower() != email else ""
        res["socios"].append({"member_id": m["member_id"], "era_principal": era_principal, "nuevo_principal": nuevo})
    for p in publico_col.find({"email": _rx_email(email)}, {"_id": 1, "email_estado": 1}):
        cambios = {"bounce_type": "hard" if tipo == "hard" or p.get("email_estado") == "rebotado" else "soft",
                   "bounce_at": ahora, "bounce_reason": motivo[:300], "bounce_origen": origen}
        if tipo == "hard":
            cambios["email_estado"] = "rebotado"
        publico_col.update_one({"_id": p["_id"]}, {"$set": cambios, "$inc": {"bounce_count": 1}})
        res["publico"].append(str(p["_id"]))
    if tipo == "hard":
        from webapp import asistentes
        asistentes.marcar_rebote(email)
    return res


def mark_email_bounce(email: str, bounce_type: str = "hard", reason: str = ""):
    """Compatibilidad: rebote informado por Brevo."""
    return registrar_rebote(email, bounce_type, reason, origen="brevo")


def restaurar_email_rebotado(email: str, member_id: str = "", prospecto_id: str = "") -> None:
    """Deshace un rebote (falso positivo): el email vuelve a recibir. No cambia cuál es el principal."""
    email = (email or "").strip().lower()
    quitar = {"bounce_type": "", "bounce_at": "", "bounce_reason": "", "bounce_origen": "", "bounce_count": ""}
    if member_id:
        members_col.update_one(
            {"member_id": member_id, "emails.email": _rx_email(email)},
            {"$set": {"emails.$.estado": "habilitado"},
             "$unset": {f"emails.$.{k}": "" for k in quitar}})
    if prospecto_id and ObjectId.is_valid(prospecto_id):
        publico_col.update_one({"_id": ObjectId(prospecto_id)},
                               {"$unset": {"email_estado": "", **quitar}})


def emails_publico_rebotados(emails: list[str]) -> set[str]:
    lista = [e.strip().lower() for e in emails if e]
    return {(p.get("email") or "").lower() for p in publico_col.find(
        {"email": {"$in": lista}, "email_estado": "rebotado"}, {"email": 1})}


def emails_publico_sin_avisos(emails: list[str]) -> set[str]:
    """Quienes no autorizaron (o retiraron) los avisos al registrarse en la web."""
    lista = [e.strip().lower() for e in emails if e]
    return {(p.get("email") or "").lower() for p in publico_col.find(
        {"email": {"$in": lista}, "sin_avisos": True}, {"email": 1})}


def get_bounced_emails() -> dict:
    """Rebotes registrados en socios y en Público, más recientes primero.

    Para cada socio dice si le queda un email que funcione (o hay que pedirle uno nuevo)."""
    socios = []
    for m in members_col.find({"emails.bounce_type": {"$exists": True}},
                              {"member_id": 1, "nombres": 1, "apellidos": 1, "estado": 1, "emails": 1}):
        emails = m.get("emails") or []
        principal = next((e for e in emails if e.get("principal")), {})
        valido = principal.get("email", "") if principal.get("estado") == "habilitado" else ""
        for e in emails:
            if not e.get("bounce_type"):
                continue
            socios.append({
                "member_id": m["member_id"], "nombres": m.get("nombres", ""), "apellidos": m.get("apellidos", ""),
                "estado_socio": m.get("estado", ""), "email": e.get("email", ""), "estado": e.get("estado", ""),
                "bounce_type": e.get("bounce_type"), "bounce_at": e.get("bounce_at", ""),
                "bounce_reason": e.get("bounce_reason", ""), "bounce_origen": e.get("bounce_origen", ""),
                "bounce_count": e.get("bounce_count", 1), "principal_valido": valido,
                "otros_validos": [x.get("email") for x in emails
                                  if x.get("estado") == "habilitado" and x.get("email") != valido],
            })
    publico = [{
        "_id": str(p["_id"]), "nombre": f"{p.get('nombre', '')} {p.get('apellido', '')}".strip(),
        "email": p.get("email", ""), "estado": p.get("estado", ""), "email_estado": p.get("email_estado", ""),
        "bounce_type": p.get("bounce_type"), "bounce_at": p.get("bounce_at", ""),
        "bounce_reason": p.get("bounce_reason", ""), "bounce_origen": p.get("bounce_origen", ""),
        "bounce_count": p.get("bounce_count", 1),
    } for p in publico_col.find({"bounce_type": {"$exists": True}})]
    socios.sort(key=lambda r: str(r["bounce_at"]), reverse=True)
    publico.sort(key=lambda r: str(r["bounce_at"]), reverse=True)
    return {"socios": socios, "publico": publico,
            "sin_email_valido": len({r["member_id"] for r in socios if not r["principal_valido"]})}


def add_comentario(member_id: str, texto: str, usuario: str = ""):
    comentario = {
        "id": str(ObjectId()),
        "texto": texto.strip(),
        "fecha": datetime.now(timezone.utc),
        **({"usuario": usuario} if usuario else {}),
    }
    members_col.update_one(
        {"member_id": member_id},
        {"$push": {"comentarios": comentario}},
    )


def delete_comentario(member_id: str, comentario_id: str):
    members_col.update_one(
        {"member_id": member_id},
        {"$pull": {"comentarios": {"id": comentario_id}}},
    )


def toggle_excluir_comunicaciones(member_id: str, excluir: bool):
    members_col.update_one(
        {"member_id": member_id},
        {"$set": {"excluir_comunicaciones": excluir}},
    )


def get_excluidos_comunicaciones() -> list:
    docs = list(members_col.find(
        {"excluir_comunicaciones": True},
        {"member_id": 1, "apellidos": 1, "nombres": 1, "emails": 1},
    ))
    result = []
    for m in docs:
        email = next(
            (e["email"] for e in m.get("emails", []) if e.get("principal")),
            next((e["email"] for e in m.get("emails", [])), ""),
        )
        result.append({
            "member_id": m["member_id"],
            "nombre": f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip(),
            "email": email,
        })
    return sorted(result, key=lambda x: x["nombre"])


def update_member_tipo_socio(member_id: str, tipo_socio: str):
    """Categoría de inscripción (alta desde Público o Postulantes): solo si la ficha aún no tiene una. Una categoría
    guardada no cambia por aquí: se cambia con `cambiar_categoria` (decisión explícita, con motivo)."""
    if tipo_socio not in CATEGORIA_CUOTA and tipo_socio not in catalogos.get_valores_validos("tipos_socio"):
        return
    members_col.update_one(
        {"member_id": member_id, "tipo_socio": {"$in": [None, ""]}},
        {"$set": {"tipo_socio": tipo_socio}},
    )


def update_member_dni(member_id: str, dni: str):
    members_col.update_one(
        {"member_id": member_id},
        {"$set": {"dni": dni}},
    )


def update_member_wp_user_id(member_id: str, wp_user_id: int | None):
    if wp_user_id:
        members_col.update_one({"member_id": member_id}, {"$set": {"wp_user_id": wp_user_id}})
    else:
        members_col.update_one({"member_id": member_id}, {"$unset": {"wp_user_id": ""}})


def normalizar_linkedin(valor: str | None) -> str:
    """Devuelve la URL limpia del perfil, "" si viene vacío. ValueError si no es de LinkedIn."""
    texto = (valor or "").strip()
    if not texto:
        return ""
    if not _re.match(r"^https?://", texto, _re.I):
        texto = "https://" + texto
    partes = _urlsplit(texto)
    host = (partes.hostname or "").lower()
    ruta = partes.path.rstrip("/")
    if not (host == "linkedin.com" or host.endswith(".linkedin.com")) or not ruta:
        raise ValueError("El LinkedIn debe ser un enlace de perfil, por ejemplo https://www.linkedin.com/in/nombre")
    return f"https://{host}{ruta}"


def update_member(member_id: str, fields: dict, usuario: str = "") -> None:
    """Edita la ficha. La ubicación (dónde vive hoy) se guarda como departamento o país (`extranjero`) y cambiarla no
    cambia la categoría ni la cuota. La categoría no se edita aquí (`cambiar_categoria`) ni el estado (`bajas`)."""
    if "linkedin" in fields:
        fields = {**fields, "linkedin": normalizar_linkedin(fields["linkedin"])}
    actual = members_col.find_one({"member_id": member_id}, {"ubicacion": 1, "cuota_desde": 1, "celular": 1}) or {}
    if "ubicacion" in fields:
        v = " ".join(str(fields.get("ubicacion") or "").split())
        # Lo guardado antes de esta regla se respeta mientras no lo cambien
        fields = {**fields, "ubicacion": v if v == (actual.get("ubicacion") or "") and v
                  else normalizar_ubicacion(v, bool(fields.get("extranjero")))}
    if "cuota_desde" in fields:
        cd = str(fields.get("cuota_desde") or "").strip()
        if cd and not _re.fullmatch(r"\d{4}", cd):
            raise ValueError("La primera cuota es un año (por ejemplo 2026).")
        fields = {**fields, "cuota_desde": cd}
    ALLOWED = {"apellidos", "nombres", "titulo", "centro_trabajo", "celular",
               "ubicacion", "dni", "cuota_desde",
               "fecha_ingreso", "fecha_nacimiento", "wp_user_id", "linkedin", "sexo"}
    update: dict = {}
    unset:  dict = {}
    for k, v in fields.items():
        if k not in ALLOWED:
            continue
        if k == "apellidos":
            update[k] = (v or "").strip().upper()
        elif k == "nombres":
            update[k] = (v or "").strip()
        elif k == "wp_user_id":
            if v:
                try:
                    update[k] = int(v)
                except (ValueError, TypeError):
                    pass
            else:
                unset[k] = ""
        else:
            update[k] = (v or "").strip() if isinstance(v, str) else v
    if "celular" in update and update["celular"] != (actual.get("celular") or "").strip():
        unset["celular_malo"] = ""      # la marca «no sirve» era del número anterior
    ops: dict = {}
    if update:
        ops["$set"] = update
    if unset:
        ops["$unset"] = unset
    if update.get("cuota_desde") == "":
        update.pop("cuota_desde")
        unset["cuota_desde"] = ""
        ops = {k: v for k, v in (("$set", update), ("$unset", unset)) if v}
    if ops:
        members_col.update_one({"member_id": member_id}, ops)
    if "ubicacion" in update and update["ubicacion"] != (actual.get("ubicacion") or ""):
        catalogos.invalidar()
    if update.get("cuota_desde") and update["cuota_desde"] != actual.get("cuota_desde"):
        aplicar_primera_cuota(member_id, usuario)


def marcar_celular(member_id: str, numero: str, sirve: bool, usuario: str = "") -> None:
    """Marca que el celular de la ficha no sirve (`celular_malo` {fecha, usuario}) o quita la marca. No borra el número;
    al cambiarlo, desde el panel o la página web, la marca se va sola (`update_member`)."""
    numero = (numero or "").strip()
    cambio = {"$unset": {"celular_malo": ""}} if sirve else {"$set": {"celular_malo": {"fecha": datetime.now(timezone.utc), "usuario": usuario}}}
    if not numero or not members_col.update_one({"member_id": member_id, "celular": {"$regex": rf"^\s*{_re.escape(numero)}\s*$"}}, cambio).matched_count:
        raise ValueError("El celular de la ficha cambió: vuelve a abrirla.")
    add_comentario(member_id, f"El celular {numero} {'sí funciona' if sirve else 'no sirve'}.", usuario)


def auto_set_wp_user_id(member_id: str, wp_user_id: int):
    """Guarda wp_user_id solo si el socio todavía no lo tiene. No pisa vínculos manuales."""
    members_col.update_one(
        {"member_id": member_id, "wp_user_id": {"$exists": False}},
        {"$set": {"wp_user_id": wp_user_id}},
    )


# ── Payments ──────────────────────────────────────────────────────────────────

# La ubicación de un socio es dónde vive hoy: un departamento del Perú (con su nombre oficial) o, si vive fuera, el
# país. Es geografía, no un dato de negocio editable. Solo decide la categoría AL INSCRIBIRSE (Lima o extranjero =
# ordinario; otro departamento = filial); después, mudarse no cambia la categoría ni la cuota (decisión del usuario,
# 2026-12-24).
DEPARTAMENTOS_PERU = (
    "Lima", "Amazonas", "Áncash", "Apurímac", "Arequipa", "Ayacucho", "Cajamarca", "Callao", "Cusco", "Huancavelica",
    "Huánuco", "Ica", "Junín", "La Libertad", "Lambayeque", "Loreto", "Madre de Dios", "Moquegua", "Pasco", "Piura",
    "Puno", "San Martín", "Tacna", "Tumbes", "Ucayali",
)
_ALIAS_DEPARTAMENTO = {"cuzco": "Cusco", "lima metropolitana": "Lima", "lima provincias": "Lima", "lima region": "Lima"}


def _clave_lugar(texto: str | None) -> str:
    import unicodedata
    t = unicodedata.normalize("NFD", (texto or "").strip().lower())
    return " ".join("".join(c for c in t if unicodedata.category(c) != "Mn").split())


_DEPARTAMENTO_POR_CLAVE = {**{_clave_lugar(d): d for d in DEPARTAMENTOS_PERU}, **_ALIAS_DEPARTAMENTO}


def departamento_de(texto: str | None) -> str:
    """El departamento del Perú con su nombre oficial si el texto es uno (sin importar tildes ni mayúsculas); si no, ""."""
    return _DEPARTAMENTO_POR_CLAVE.get(_clave_lugar(texto), "")


def normalizar_ubicacion(valor: str | None, extranjero: bool = False) -> str:
    """Ubicación lista para guardar: el departamento con su nombre oficial o, si vive en el extranjero, el país.
    ValueError si no es ninguna de las dos: una ciudad escrita a mano («Trujillo») se leería como extranjero y
    cobraría la cuota de Lima."""
    texto = " ".join((valor or "").split())
    if not texto:
        return ""
    dep = departamento_de(texto)
    if dep:
        return dep
    if _clave_lugar(texto) in ("peru", "el peru"):
        raise ValueError("Elige el departamento del Perú donde vive.")
    if extranjero:
        return texto[:60]
    raise ValueError(f"«{texto}» no es un departamento del Perú. Elige el departamento de la lista o, si vive fuera "
                     "del Perú, marca «Vive en el extranjero» y escribe el país.")


def partes_ubicacion(ubicacion: str | None) -> dict:
    """Para el formulario: {lugar: departamento | "extranjero" | "", pais}."""
    dep = departamento_de(ubicacion)
    if dep or not (ubicacion or "").strip():
        return {"lugar": dep, "pais": ""}
    return {"lugar": "extranjero", "pais": ubicacion.strip()}


# Departamentos que IPIDET cuenta como Lima (ordinario al inscribirse): Lima y el Callao (decisión del usuario, 2026-12-24)
DEPARTAMENTOS_LIMA = ("Lima", "Callao")


def sede_de(ubicacion: str | None) -> str:
    """«Lima», «Provincia», «Extranjero» o "" (sin ubicación) según la ubicación de la ficha. El Callao es Lima."""
    if not (ubicacion or "").strip():
        return ""
    dep = departamento_de(ubicacion)
    if dep in DEPARTAMENTOS_LIMA:
        return "Lima"
    return "Provincia" if dep else "Extranjero"


def _tipo_cuota(ubicacion: str | None) -> str:
    """Tipo de cuota que corresponde a una ubicación, para quien se inscribe: solo un departamento del Perú fuera de
    Lima paga la cuota de provincia. No decide la cuota de un socio inscrito: `tipo_cuota_de_socio`."""
    return "cuota_provincia" if sede_de(ubicacion) == "Provincia" else "cuota_anual"


CATEGORIA_CUOTA = {"ordinario": "cuota_anual", "filial": "cuota_provincia"}
CUOTA_CATEGORIA = {v: k for k, v in CATEGORIA_CUOTA.items()}


def categoria_al_inscribirse(ubicacion: str | None) -> str:
    """Ordinario (vive en Lima o en el extranjero) o filial (otro departamento) para quien se inscribe; "" sin ubicación."""
    sede = sede_de(ubicacion)
    return ("filial" if sede == "Provincia" else "ordinario") if sede else ""


def _ultimas_cuotas(member_ids: list | None = None) -> dict:
    """{member_id: tipo de la cuota anual de su período más reciente} (una consulta para todos)."""
    tipos = {str(p["_id"]): p["tipo"] for p in productos_col.find({"tipo": {"$in": list(catalogos.TIPOS_CUOTA)}}, {"tipo": 1})}
    q: dict = {"producto_id": {"$in": list(tipos)}}
    if member_ids is not None:
        q["member_id"] = {"$in": list(member_ids)}
    out: dict = {}
    for p in payments_col.find(q, {"member_id": 1, "periodo": 1, "producto_id": 1}).sort("periodo", -1):
        out.setdefault(p["member_id"], tipos[str(p["producto_id"])])
    return out


def tipo_cuota_de_socio(member: dict, ultima: str | None = None) -> str:
    """Cuota anual (Lima) o de provincia de un socio inscrito. La decide su categoría, que se fija al inscribirse y no
    cambia si se muda. Sin categoría guardada (pendiente del consolidado del usuario): la de su último año cobrado;
    si no tiene ninguno, la de su ubicación. `ultima`: el tipo de su última cuota, si ya se leyó."""
    cat = (member.get("tipo_socio") or "").strip().lower()
    if cat in CATEGORIA_CUOTA:
        return CATEGORIA_CUOTA[cat]
    if ultima is None and member.get("member_id"):
        ultima = _ultimas_cuotas([member["member_id"]]).get(member["member_id"], "")
    return ultima or _tipo_cuota(member.get("ubicacion"))


def categoria_socio(member: dict, pagos: list | None = None) -> dict:
    """Para la cabecera de la ficha: categoría, de dónde sale, dónde vive y si su cuota no cuadra. No escribe nada.
    La guardada manda; sin guardar se toma de su último cobro (y, si no tiene, de su ubicación) y se dice así.
    Vivir en otro lugar que el de su categoría no es un error: la categoría se fija al inscribirse."""
    tipos = {str(p["_id"]): p for p in productos_col.find({"tipo": {"$in": list(catalogos.TIPOS_CUOTA)}}, {"tipo": 1, "nombre": 1})}
    con_cuota = sorted((p for p in pagos or [] if str(p.get("producto_id") or "") in tipos),
                       key=lambda p: str(p.get("periodo") or ""), reverse=True)
    guardada = (member.get("tipo_socio") or "").strip().lower()
    if guardada in CATEGORIA_CUOTA:
        categoria, origen = guardada, ""
    elif con_cuota:
        categoria, origen = CUOTA_CATEGORIA[tipos[str(con_cuota[0]["producto_id"])]["tipo"]], "por su último cobro"
    else:
        categoria, origen = categoria_al_inscribirse(member.get("ubicacion")), "por su ubicación"
    avisos = []
    esperado = CATEGORIA_CUOTA.get(categoria)
    periodo = catalogos.get_periodo_actual()
    if guardada in CATEGORIA_CUOTA:
        for p in con_cuota:
            prod = tipos[str(p["producto_id"])]
            if str(p.get("periodo")) == periodo and prod["tipo"] != esperado:
                avisos.append(f"Su cuota {periodo} figura como «{prod.get('nombre')}», que no corresponde a un socio {categoria}.")
    return {"categoria": categoria, "origen": origen, "deducida": bool(origen) and bool(categoria),
            "sede": sede_de(member.get("ubicacion")), "lugar": (member.get("ubicacion") or "").strip(),
            "historial": member.get("categoria_historial") or [], "avisos": avisos}


def _producto_cuota_id(periodo: str, tipo: str) -> str | None:
    prod = productos_col.find_one({"tipo": tipo, "periodo": periodo, "activo": True}, {"_id": 1})
    return str(prod["_id"]) if prod else None


def motivo_no_ajustar_cuota(pago: dict, a_cargo: dict | None = None) -> str:
    """Por qué la cuota de un pago no se puede cambiar sola al cambiar la categoría del socio ("" = se puede).
    Solo se ajusta lo que aún no tiene dinero ni documento: lo pagado, lo fraccionado, lo cobrado en parte, lo que
    tiene comprobante o descuento, o lo que se paga en la web en este momento lo corrige una persona en Cobranzas."""
    if pago.get("estado") not in ("debe", "exonerado", "no_aplica", "retirar"):
        return "ya tiene pagos"
    if pago.get("cuotas") or pago.get("pagos_parciales") or pago.get("monto_total"):
        return "tiene cuotas o pagos a cuenta"
    if pago.get("comprobante_id") or pago.get("comprobante_emitido") or pago.get("descuento") or pago.get("en_acuerdo"):
        return "tiene comprobante, descuento o acuerdo"
    pid = str(pago.get("_id") or "")
    if (pagos_a_cargo_de_empresa() if a_cargo is None else a_cargo).get(pid):
        return "está en una factura al crédito de su empresa"
    if comprobantes_col.find_one({"items.payment_id": pid, "estado": {"$ne": "anulado"}}, {"_id": 1}):
        return "tiene un comprobante o borrador"
    if payments_col.database.web_ordenes.find_one(
            {"activa": True, "estado": {"$in": ["en_revision", "confirmando"]},
             "$or": [{"payment_id": pid}, {"items.payment_id": pid}]}, {"_id": 1}):
        return "tiene un pago de la página web por verificar"
    return ""


def primera_cuota_posterior(socio: dict | None, periodo: str) -> bool:
    """True si en ese período el socio aún no era socio: su primera cuota (`cuota_desde`) es de un año posterior.
    Sin primera cuota guardada (socios anteriores a la plataforma) no hay límite."""
    cd = str((socio or {}).get("cuota_desde") or "")
    return bool(cd) and str(periodo or "") < cd


def retirados_de(member_ids: list[str]) -> set[str]:
    """Cuáles de estos ya no son asociados (para lo que se preparó antes de su baja: campañas y envíos programados)."""
    ids = [i for i in member_ids if i]
    return {m["member_id"] for m in members_col.find({"member_id": {"$in": ids}, "estado": {"$ne": "activo"}}, {"member_id": 1})} if ids else set()


def fuera_del_padron(socio: dict | None, periodo: str) -> str:
    """Por qué ese año no le corresponde cuota por una baja: es posterior a su baja, o cae entre su baja y el año desde
    el que paga al volver («» = le corresponde)."""
    per = str(periodo or "")
    baja = str(((socio or {}).get("baja") or {}).get("fecha") or "")
    if baja and per > baja[:4]:
        return f"fue retirado del padrón el {baja[8:10]}/{baja[5:7]}/{baja[:4]}"
    for b in (socio or {}).get("bajas_anteriores") or []:
        if b.get("fecha") and b["fecha"][:4] < per < str((b.get("reingreso") or {}).get("desde") or ""):
            return f"estuvo de baja: al volver paga desde {b['reingreso']['desde']}"
    return ""


def aplicar_primera_cuota(member_id: str, usuario: str = "") -> dict:
    """Antes de la primera cuota no existe cobro: borra los cobros de esos años que no tienen dinero ni documento
    (copia en `payments_eliminados`) y avisa en la ficha los que sí tienen (se revisan en Cobranzas; Salud los lista).
    Devuelve {borrados: [periodo], con_datos: [periodo]}."""
    m = members_col.find_one({"member_id": member_id}, {"cuota_desde": 1}) or {}
    res: dict = {"borrados": [], "con_datos": []}
    if not m.get("cuota_desde"):
        return res
    a_cargo = pagos_a_cargo_de_empresa()
    for p in payments_col.find({"member_id": member_id, "periodo": {"$lt": m["cuota_desde"]}}):
        vacio = p.get("estado") in ("debe", catalogos.ESTADO_NO_APLICA_RETIRADO) and not motivo_no_ajustar_cuota(
            {**p, "estado": "debe"}, a_cargo) and not (p.get("fecha_pago") and p.get("estado") != catalogos.ESTADO_NO_APLICA_RETIRADO)
        if vacio:
            payments_col.database.payments_eliminados.insert_one(
                {**p, "_eliminado": {"motivo": f"antes de su primera cuota ({m['cuota_desde']})", "usuario": usuario,
                                     "fecha": datetime.now(timezone.utc)}})
            payments_col.delete_one({"_id": p["_id"]})
            res["borrados"].append(p.get("periodo"))
        else:
            res["con_datos"].append(p.get("periodo"))
    if res["borrados"] or res["con_datos"]:
        add_comentario(member_id, f"Primera cuota: {m['cuota_desde']}."
                       + (f" Se quitó el cobro de {', '.join(res['borrados'])} (aún no era socio)." if res["borrados"] else "")
                       + (f" Revisar en Cobranzas el cobro de {', '.join(res['con_datos'])}: es anterior a su primera "
                          "cuota y tiene datos." if res["con_datos"] else "")
                       + (f" · {usuario}" if usuario else ""))
        catalogos.invalidar()
    return res


def cambiar_categoria(member_id: str, categoria: str, motivo: str, desde: str, usuario: str = "") -> dict:
    """Única forma de cambiar (o definir por primera vez) la categoría de un socio: decisión explícita con motivo y
    desde qué período (decisión del usuario, 2026-12-24: se fija al inscribirse y mudarse no la cambia). Las cuotas de
    ese período en adelante que aún no tienen dinero ni documento toman la cuota de la nueva categoría; las demás se
    dejan y se avisan. No cambia estados (R3). Queda en `categoria_historial` y en los comentarios de la ficha.
    Devuelve {cambiadas: [texto], no_ajustables: [texto]}."""
    cat = (categoria or "").strip().lower()
    if cat not in CATEGORIA_CUOTA and cat not in catalogos.get_valores_validos("tipos_socio"):
        raise ValueError("Elige una categoría de la lista.")
    motivo = " ".join((motivo or "").split())[:300]
    if len(motivo) < 3:
        raise ValueError("Escribe el motivo del cambio de categoría.")
    desde = (desde or "").strip()
    if not _re.fullmatch(r"\d{4}", desde):
        raise ValueError("Elige desde qué año rige.")
    m = members_col.find_one({"member_id": member_id}, {"tipo_socio": 1})
    if not m:
        raise ValueError("Socio no encontrado.")
    anterior = (m.get("tipo_socio") or "").strip().lower()
    if anterior == cat:
        raise ValueError(f"Ya es {cat}.")
    members_col.update_one({"_id": m["_id"]}, {
        "$set": {"tipo_socio": cat},
        "$push": {"categoria_historial": {"de": anterior, "a": cat, "motivo": motivo, "desde": desde,
                                          "usuario": usuario, "fecha": datetime.now(timezone.utc)}}})
    res: dict = {"cambiadas": [], "no_ajustables": []}
    tipo = CATEGORIA_CUOTA.get(cat)
    if tipo:
        nombres = {str(p["_id"]): p for p in productos_col.find({"tipo": {"$in": list(catalogos.TIPOS_CUOTA)}},
                                                                {"nombre": 1, "tipo": 1})}
        a_cargo = pagos_a_cargo_de_empresa()
        for p in payments_col.find({"member_id": member_id, "periodo": {"$gte": desde}}).sort("periodo", 1):
            actual = nombres.get(str(p.get("producto_id") or ""))
            if (p.get("producto_id") and not actual) or (actual and actual["tipo"] == tipo):
                continue   # otro producto (no es la cuota anual) o ya es la cuota que corresponde
            nuevo = _producto_cuota_id(str(p.get("periodo") or ""), tipo)
            if not nuevo:
                continue
            antes = actual["nombre"] if actual else "sin producto"
            falta = motivo_no_ajustar_cuota(p, a_cargo)
            if falta:
                res["no_ajustables"].append(f"{p.get('periodo')}: sigue como «{antes}» ({falta})")
                continue
            payments_col.update_one({"_id": p["_id"], "producto_id": p.get("producto_id")}, {"$set": {"producto_id": nuevo}})
            res["cambiadas"].append(f"{p.get('periodo')}: «{antes}» → «{nombres[nuevo]['nombre']}»")
    texto = (f"Categoría: {anterior or 'sin definir'} → {cat} desde {desde}. Motivo: {motivo}."
             + (" Cuotas: " + "; ".join(res["cambiadas"]) + "." if res["cambiadas"] else "")
             + (" Revisar en Cobranzas: " + "; ".join(res["no_ajustables"]) + "." if res["no_ajustables"] else ""))
    add_comentario(member_id, texto + (f" · {usuario}" if usuario else ""))
    catalogos.invalidar()
    return res


def generar_cobros_periodo(periodo: str) -> dict:
    """Crea registros 'debe' para todos los socios activos sin registro en ese período."""
    producto_por_tipo = {t: _producto_cuota_id(periodo, t) for t in catalogos.TIPOS_CUOTA}

    activos = [m for m in members_col.find({"estado": "activo"}, {"member_id": 1, "ubicacion": 1, "tipo_socio": 1, "cuota_desde": 1, "bajas_anteriores": 1})
               if not primera_cuota_posterior(m, periodo) and not fuera_del_padron(m, periodo)]   # antes de su primera cuota no existe cobro
    ultimas = _ultimas_cuotas()
    existentes = {
        p["member_id"]
        for p in payments_col.find({"periodo": periodo}, {"member_id": 1})
    }
    faltantes = [m for m in activos if m["member_id"] not in existentes]
    creados = 0
    ya_existian = len(existentes)
    for m in faltantes:
        prod_id = producto_por_tipo[tipo_cuota_de_socio(m, ultimas.get(m["member_id"], ""))]
        doc: dict = {"member_id": m["member_id"], "periodo": periodo, "estado": "debe"}
        if prod_id:
            doc["producto_id"] = prod_id
        result = payments_col.update_one(
            {"member_id": m["member_id"], "periodo": periodo},
            {"$setOnInsert": doc},
            upsert=True,
        )
        if result.upserted_id:
            creados += 1
        else:
            ya_existian += 1
    catalogos.invalidar()
    return {"creados": creados, "ya_existian": ya_existian, "total_activos": len(activos)}


def _cumple_estado(pago: dict | None, filtro: str, a_cargo: dict | None = None) -> bool:
    """Filtro de estado de un período: un estado, «con_deuda», «a_cargo_empresa» o «sin_registro»."""
    if not filtro:
        return True
    if filtro == "sin_registro":
        return pago is None
    if pago is None:
        return False
    if filtro == "con_deuda":
        return pago.get("estado") in catalogos.ESTADOS_CON_DEUDA
    if filtro == "a_cargo_empresa":
        return a_cargo_de_empresa(pago, a_cargo) is not None
    return pago.get("estado") == filtro


def pagos_a_cargo_de_empresa() -> dict[str, dict]:
    """{payment_id: {origen, id, numero, empresa}} de los pagos que salda una factura al crédito a una empresa que
    todavía no se cobra (comprobante al crédito), por FK (R8). Reemplaza al antiguo estado
    «por cobrar»: se calcula de la factura, así nunca queda desfasado. Caché de 60 s (`catalogos.invalidar`)."""
    def calcular() -> dict[str, dict]:
        out: dict[str, dict] = {}
        for c in comprobantes_col.find(
                {"tipo": {"$ne": "nota_credito"}, "estado": {"$nin": ["anulado", "pre_registrado"]},
                 "estado_credito": {"$ne": "cobrado"}, "anulado_por_nc": {"$ne": True},
                 "$or": [{"cuotas_credito.0": {"$exists": True}}, {"fecha_vencimiento": {"$nin": [None, ""]}}]},
                {"numero": 1, "empresa": 1, "items.payment_id": 1, "items.tipo_pago": 1, "items.nc_id": 1}):
            for it in c.get("items") or []:
                if it.get("payment_id") and it.get("tipo_pago") == "principal" and not it.get("nc_id"):
                    out[str(it["payment_id"])] = {"origen": "comprobante", "id": str(c["_id"]),
                                                  "numero": c.get("numero") or "", "empresa": c.get("empresa") or ""}
        return out
    return catalogos._cached("pagos_a_cargo_de_empresa", calcular)


def a_cargo_de_empresa(pago: dict | None, mapa: dict | None = None) -> dict | None:
    """La factura al crédito por cobrar con que una empresa debe este pago, si el pago todavía es deuda. Esa deuda
    se le cobra a la empresa: al socio no se le avisa ni se le ofrece pagarla (correos, página web, portal, agente)."""
    if not pago or pago.get("estado") not in catalogos.ESTADOS_CON_DEUDA:
        return None
    return (pagos_a_cargo_de_empresa() if mapa is None else mapa).get(str(pago.get("_id") or ""))


def factura_credito_sin_cobrar(pago: dict | None, mapa: dict | None = None) -> dict | None:
    """Para un pago que figura pagado: la factura al crédito que lo salda y que en Comprobantes sigue por cobrar
    (las dos partes no cuadran: o se cobró y falta marcar la factura, o el pago se marcó antes de tiempo)."""
    if not pago or pago.get("estado") != "pagado":
        return None
    return (pagos_a_cargo_de_empresa() if mapa is None else mapa).get(str(pago.get("_id") or ""))


def _tiene_comprobante(pago: dict) -> bool:
    return bool(pago.get("comprobante_emitido") or pago.get("comprobante_id"))


def _cumple_comprobante(pago: dict | None, filtro: str) -> bool:
    """«pendiente» = pagado y sin comprobante (lo que hay que emitir); «emitido» = con comprobante."""
    if not filtro:
        return True
    if pago is None:
        return False
    if filtro == "pendiente":
        return pago.get("estado") == "pagado" and not _tiene_comprobante(pago)
    return _tiene_comprobante(pago)


def periodo_siguiente_con_cobros() -> str:
    """El período posterior al de trabajo que ya tiene cobros («» si ninguno): la primera cuota de quien ingresa a fin
    de año y lo pagado por adelantado. Sin él, un socio nuevo ya pagado no aparecía en Cobranzas."""
    d = payments_col.find_one({"periodo": {"$gt": catalogos.get_periodo_actual()}}, {"periodo": 1}, sort=[("periodo", 1)])
    return str((d or {}).get("periodo") or "")


def get_conteos_cobranza(periodo_siguiente: str = "") -> dict[str, dict[str, int]]:
    """Registros por estado en el período anterior, el de trabajo y el siguiente (sin filtros), con «con_deuda»."""
    periodo_actual = catalogos.get_periodo_actual()
    periodos = [catalogos.get_periodo_anterior(periodo_actual), periodo_actual] + ([periodo_siguiente] if periodo_siguiente else [])
    out: dict[str, dict[str, int]] = {per: {} for per in periodos}
    for d in payments_col.aggregate([
        {"$match": {"periodo": {"$in": periodos}}},
        {"$group": {"_id": {"periodo": "$periodo", "estado": "$estado"}, "n": {"$sum": 1}}},
    ]):
        out[d["_id"]["periodo"]][d["_id"]["estado"]] = d["n"]
    a_cargo = pagos_a_cargo_de_empresa()
    if a_cargo:
        for p in payments_col.find({"_id": {"$in": [ObjectId(x) for x in a_cargo if ObjectId.is_valid(x)]},
                                    "periodo": {"$in": periodos}}, {"periodo": 1, "estado": 1}):
            if p.get("estado") in catalogos.ESTADOS_CON_DEUDA:
                out[p["periodo"]]["a_cargo_empresa"] = out[p["periodo"]].get("a_cargo_empresa", 0) + 1
    for per, conteo in out.items():
        conteo["con_deuda"] = sum(n for e, n in conteo.items() if e in catalogos.ESTADOS_CON_DEUDA)
        conteo["sin_comprobante"] = payments_col.count_documents({
            "periodo": per, "estado": "pagado", "comprobante_emitido": {"$ne": True},
            "comprobante_id": {"$in": [None, ""]}})
    return out


def get_payments_grouped(estado: str = "", empresa: str = "", search: str = "",
                         comprobante_emitido: str = "", page: int = 1, per_page: int = 50,
                         estado_ant: str = "", comprobante_ant: str = "", estado_socio: str = "",
                         estado_sig: str = "", comprobante_sig: str = ""):
    """Una fila por socio, con el pago del período de trabajo, el del anterior y, si ya tiene cobros, el del siguiente
    (`periodo_siguiente_con_cobros`; `estado_sig` / `comprobante_sig`): quien recién ingresa solo tiene ese.

    Cada período se filtra por separado y los filtros se combinan (p. ej. debe el anterior y pagó el
    actual). `estado` / `comprobante_emitido` son del período de trabajo; `estado_ant` /
    `comprobante_ant`, del anterior. La empresa elige al socio si pagó por ella en alguno de los dos
    períodos, pero la fila siempre muestra los dos pagos."""
    periodo_actual = catalogos.get_periodo_actual()
    periodo_anterior = catalogos.get_periodo_anterior(periodo_actual)
    periodo_siguiente = periodo_siguiente_con_cobros()
    YEARS = [periodo_anterior, periodo_actual] + ([periodo_siguiente] if periodo_siguiente else [])
    columna = {periodo_anterior: "pago_anterior", periodo_actual: "pago_actual", periodo_siguiente: "pago_siguiente"}

    # 1. Pagos de esos períodos
    all_pays = list(payments_col.find({"periodo": {"$in": YEARS}}))

    # 2. Agrupar por socio
    by_mid: dict = {}
    for p in all_pays:
        mid = p["member_id"]
        if mid not in by_mid:
            by_mid[mid] = {"pago_anterior": None, "pago_actual": None, "pago_siguiente": None}
        by_mid[mid][columna[p["periodo"]]] = p

    # 3. Filtros por período (se combinan). Un año antes de su primera cuota no es «sin registro»: aún no era socio.
    a_cargo = pagos_a_cargo_de_empresa()
    desde = {m["member_id"]: m for m in members_col.find({"cuota_desde": {"$nin": [None, ""]}}, {"member_id": 1, "cuota_desde": 1})}

    def _no_socio(mid, per):
        return primera_cuota_posterior(desde.get(mid), per)
    by_mid = {mid: v for mid, v in by_mid.items()
              if (_cumple_estado(v["pago_actual"], estado, a_cargo) and not (estado == "sin_registro" and _no_socio(mid, periodo_actual)))
              and (_cumple_estado(v["pago_anterior"], estado_ant, a_cargo) and not (estado_ant == "sin_registro" and _no_socio(mid, periodo_anterior)))
              and _cumple_comprobante(v["pago_actual"], comprobante_emitido)
              and _cumple_comprobante(v["pago_anterior"], comprobante_ant)
              and _cumple_estado(v["pago_siguiente"], estado_sig, a_cargo)
              and _cumple_comprobante(v["pago_siguiente"], comprobante_sig)}

    # 4. Empresa pagadora en cualquiera de los dos períodos
    if empresa:
        con_empresa = {p["member_id"] for p in payments_col.find(
            {"periodo": {"$in": YEARS}, **_build_empresa_filter(empresa)}, {"member_id": 1})}
        by_mid = {mid: v for mid, v in by_mid.items() if mid in con_empresa}

    # 5. Fetch member info, applying search filter
    member_ids = list(by_mid.keys())
    member_query: dict = {"member_id": {"$in": member_ids}}
    if estado_socio:
        member_query["estado"] = estado_socio
    if search:
        rx = {"$regex": _re.escape(search), "$options": "i"}
        member_query["$and"] = [
            {"member_id": {"$in": member_ids}},
            {"$or": [
                {"apellidos":      rx},
                {"nombres":        rx},
                {"member_id":      rx},
                {"emails.email":   rx},
                {"centro_trabajo": rx},
            ]},
        ]
        del member_query["member_id"]

    members_map = {d["member_id"]: d for d in members_col.find(member_query)}

    # Also search in empresa_pagadora field of payments
    if search:
        rx = {"$regex": _re.escape(search), "$options": "i"}
        extra_mids = {p["member_id"] for p in payments_col.find(
            {"member_id": {"$in": member_ids},
             "periodo": {"$in": YEARS},
             "$or": [{"empresa_pagadora": rx}, {"pagado_por": rx}]},
            {"member_id": 1}
        )}
        extra_members = {d["member_id"]: d for d in members_col.find(
            {"member_id": {"$in": list(extra_mids)}, **({"estado": estado_socio} if estado_socio else {})}
        )}
        members_map.update(extra_members)

    _precios: dict = {}
    from webapp.sitio import ordenes as _ordenes   # pagos informados en la página web, por verificar
    por_verificar = _ordenes.pagos_por_verificar()

    def _enrich_pay(p: dict, mi: dict) -> dict:
        p["a_cargo_empresa"] = a_cargo_de_empresa(p, a_cargo)
        p["credito_sin_cobrar"] = factura_credito_sin_cobrar(p, a_cargo)
        p["pago_web"] = por_verificar.get(str(p["_id"]))
        p = _clean(p)
        p["precio_lista"] = precio_lista_de_pago(p, _precios)
        p["nombre_completo"] = f"{mi.get('apellidos','')} {mi.get('nombres','')}".strip()
        p["email_principal"] = correo_principal(mi)
        p["centro_trabajo"] = mi.get("centro_trabajo", "")
        p["estado_socio"]   = mi.get("estado", "activo")
        cuotas   = p.get("cuotas") or []
        parciales = p.get("pagos_parciales") or []
        p["cuotas_total"]   = len(cuotas)
        p["cuotas_pagadas"] = sum(1 for c in cuotas if c.get("estado") == "pagado")
        p["monto_pagado"]   = sum(c.get("monto", 0) for c in parciales)
        monto_total = p.get("monto_total") or 0
        p["monto_pendiente"] = round(max(0.0, monto_total - p["monto_pagado"]), 2) if monto_total else None
        return p

    # 6. Build result rows (only members that passed search)
    rows = []
    for mid, pays in by_mid.items():
        mi = members_map.get(mid)
        if mi is None:
            continue
        ep = correo_principal(mi)
        row = {
            "member_id":      mid,
            "nombre_completo": f"{mi.get('apellidos','')} {mi.get('nombres','')}".strip(),
            "email_principal": ep,
            "centro_trabajo":  mi.get("centro_trabajo", ""),
            "estado_socio":    mi.get("estado", "activo"),
            "pago_anterior": _enrich_pay(pays["pago_anterior"], mi) if pays["pago_anterior"] else None,
            "pago_actual":   _enrich_pay(pays["pago_actual"], mi) if pays["pago_actual"] else None,
            "pago_siguiente": _enrich_pay(pays["pago_siguiente"], mi) if pays["pago_siguiente"] else None,
            "no_socio_anterior": _no_socio(mid, periodo_anterior),
            "no_socio_actual":   _no_socio(mid, periodo_actual),
            "cuota_desde":       (desde.get(mid) or {}).get("cuota_desde") or "",
        }
        rows.append(row)

    # 7. Sort by apellidos
    rows.sort(key=lambda r: r.get("nombre_completo", ""))

    total = len(rows)
    skip  = (page - 1) * per_page
    return rows[skip:skip + per_page], total


def get_nombre_producto_de_pago(pago: dict) -> str:
    """Nombre del producto vinculado al pago (FK producto_id)."""
    producto_id = pago.get("producto_id")
    if producto_id:
        try:
            prod = productos_col.find_one({"_id": ObjectId(producto_id)}, {"nombre": 1})
        except Exception:
            prod = None
        if prod and prod.get("nombre"):
            return prod["nombre"]
    return f"Cuota {pago.get('periodo', '')}".strip()


class _NombresSocios:
    """Nombre y apellidos de los socios para una lista: la primera vez trae todos en una sola consulta.

    Antes se pedía un socio por fila y cada consulta a Atlas tarda ~0,2 s (Comprobantes: 76 consultas)."""
    def __init__(self):
        self._docs: dict | None = None

    def get(self, member_id: str) -> dict | None:
        if self._docs is None:
            self._docs = {d["member_id"]: d for d in members_col.find(
                {"member_id": {"$nin": [None, ""]}}, {"member_id": 1, "nombres": 1, "apellidos": 1})}
        return self._docs.get(member_id)


def precio_lista_de_pago(pago: dict, cache: dict | None = None, producto_id: str = "") -> float:
    """Precio del producto (por FK: el de la línea si se pasa, si no el del pago). 0 si no tiene."""
    cache = {} if cache is None else cache
    pid = producto_id or pago.get("producto_id") or ""
    if not pid:
        return 0.0
    pid = str(pid)
    if pid not in cache and ("productos_cargados",) not in cache:
        # Son pocos: se traen todos los precios en una sola consulta en vez de uno por fila.
        for prod in productos_col.find({}, {"precio": 1}):
            cache.setdefault(str(prod["_id"]), float(prod.get("precio") or 0))
        cache[("productos_cargados",)] = True
    if pid not in cache:
        cache[pid] = 0.0
    return cache[pid]


def monto_a_cobrar(pago: dict, cache: dict | None = None) -> float:
    """Lo que vale el pago: el total fijado a mano (pago parcial) o el precio del producto menos su descuento."""
    if pago.get("monto_total"):
        return round(float(pago["monto_total"]), 2)
    precio = precio_lista_de_pago(pago, cache)
    dsc = float((pago.get("descuento") or {}).get("monto") or 0)
    return round(max(0.0, precio - dsc), 2)


def set_descuento_pago(payment_id: str, monto, motivo: str, nota: str = "", usuario: str = "") -> str | None:
    """Registra o confirma el descuento de un pago. Nunca cambia su estado (R3). Devuelve el error o None."""
    try:
        oid = ObjectId(payment_id)
    except Exception:
        return "Pago no válido."
    pago = payments_col.find_one({"_id": oid}, {"producto_id": 1, "descuento": 1})
    if not pago:
        return "Pago no encontrado."
    try:
        monto = round(float(monto or 0), 2)
    except (TypeError, ValueError):
        return "Monto no válido."
    if monto <= 0:
        return "El descuento debe ser mayor que cero."
    precio = precio_lista_de_pago(pago)
    if precio and monto >= precio:
        return f"El descuento no puede ser igual o mayor que el precio (S/ {precio:,.2f}): si no paga nada, el pago es «Exonerado»."
    motivo = (motivo or "").strip()
    if not motivo:
        return "Elige el motivo del descuento."
    previo = pago.get("descuento") or {}
    doc = {"monto": monto, "motivo": motivo[:120], "nota": (nota or "").strip()[:300], "usuario": usuario,
           "fecha": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
           "origen": previo.get("origen") or "manual", "confirmado": True}
    if previo.get("comprobante_id"):
        doc.update(comprobante_id=previo["comprobante_id"], numero=previo.get("numero") or "")
    payments_col.update_one({"_id": oid}, {"$set": {"descuento": doc}, "$unset": {"descuento_descartado": ""}})
    return None


def quitar_descuento_pago(payment_id: str) -> None:
    """Quita el descuento. Si lo había detectado un comprobante, ese comprobante no lo vuelve a poner."""
    oid = ObjectId(payment_id)
    pago = payments_col.find_one({"_id": oid}, {"descuento": 1}) or {}
    previo = pago.get("descuento") or {}
    upd: dict = {"$unset": {"descuento": ""}}
    if previo.get("comprobante_id"):
        upd["$set"] = {"descuento_descartado": previo["comprobante_id"]}
    payments_col.update_one({"_id": oid}, upd)


def _detectar_descuento(payment_id: str, cobrado: float, producto_id: str, comprobante_id: str, numero: str) -> None:
    """Si el comprobante cobró por este pago menos que el precio del producto, deja el descuento «por confirmar»
    (el equipo elige el motivo o lo quita). Solo por FK (R8); no cambia el estado ni el monto del pago.
    Un descuento que puso el equipo a mano no se toca."""
    if not comprobante_id or cobrado <= 0:
        return
    oid = ObjectId(payment_id)
    pago = payments_col.find_one({"_id": oid}, {"producto_id": 1, "descuento": 1, "descuento_descartado": 1,
                                                "monto_total": 1, "comprobante_id": 1})
    if not pago or pago.get("monto_total") or pago.get("comprobante_id") != comprobante_id:
        return
    previo = pago.get("descuento") or {}
    if previo and previo.get("origen") != "comprobante":
        return
    precio = precio_lista_de_pago(pago, producto_id=producto_id)
    if not precio:
        return
    diferencia = round(precio - cobrado, 2)
    mismo = previo.get("comprobante_id") == comprobante_id
    if diferencia < 0.01:
        if previo and mismo:
            payments_col.update_one({"_id": oid}, {"$unset": {"descuento": ""}})
        return
    if pago.get("descuento_descartado") == comprobante_id:
        return
    if previo and mismo:
        if abs(float(previo.get("monto") or 0) - diferencia) >= 0.01:
            payments_col.update_one({"_id": oid}, {"$set": {"descuento.monto": diferencia}})
        return
    payments_col.update_one({"_id": oid}, {"$set": {"descuento": {
        "monto": diferencia, "motivo": "", "nota": "", "usuario": "", "origen": "comprobante",
        "comprobante_id": comprobante_id, "numero": numero or "", "confirmado": False,
        "fecha": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")}}})


def get_nombre_producto_fraccionamiento() -> str:
    """Nombre del producto usado para cuotas de fraccionamiento sin producto propio."""
    prod = productos_col.find_one({"tipo": "fraccionamiento", "activo": True}, {"nombre": 1})
    return (prod or {}).get("nombre") or "Cuota de fraccionamiento"


def get_payment_with_member(payment_id: str) -> dict | None:
    """Devuelve un pago enriquecido con nombre_completo y email_principal del socio."""
    p = payments_col.find_one({"_id": ObjectId(payment_id)})
    if not p:
        return None
    m = members_col.find_one({"member_id": p["member_id"]}) or {}
    p["nombre_completo"] = f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip()
    p["email_principal"] = correo_principal(m)
    return _clean(p)


def update_payment(payment_id: str, estado: str, empresa: str = None,
                   fecha_pago: str = None, medio: str = None, pagado_por: str = None,
                   num_comprobante: str = None, tipo_comprobante: str = None,
                   link_constancia: str = None, banco_origen: str = None,
                   comprobante_emitido: bool = None,
                   fecha_emision_comprobante: str = None,
                   comprobante_id: str = None, operacion: str = None, empresa_id: str = None):
    estado = catalogos.ESTADOS_PAGO_RETIRADOS.get(estado, estado)   # un registro antiguo no rompe nada
    if estado == catalogos.ESTADO_NO_APLICA_RETIRADO:
        raise ValueError("«N/A» ya no existe: si aún no era socio ese año, pon su «Primera cuota» en la ficha del socio.")
    if estado not in catalogos.ESTADOS_PAGO:
        raise ValueError(f"Estado de pago desconocido: «{estado}».")
    fields = {"estado": estado}
    if empresa is not None:
        if empresa.strip().lower() == "none":
            empresa = ""
        fields["empresa_pagadora"] = empresa or None
        # La empresa llega por su FK (elegida de la lista o la del comprobante). Sin FK: si el texto es el mismo de
        # antes se conserva el vínculo que ya tenía; si cambió, queda sin vínculo (nunca se deduce por el nombre).
        emp_doc = empresa_de(empresa_id=empresa_id, campos={"_id": 1}) if (empresa and empresa_id) else None
        if emp_doc:
            fields["empresa_id"] = str(emp_doc["_id"])
        elif not empresa:
            fields["empresa_id"] = None
        else:
            antes = payments_col.find_one({"_id": ObjectId(payment_id)}, {"empresa_pagadora": 1}) or {}
            if (antes.get("empresa_pagadora") or "").strip().lower() != empresa.strip().lower():
                fields["empresa_id"] = None
    if fecha_pago is not None:
        fields["fecha_pago"] = fecha_pago or None
    if medio is not None:
        fields["medio_pago"] = medio or None
    if pagado_por is not None:
        fields["pagado_por"] = pagado_por or None
    if num_comprobante is not None:
        fields["num_comprobante"] = num_comprobante or None
        # auto-marcar emitido cuando se registra el número
        if num_comprobante:
            fields["comprobante_emitido"] = True
    if tipo_comprobante is not None:
        fields["tipo_comprobante"] = tipo_comprobante or None
    if link_constancia is not None:
        fields["link_constancia"] = link_constancia or None
    if banco_origen is not None:
        fields["banco_origen"] = banco_origen or None
    if comprobante_emitido is not None and "comprobante_emitido" not in fields:
        fields["comprobante_emitido"] = comprobante_emitido
    if fecha_emision_comprobante is not None:
        fields["fecha_emision_comprobante"] = fecha_emision_comprobante or None
    if comprobante_id is not None:
        fields["comprobante_id"] = comprobante_id or None
    if operacion is not None:   # N.º de operación del banco: la llave con el estado de cuenta (Bancos)
        fields["operacion"] = str(operacion).strip()[:40] or None
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$set": fields, "$unset": {"factura_credito_id": ""}},
    )


def _sync_estado_from_cuotas(payment_id: str):
    """'fraccionamiento' mientras haya cuotas por cobrar. Cuando todas están cobradas y suman lo que vale el pago,
    pasa solo a 'pagado' con la fecha y el medio de la última cuota (decisión del usuario, 2026-12-20; antes era
    manual)."""
    doc = payments_col.find_one({"_id": ObjectId(payment_id)})
    if not doc or not doc.get("cuotas"):
        return
    cuotas = doc["cuotas"]
    cobrado = round(sum(_sf(c.get("monto")) for c in cuotas if c.get("estado") == "pagado"), 2)
    total = round(_sf(doc.get("monto_objetivo")) or monto_a_cobrar(doc), 2)
    if all(c.get("estado") == "pagado" for c in cuotas) and total > 0 and cobrado >= total - 0.005:
        ultima = max(cuotas, key=lambda c: (c.get("fecha_pago") or "", c.get("numero") or 0))
        cambios = {"estado": "pagado"}
        if not doc.get("fecha_pago"):
            cambios["fecha_pago"] = ultima.get("fecha_pago") or None
        if not doc.get("medio_pago") and ultima.get("medio_pago"):
            cambios["medio_pago"] = ultima["medio_pago"]
        if doc.get("estado") != "pagado":
            payments_col.update_one({"_id": ObjectId(payment_id)}, {"$set": cambios})
    elif doc.get("estado") != "fraccionamiento":
        payments_col.update_one(
            {"_id": ObjectId(payment_id)},
            {"$set": {"estado": "fraccionamiento"}},
        )
    if doc.get("acuerdo"):
        _sync_acuerdo(doc)


def _sync_acuerdo(doc: dict) -> None:
    """Acuerdo de pago que cubre varios años (decisión del usuario, 2026-12-22): las cuotas viven en el pago del último
    año que cubre y lo cobrado se aplica en orden, del año más antiguo al más nuevo. Cada OTRO año de la plataforma
    que cubre (`acuerdo.cubre[].payment_id`, FK) pasa a «pagado» cuando lo cobrado alcanza su parte y vuelve a
    «fraccionamiento» si deja de alcanzarla. Los años anteriores a la plataforma solo cuentan para el orden."""
    cuotas = sorted(doc.get("cuotas") or [], key=lambda c: c.get("numero") or 0)
    cobrado = round(sum(_sf(c.get("monto")) for c in cuotas if c.get("estado") == "pagado"), 2)
    umbral = 0.0
    for parte in (doc.get("acuerdo") or {}).get("cubre") or []:
        umbral = round(umbral + _sf(parte.get("monto")), 2)
        pid = str(parte.get("payment_id") or "")
        if not pid or pid == str(doc["_id"]) or not ObjectId.is_valid(pid):
            continue
        otro = payments_col.find_one({"_id": ObjectId(pid)}, {"estado": 1, "fecha_pago": 1, "medio_pago": 1})
        if not otro:
            continue
        if cobrado >= umbral - 0.005:
            # La cuota cobrada con la que lo acumulado llegó a la parte de este año
            acum, cruce = 0.0, None
            for c in cuotas:
                if c.get("estado") == "pagado":
                    acum += _sf(c.get("monto"))
                    if acum >= umbral - 0.005:
                        cruce = c
                        break
            cambios = {"estado": "pagado"}
            if cruce and not otro.get("fecha_pago"):
                cambios["fecha_pago"] = cruce.get("fecha_pago") or None
            if cruce and not otro.get("medio_pago") and cruce.get("medio_pago"):
                cambios["medio_pago"] = cruce["medio_pago"]
            if otro.get("estado") != "pagado":
                payments_col.update_one({"_id": otro["_id"]}, {"$set": cambios})
        elif otro.get("estado") != "fraccionamiento":
            payments_col.update_one({"_id": otro["_id"]}, {"$set": {"estado": "fraccionamiento"},
                                                           "$unset": {"fecha_pago": ""}})


def set_monto_objetivo(payment_id: str, monto_objetivo: float) -> None:
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$set": {"monto_objetivo": monto_objetivo}},
    )


def add_cuota(payment_id: str, monto: float, fecha_venc: str = None,
              producto_nombre: str = None):
    doc = payments_col.find_one(
        {"_id": ObjectId(payment_id)},
        {"cuotas": 1, "member_id": 1, "periodo": 1},
    )
    cuotas    = doc.get("cuotas", []) if doc else []
    if doc:   # nunca más de las cuotas permitidas ni más que lo que vale el pago (webapp/fraccionamiento.py)
        from webapp import fraccionamiento as _fr
        _fr.validar_cuotas_nuevas(payments_col.find_one({"_id": ObjectId(payment_id)}), [_sf(monto)])
    numero    = max((c.get("numero", 0) for c in cuotas), default=0) + 1
    member_id = (doc or {}).get("member_id", "")
    periodo   = (doc or {}).get("periodo", "")
    cuota = {
        "numero":          numero,
        "monto":           monto,
        "fecha_venc":      fecha_venc or None,
        "fecha_pago":      None,
        "estado":          "pendiente",
        "producto_nombre": producto_nombre or None,
        "codigo_cuota":    f"{member_id}-{periodo}-C{numero:02d}" if member_id and periodo else None,
    }
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$push": {"cuotas": cuota}, "$set": {"estado": "fraccionamiento"}},
    )
    return cuota


def add_cuotas_batch(payment_id: str, cuotas: list) -> list:
    """Add multiple cuotas at once. cuotas = [{monto, fecha_venc}]"""
    doc = payments_col.find_one(
        {"_id": ObjectId(payment_id)},
        {"cuotas": 1, "member_id": 1, "periodo": 1},
    )
    existing  = doc.get("cuotas", []) if doc else []
    if doc:
        from webapp import fraccionamiento as _fr
        _fr.validar_cuotas_nuevas(payments_col.find_one({"_id": ObjectId(payment_id)}), [_sf(c["monto"]) for c in cuotas])
    max_num   = max((c.get("numero", 0) for c in existing), default=0)
    member_id = (doc or {}).get("member_id", "")
    periodo   = (doc or {}).get("periodo", "")
    new_cuotas = []
    for c in cuotas:
        max_num += 1
        new_cuotas.append({
            "numero":          max_num,
            "monto":           _sf(c["monto"]),
            "fecha_venc":      c.get("fecha_venc") or None,
            "fecha_pago":      None,
            "estado":          "pendiente",
            "producto_nombre": c.get("producto_nombre") or None,
            "codigo_cuota":    f"{member_id}-{periodo}-C{max_num:02d}" if member_id and periodo else None,
        })
    if new_cuotas:
        payments_col.update_one(
            {"_id": ObjectId(payment_id)},
            {
                "$push": {"cuotas": {"$each": new_cuotas}},
                "$set":  {"estado": "fraccionamiento"},
            },
        )
    return new_cuotas


def decode_codigo_cuota(codigo: str) -> dict | None:
    """Parse 'IPIDET-0235-2026-C02' → {payment_id, cuota_numero, member_id, periodo}.
    Returns None if the code is invalid or no matching payment exists."""
    import re as _re
    m = _re.match(r'^(IPIDET-[\d?]+)-(\d{4})-C(\d+)$', codigo.strip(), _re.IGNORECASE)
    if not m:
        return None
    member_id = m.group(1).upper()
    periodo   = m.group(2)
    numero    = int(m.group(3))
    pay = payments_col.find_one({"member_id": member_id, "periodo": periodo}, {"_id": 1})
    if not pay:
        return None
    return {
        "payment_id":   str(pay["_id"]),
        "cuota_numero": numero,
        "member_id":    member_id,
        "periodo":      periodo,
    }


def correr_backfill_si_toca(nombre: str, funcion, horas: int = 24, version: str = ""):
    """Ejecuta un backfill como máximo una vez cada `horas`. Render despierta la web muchas veces al
    día y estos procesos reescriben cobranzas completas: no tiene sentido repetirlos en cada arranque.
    Con `version`, corre una sola vez por versión (cuando cambia), no cada día."""
    ahora = datetime.now(timezone.utc)
    clave = f"backfill:{nombre}"
    try:
        doc = _db.config.find_one({"_id": clave}) or {}
        ultima = doc.get("ultima")
        if ultima and ultima.tzinfo is None:
            ultima = ultima.replace(tzinfo=timezone.utc)
        if version:
            if doc.get("version") == version:
                return None
        elif ultima and ahora - ultima < _timedelta(hours=horas):
            return None
        resultado = funcion()
        _db.config.update_one({"_id": clave}, {"$set": {"ultima": ahora, "resultado": str(resultado)[:500],
                                                        **({"version": version} if version else {})}}, upsert=True)
        return resultado
    except Exception as e:  # noqa: BLE001
        print(f"[db] Backfill {nombre} falló: {e}")
        return None


def backfill_cuotas_codigo() -> int:
    """Idempotent: fill missing codigo_cuota on existing cuota subdocuments."""
    count = 0
    for pay in payments_col.find(
        {"cuotas": {"$elemMatch": {"codigo_cuota": {"$exists": False}}}},
        {"member_id": 1, "periodo": 1, "cuotas": 1},
    ):
        member_id = pay.get("member_id", "")
        periodo   = pay.get("periodo", "")
        if not member_id or not periodo:
            continue
        cuotas  = pay.get("cuotas", [])
        updated = False
        for cuota in cuotas:
            if "codigo_cuota" not in cuota:
                n = cuota.get("numero", 0)
                cuota["codigo_cuota"] = f"{member_id}-{periodo}-C{n:02d}"
                updated = True
        if updated:
            payments_col.update_one({"_id": pay["_id"]}, {"$set": {"cuotas": cuotas}})
            count += 1
    return count


def update_cuota(payment_id: str, numero: int, estado: str, fecha_pago: str = None,
                 medio_pago: str = None, num_comprobante: str = None,
                 tipo_comprobante: str = None, link_constancia: str = None,
                 banco_origen: str = None, monto: float = None,
                 fecha_venc: str = None, comprobante_id: str = None, operacion: str = None):
    """Solo escribe lo que recibe (None = no se toca, "" = se vacía). Una cuota que queda pendiente no tiene fecha."""
    set_fields = {"cuotas.$[el].estado": estado}
    if fecha_pago is not None or estado != "pagado":
        set_fields["cuotas.$[el].fecha_pago"] = (fecha_pago or None) if estado == "pagado" else None
    if monto is not None:
        set_fields["cuotas.$[el].monto"] = monto
    if fecha_venc is not None:
        set_fields["cuotas.$[el].fecha_venc"] = fecha_venc or None
    if medio_pago is not None:
        set_fields["cuotas.$[el].medio_pago"] = medio_pago or None
    if num_comprobante is not None:
        set_fields["cuotas.$[el].num_comprobante"] = num_comprobante or None
    if tipo_comprobante is not None:
        set_fields["cuotas.$[el].tipo_comprobante"] = tipo_comprobante or None
    if link_constancia is not None:
        set_fields["cuotas.$[el].link_constancia"] = link_constancia or None
    if banco_origen is not None:
        set_fields["cuotas.$[el].banco_origen"] = banco_origen or None
    if comprobante_id is not None:
        set_fields["cuotas.$[el].comprobante_id"] = comprobante_id or None
    if operacion is not None:
        set_fields["cuotas.$[el].operacion"] = str(operacion).strip()[:40] or None
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$set": set_fields},
        array_filters=[{"el.numero": numero}],
    )
    _sync_estado_from_cuotas(payment_id)


def comprobante_vigente_de(payment_id: str, tipo: str = "principal", numero: int | None = None,
                           parcial_comprobante_id: str = "") -> dict | None:
    """El comprobante vigente (o borrador) cuya línea salda este pago, cuota o parcial, solo por FK (R8)."""
    linea = {"payment_id": str(payment_id), "tipo_pago": tipo, "nc_id": {"$in": [None, ""]}}
    if tipo == "cuota":
        linea["cuota_numero"] = numero
    q = {"items": {"$elemMatch": linea}, "estado": {"$ne": "anulado"}, "tipo": {"$ne": "nota_credito"}}
    if tipo == "parcial":     # la línea no dice cuál parcial: lo dice el parcial con su comprobante_id
        if not ObjectId.is_valid(str(parcial_comprobante_id or "")):
            return None
        q["_id"] = ObjectId(str(parcial_comprobante_id))
    return comprobantes_col.find_one(q, {"numero": 1, "estado": 1})


def _usos_de_parte(payment_id: str, tipo: str, numero: int, comprobante_id: str = "") -> str:
    """Qué registro de otra sección apunta a esta cuota o pago parcial por su número ("" = ninguno)."""
    c = comprobante_vigente_de(payment_id, tipo, numero, comprobante_id)
    if c:
        return f"el comprobante {c['numero']}" if c.get("numero") else "un borrador de comprobante"
    clave = f"{tipo}:{payment_id}:{int(numero)}"
    if _db.bancos_movimientos.find_one({"claves": clave}, {"_id": 1}):
        return "un movimiento conciliado en Bancos"
    if _db.web_ordenes.find_one({"estado": {"$ne": "anulada"}, "$or": [{"clave": clave}, {"items.clave": clave}]}, {"_id": 1}):
        return "un pago de la página web"
    return ""


def delete_cuota(payment_id: str, numero: int):
    """Elimina una cuota. Los comprobantes, Bancos y los pagos web la señalan por su número: si alguno la usa no se
    elimina (ValueError), y las demás solo se renumeran si nadie apunta a ellas."""
    uso = _usos_de_parte(payment_id, "cuota", numero)
    if uso:
        raise ValueError(f"La cuota {numero} no se puede eliminar: la usa {uso}. Corrígelo primero ahí.")
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$pull": {"cuotas": {"numero": numero}}},
    )
    doc = payments_col.find_one({"_id": ObjectId(payment_id)}, {"cuotas": 1})
    if doc is not None:
        cuotas = doc.get("cuotas") or []
        if not cuotas:
            # Last cuota deleted — revert to "debe"
            payments_col.update_one(
                {"_id": ObjectId(payment_id)},
                {"$set": {"estado": "debe"}},
            )
        else:
            # Renumber remaining cuotas consecutively starting at 1
            cuotas_sorted = sorted(cuotas, key=lambda c: c.get("numero", 0))
            if not any(_usos_de_parte(payment_id, "cuota", c["numero"]) for c in cuotas_sorted if c["numero"] > numero):
                for i, c in enumerate(cuotas_sorted, 1):
                    c["numero"] = i
                    if c.get("codigo_cuota"):     # el código lleva el número al final
                        c["codigo_cuota"] = f"{c['codigo_cuota'].rsplit('-C', 1)[0]}-C{i:02d}"
                payments_col.update_one(
                    {"_id": ObjectId(payment_id)},
                    {"$set": {"cuotas": cuotas_sorted}},
                )
            _sync_estado_from_cuotas(payment_id)


# ── Pagos parciales ───────────────────────────────────────────────────────────

def set_monto_total(payment_id: str, monto_total: float):
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$set": {"monto_total": monto_total}},
    )
    _sync_estado_from_parciales(payment_id)


def add_pago_parcial(payment_id: str, monto: float, fecha_pago: str = None,
                     medio: str = None, num_comprobante: str = None,
                     tipo_comprobante: str = None, link_constancia: str = None,
                     banco_origen: str = None, comprobante_id: str = None, operacion: str = None):
    doc = payments_col.find_one({"_id": ObjectId(payment_id)}, {"pagos_parciales": 1})
    parciales = doc.get("pagos_parciales", []) if doc else []
    numero = max((p.get("numero", 0) for p in parciales), default=0) + 1
    parcial = {
        "numero":           numero,
        "monto":            monto,
        "fecha_pago":       fecha_pago,
        "medio_pago":       medio,
        "num_comprobante":  num_comprobante,
        "tipo_comprobante": tipo_comprobante,
        "link_constancia":  link_constancia,
        "banco_origen":     banco_origen,
        "comprobante_id":   comprobante_id or None,
        "operacion":        (str(operacion).strip()[:40] or None) if operacion else None,
    }
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$push": {"pagos_parciales": parcial}},
    )
    _sync_estado_from_parciales(payment_id)
    return parcial


def update_pago_parcial(payment_id: str, numero: int, monto: float = None,
                        fecha_pago: str = None, medio: str = None,
                        num_comprobante: str = None, tipo_comprobante: str = None,
                        link_constancia: str = None, banco_origen: str = None,
                        comprobante_id: str = None, operacion: str = None):
    set_fields = {}
    if monto is not None:
        set_fields["pagos_parciales.$[el].monto"] = monto
    if fecha_pago is not None:
        set_fields["pagos_parciales.$[el].fecha_pago"] = fecha_pago or None
    if medio is not None:
        set_fields["pagos_parciales.$[el].medio_pago"] = medio or None
    if num_comprobante is not None:
        set_fields["pagos_parciales.$[el].num_comprobante"] = num_comprobante or None
    if tipo_comprobante is not None:
        set_fields["pagos_parciales.$[el].tipo_comprobante"] = tipo_comprobante or None
    if link_constancia is not None:
        set_fields["pagos_parciales.$[el].link_constancia"] = link_constancia or None
    if banco_origen is not None:
        set_fields["pagos_parciales.$[el].banco_origen"] = banco_origen or None
    if comprobante_id is not None:
        set_fields["pagos_parciales.$[el].comprobante_id"] = comprobante_id or None
    if operacion is not None:
        set_fields["pagos_parciales.$[el].operacion"] = str(operacion).strip()[:40] or None
    if set_fields:
        payments_col.update_one(
            {"_id": ObjectId(payment_id)},
            {"$set": set_fields},
            array_filters=[{"el.numero": numero}],
        )
    _sync_estado_from_parciales(payment_id)


def delete_pago_parcial(payment_id: str, numero: int):
    doc = payments_col.find_one({"_id": ObjectId(payment_id)}, {"pagos_parciales": 1}) or {}
    parte = next((x for x in doc.get("pagos_parciales") or [] if x.get("numero") == numero), {})
    uso = _usos_de_parte(payment_id, "parcial", numero, parte.get("comprobante_id") or "")
    if uso:
        raise ValueError(f"Este pago parcial no se puede eliminar: lo usa {uso}. Corrígelo primero ahí.")
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$pull": {"pagos_parciales": {"numero": numero}}},
    )
    _sync_estado_from_parciales(payment_id)


def _sync_estado_from_parciales(payment_id: str):
    doc = payments_col.find_one(
        {"_id": ObjectId(payment_id)},
        {"pagos_parciales": 1, "monto_total": 1, "estado": 1},
    )
    if not doc:
        return
    parciales = doc.get("pagos_parciales", [])
    monto_total = doc.get("monto_total") or 0
    monto_pagado = sum(p.get("monto", 0) for p in parciales)
    current = doc.get("estado", "")
    if not parciales:
        # Only revert to "debe" if we were actively in parcial mode; don't clobber
        # manual states like "pagado", "fraccionamiento", "exonerado", etc.
        new_estado = "debe" if current in ("parcial", "debe") else current
    elif monto_total and monto_pagado >= monto_total:
        new_estado = "pagado"
    else:
        new_estado = "parcial"
    if current != new_estado:
        payments_col.update_one({"_id": ObjectId(payment_id)}, {"$set": {"estado": new_estado}})


# ── Fraccionamientos ──────────────────────────────────────────────────────────

def _parse_fecha_cuota(s) -> "_date | None":
    """Parsea fecha_venc en formato YYYY-MM-DD, DD/MM/YYYY o DD.MM.YYYY."""
    if not s:
        return None
    m = _re.match(r'(\d{4})-(\d{2})-(\d{2})', str(s))
    if m:
        try: return _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except: pass
    m = _re.match(r'(\d{1,2})[./](\d{1,2})[./](\d{4})', str(s))
    if m:
        try: return _date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except: pass
    return None


def _enrich_fracc_doc(d: dict, m: dict, today) -> dict:
    """Enriquece un doc de payments (fraccionamiento) con campos calculados."""
    d["nombre_completo"] = f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip()
    d["apellidos"]       = m.get("apellidos", "")
    d["titulo"]          = m.get("titulo", "")
    d["email_principal"] = correo_principal(m)
    cuotas     = d.get("cuotas", [])
    pagadas    = [c for c in cuotas if c.get("estado") == "pagado"]
    pendientes = [c for c in cuotas if c.get("estado") != "pagado"]

    d["cuotas_total"]         = len(cuotas)
    d["cuotas_pagadas_count"] = len(pagadas)
    d["total_cobrado"]        = round(sum(c.get("monto", 0) for c in pagadas), 2)
    d["total_pendiente"]      = round(sum(c.get("monto", 0) for c in pendientes), 2)
    d["suma_cuotas"]          = round(sum(c.get("monto", 0) for c in cuotas), 2)
    monto_obj = d.get("monto_objetivo") or 0
    d["monto_objetivo"]       = monto_obj
    d["gap_cuotas"]           = round(max(0.0, monto_obj - d["suma_cuotas"]), 2) if monto_obj else None
    todas_pagadas = len(cuotas) > 0 and len(pendientes) == 0
    monto_ok = (not monto_obj) or (d["gap_cuotas"] is not None and d["gap_cuotas"] <= 0.01)
    d["cuotas_completo"]      = todas_pagadas and monto_ok

    vencidas, proximas, sin_fecha = [], [], []
    for c in pendientes:
        fv = _parse_fecha_cuota(c.get("fecha_venc"))
        if fv is None:
            sin_fecha.append(c)
        elif fv < today:
            vencidas.append((fv, c))
        else:
            proximas.append((fv, c))

    proximas.sort(key=lambda x: x[0])
    vencidas.sort(key=lambda x: x[0])

    d["cuotas_vencidas_count"] = len(vencidas)
    d["cuotas_vencidas_lista"] = [c for _, c in vencidas]

    if proximas:
        d["proxima_cuota"]           = proximas[0][1]
        d["proxima_cuota_fecha_iso"] = proximas[0][0].isoformat()
        d["proxima_cuota_dias"]      = (proximas[0][0] - today).days
    elif sin_fecha and pendientes:
        d["proxima_cuota"]           = sin_fecha[0]
        d["proxima_cuota_fecha_iso"] = None
        d["proxima_cuota_dias"]      = None
    else:
        d["proxima_cuota"]           = None
        d["proxima_cuota_fecha_iso"] = None
        d["proxima_cuota_dias"]      = None

    if vencidas:
        d["alerta"] = "vencida"
    elif proximas and proximas[0][0] <= today + _timedelta(days=7):
        d["alerta"] = "proxima_7d"
    elif proximas and proximas[0][0] <= today + _timedelta(days=30):
        d["alerta"] = "proxima_30d"
    elif pendientes and not proximas and not vencidas:
        d["alerta"] = "sin_fechas"
    else:
        d["alerta"] = "al_dia"
    return d


_ALERTA_ORDER = {"vencida": 0, "proxima_7d": 1, "proxima_30d": 2, "sin_fechas": 3, "al_dia": 4}


def get_fraccionamientos_agrupados(search: str = "", alerta: str = "",
                                    periodo: str = "", page: int = 1,
                                    per_page: int = 50):
    """Devuelve fraccionamientos agrupados por socio, paginando por socio. Un año que se paga dentro de un acuerdo de
    varios años (`en_acuerdo`) no sale aparte: lo muestra el acuerdo."""
    query: dict = {"estado": "fraccionamiento", "en_acuerdo": {"$exists": False}}
    if periodo:
        query["periodo"] = periodo
    if search:
        rx = {"$regex": _re.escape(search), "$options": "i"}
        ids = {m["member_id"] for m in members_col.find(
            {"$or": [{"apellidos": rx}, {"nombres": rx}, {"member_id": rx},
                     {"emails.email": rx}]}, {"member_id": 1}
        )}
        if not ids:
            return [], 0, {"total": 0, "cuotas_vencidas": 0,
                           "total_cobrado": 0.0, "total_pendiente": 0.0}
        query["member_id"] = {"$in": list(ids)}

    docs = list(payments_col.find(query))
    member_ids = list({d["member_id"] for d in docs})
    member_map = {m["member_id"]: m for m in
                  members_col.find({"member_id": {"$in": member_ids}})}

    today = _date.today()
    enriched = [_enrich_fracc_doc(d, member_map.get(d["member_id"], {}), today)
                for d in docs]

    if alerta:
        enriched = [d for d in enriched if d.get("alerta") == alerta]

    groups: dict[str, list] = {}
    for d in enriched:
        groups.setdefault(d["member_id"], []).append(d)

    miembros = []
    for mid, fracs in groups.items():
        fracs_sorted = sorted(fracs, key=lambda x: x.get("periodo", ""), reverse=True)
        worst_alerta = min(
            (f.get("alerta", "al_dia") for f in fracs_sorted),
            key=lambda a: _ALERTA_ORDER.get(a, 4),
            default="al_dia",
        )
        miembros.append({
            "member_id":       mid,
            "nombre_completo": fracs_sorted[0].get("nombre_completo", ""),
            "apellidos":       fracs_sorted[0].get("apellidos", ""),
            "titulo":          fracs_sorted[0].get("titulo", ""),
            "email_principal": fracs_sorted[0].get("email_principal", ""),
            "fraccionamientos": [_clean(f) for f in fracs_sorted],
            "worst_alerta":    worst_alerta,
            "total_pendiente": round(sum(f.get("total_pendiente", 0) for f in fracs_sorted), 2),
            "total_cobrado":   round(sum(f.get("total_cobrado", 0) for f in fracs_sorted), 2),
            "cuotas_vencidas": sum(f.get("cuotas_vencidas_count", 0) for f in fracs_sorted),
            "periodos_count":  len(fracs_sorted),
        })

    miembros.sort(key=lambda m: (
        _ALERTA_ORDER.get(m["worst_alerta"], 4),
        m.get("apellidos", ""),
    ))

    stats = {
        "total":           len(miembros),
        "cuotas_vencidas": sum(m["cuotas_vencidas"] for m in miembros),
        "total_cobrado":   round(sum(m["total_cobrado"] for m in miembros), 2),
        "total_pendiente": round(sum(m["total_pendiente"] for m in miembros), 2),
    }

    total = len(miembros)
    skip = (page - 1) * per_page
    return miembros[skip:skip + per_page], total, stats


# ── FAQs ──────────────────────────────────────────────────────────────────────

def get_faqs(search: str = "", category: str = "") -> list:
    query = {"active": True}
    if search:
        query["$or"] = [
            {"question": {"$regex": _re.escape(search), "$options": "i"}},
            {"answer":   {"$regex": _re.escape(search), "$options": "i"}},
        ]
    if category:
        query["category"] = {"$regex": _re.escape(category), "$options": "i"}
    docs = list(faqs_col.find(query).sort("category", 1))
    return [_clean(d) for d in docs]


def save_faq(question: str, answer: str, category: str, autorizada: bool = False) -> str:
    """`autorizada`: el agente de correos puede enviar sin revisión una respuesta basada en ella."""
    now = datetime.now(timezone.utc)
    result = faqs_col.insert_one({
        "question": question, "answer": answer, "category": category, "autorizada": autorizada,
        "active": True, "times_used": 0, "created_at": now, "updated_at": now,
    })
    return str(result.inserted_id)


def update_faq(faq_id: str, question: str, answer: str, category: str, autorizada: bool, usuario: str = "", motivo: str = "",
               agente: bool = False) -> bool:
    """Guarda la FAQ y conserva cómo estaba (`historial`, para deshacer). `agente`: la cambió el agente por su cuenta; en ese
    caso no pisa un cambio hecho mientras tanto. False si no se guardó."""
    actual = faqs_col.find_one({"_id": ObjectId(faq_id)})
    if not actual:
        return False
    ahora = datetime.now(timezone.utc)
    campos = {"question": question, "answer": answer, "category": category, "autorizada": autorizada, "updated_at": ahora}
    cambio: dict = {"$set": campos}
    if (question, answer) != (actual.get("question"), actual.get("answer")):
        campos["mejora_agente"] = {"fecha": ahora, "motivo": motivo} if agente else None
        if not agente:
            campos["editada_equipo_at"] = ahora
        cambio["$push"] = {"historial": {"$each": [{
            "question": actual.get("question"), "answer": actual.get("answer"), "category": actual.get("category"), "fecha": ahora,
            "por": "agente" if agente else usuario, "motivo": motivo}], "$slice": -20}}
    filtro = {"_id": actual["_id"], "active": True, "updated_at": actual.get("updated_at"), "autorizada": {"$ne": True}} if agente else {"_id": actual["_id"]}
    return faqs_col.update_one(filtro, cambio).matched_count == 1


def deshacer_faq(faq_id: str) -> bool:
    """Vuelve al texto anterior. Si el cambio era del agente, no vuelve a cambiar esa FAQ por su cuenta: lo propone."""
    actual = faqs_col.find_one({"_id": ObjectId(faq_id), "active": True})
    if not actual or not actual.get("historial"):
        return False
    previa, ahora = actual["historial"][-1], datetime.now(timezone.utc)
    campos = {"question": previa["question"], "answer": previa["answer"], "category": previa["category"], "updated_at": ahora,
              "mejora_agente": None, "editada_equipo_at": ahora}
    if previa.get("por") == "agente":
        campos["sin_automejora"] = True
    return faqs_col.update_one({"_id": actual["_id"], "updated_at": actual.get("updated_at")},
                               {"$set": campos, "$pop": {"historial": 1}}).modified_count == 1


def set_faq_autorizada(faq_id: str, autorizada: bool) -> None:
    faqs_col.update_one({"_id": ObjectId(faq_id)},
                        {"$set": {"autorizada": autorizada, "updated_at": datetime.now(timezone.utc)}})


def delete_faq(faq_id: str):
    faqs_col.update_one({"_id": ObjectId(faq_id)}, {"$set": {"active": False}})
    _db.faqs_propuestas.update_many({"faq_id": str(faq_id), "estado": "pendiente"}, {"$set": {"estado": "descartada"}})


def get_faq_categories() -> list[str]:
    return faqs_col.distinct("category", {"active": True})


# ── Empresas ──────────────────────────────────────────────────────────────────

def get_all_companies(search: str = "", tipo: str = "") -> list:
    """Lista completa de empresas para la página de gestión."""
    query: dict = {}
    if search.strip():
        rx = {"$regex": _re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"nombre": rx}, {"ruc": rx}, {"razon_social": rx},
                        {"contacto_nombre": rx}, {"contacto_email": rx}]
    if tipo:
        query["tipo"] = tipo
    docs = list(companies_col.find(query).sort("nombre", 1))
    return _clean(docs)

def get_companies(search: str = "") -> list:
    """Autocomplete: busca por nombre, razón social o RUC (máx. 15 resultados)."""
    query: dict = {}
    if search.strip():
        rx = {"$regex": _re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"nombre": rx}, {"ruc": rx}, {"razon_social": rx}]
    docs = list(companies_col.find(query, {"_id": 1, "nombre": 1, "ruc": 1, "tipo": 1, "razon_social": 1, "contacto_email": 1}).sort("nombre", 1).limit(15))
    return _clean(docs)

def _build_empresa_filter(empresa: str) -> dict:
    """Filtro de payments por empresa: FK empresa_id primero; el texto solo cubre
    los pagos históricos sin FK. Acepta nombre, razón social o RUC."""
    texto = empresa.strip()
    rx = {"$regex": _re.escape(texto), "$options": "i"}
    conditions: list = [{"empresa_pagadora": rx}]
    matches = list(companies_col.find(
        {"$or": [{"nombre": rx}, {"ruc": rx}, {"razon_social": rx}]},
        {"nombre": 1},
    ))
    if matches:
        conditions.append({"empresa_id": {"$in": [str(m["_id"]) for m in matches]}})
        conditions.append({"empresa_pagadora": {"$in": [m["nombre"] for m in matches]}})
    return {"$or": conditions}

def add_company(nombre: str, ruc: str = "", razon_social: str = "",
                tipo: str = "empresa", contacto_nombre: str = "",
                contacto_email: str = "", contacto_telefono: str = "",
                direccion: str = "") -> str:
    result = companies_col.insert_one({
        "nombre":            nombre.strip(),
        "razon_social":      razon_social.strip(),
        "ruc":               ruc.strip(),
        "tipo":              tipo,
        "contacto_nombre":   contacto_nombre.strip(),
        "contacto_email":    contacto_email.strip(),
        "contacto_telefono": contacto_telefono.strip(),
        "direccion":         " ".join(direccion.split())[:300],
        "activo":            True,
        "created_at":        datetime.now(timezone.utc),
    })
    return str(result.inserted_id)

def update_company(company_id: str, nombre: str, ruc: str = "",
                   razon_social: str = "", tipo: str = "empresa",
                   contacto_nombre: str = "", contacto_email: str = "",
                   contacto_telefono: str = ""):
    otra = companies_col.find_one({"ruc": ruc.strip(), "_id": {"$ne": ObjectId(company_id)}}, {"nombre": 1}) if ruc.strip() else None
    if otra:
        raise ValueError(f"El RUC {ruc.strip()} ya es de «{otra.get('nombre', '')}»: no se guardó el cambio.")
    companies_col.update_one(
        {"_id": ObjectId(company_id)},
        {"$set": {
            "nombre":            nombre.strip(),
            "razon_social":      razon_social.strip(),
            "ruc":               ruc.strip(),
            "tipo":              tipo,
            "contacto_nombre":   contacto_nombre.strip(),
            "contacto_email":    contacto_email.strip(),
            "contacto_telefono": contacto_telefono.strip(),
            "por_revisar": False,     # alguien la revisó
        }},
    )

def usos_de_empresa(company_id: str) -> list[str]:
    """Dónde se usa la empresa, por su FK (o su RUC en un comprobante): «79 pagos», «3 comprobantes»…"""
    emp = companies_col.find_one({"_id": ObjectId(company_id)}, {"ruc": 1, "accesos_web": 1}) or {}
    comps: list = [{"empresa_id": company_id}] + ([{"ruc_empresa": emp["ruc"]}] if emp.get("ruc") else [])
    cuentas = ((payments_col.count_documents({"empresa_id": company_id}), "pago", "pagos"),
               (comprobantes_col.count_documents({"$or": comps}), "comprobante", "comprobantes"),
               (members_col.count_documents({"empresa_id": company_id}), "socio vinculado", "socios vinculados"),
               (_db.web_ordenes.count_documents({"empresa.id": company_id}), "pago web", "pagos web"),
               (len(emp.get("accesos_web") or []), "acceso a la página web", "accesos a la página web"))
    return [f"{n} {uno if n == 1 else varios}" for n, uno, varios in cuentas if n]


def delete_company(company_id: str):
    """Elimina una empresa que nada usa (queda copia en `companies_eliminadas`). Si algo la usa, ValueError: borrarla
    dejaría pagos y comprobantes sin su empresa (R16)."""
    emp = companies_col.find_one({"_id": ObjectId(company_id)}) if ObjectId.is_valid(company_id) else None
    if not emp:
        raise ValueError("Esa empresa ya no existe.")
    usos = usos_de_empresa(company_id)
    if usos:
        raise ValueError(f"No se puede eliminar {emp.get('nombre', 'la empresa')}: tiene {', '.join(usos)}.")
    _db.companies_eliminadas.replace_one({"_id": emp["_id"]}, {**emp, "eliminada_at": datetime.now(timezone.utc)}, upsert=True)
    companies_col.delete_one({"_id": emp["_id"]})


def get_socios_por_empresa(empresa_id: str, periodo: str) -> list:
    """Socios cuyo pago del período pagó esa empresa: solo por la FK `payments.empresa_id` (nada por nombre)."""
    company = empresa_de(empresa_id=empresa_id, campos={"_id": 1})
    if not company:
        return []
    pipeline = [
        {"$match": {"periodo": periodo, "empresa_id": str(company["_id"])}},
        {"$lookup": {
            "from": "members",
            "localField": "member_id",
            "foreignField": "member_id",
            "as": "m",
        }},
        {"$unwind": {"path": "$m", "preserveNullAndEmptyArrays": True}},
        {"$project": {
            "member_id": 1,
            "estado": 1,
            "nombre_completo": {
                "$concat": [
                    {"$ifNull": ["$m.apellidos", ""]},
                    ", ",
                    {"$ifNull": ["$m.nombres", ""]},
                ]
            },
            "titulo": "$m.titulo",
            "ubicacion": "$m.ubicacion",
        }},
        {"$sort": {"nombre_completo": 1}},
    ]
    docs = list(payments_col.aggregate(pipeline))
    return _clean(docs)


# ── Facturación ───────────────────────────────────────────────────────────────

def get_comprobantes_pendientes(periodo: str | None = None, search: str = "") -> list:
    """Devuelve todos los comprobantes pendientes de emitir para el período."""
    periodo = _periodo_o_actual(periodo)
    q: dict = {"periodo": periodo}
    payments = list(payments_col.find(q))

    member_ids = [p["member_id"] for p in payments]
    member_map = {m["member_id"]: m for m in members_col.find({"member_id": {"$in": member_ids}})}

    result = []
    srx = search.strip().lower() if search.strip() else None

    for p in payments:
        m   = member_map.get(p["member_id"], {})
        nombre = f"{m.get('apellidos','').strip()} {m.get('nombres','').strip()}".strip()
        email  = correo_principal(m)
        if srx and srx not in nombre.lower() and srx not in p["member_id"].lower() and srx not in email.lower():
            continue

        pid = str(p["_id"])
        base = dict(payment_id=pid, member_id=p["member_id"], nombre=nombre,
                    email=email, empresa_pagadora=p.get("empresa_pagadora"), periodo=periodo)

        # 1) Pago principal pagado sin comprobante
        if p.get("estado") == "pagado" and not p.get("num_comprobante"):
            # monto: no hay campo fijo en el schema para cuota anual; usar monto_total si existe
            monto_principal = p.get("monto") or p.get("monto_total") or None
            tiene_datos = p.get("fecha_pago") or p.get("medio_pago") or p.get("empresa_pagadora")
            result.append({**base, "tipo": "principal", "numero": None,
                           "monto": monto_principal,
                           "fecha_pago": p.get("fecha_pago"),
                           "tipo_comprobante": p.get("tipo_comprobante", ""),
                           "medio_pago": p.get("medio_pago", ""),
                           "sin_datos_pago": not tiene_datos})

        # 2) Cuotas pagadas sin comprobante
        for c in p.get("cuotas", []):
            if c.get("estado") == "pagado" and not c.get("num_comprobante"):
                tiene_datos = c.get("fecha_pago") or c.get("medio_pago") or p.get("empresa_pagadora")
                result.append({**base, "tipo": "cuota", "numero": c.get("numero"),
                               "monto": c.get("monto"), "fecha_pago": c.get("fecha_pago"),
                               "tipo_comprobante": c.get("tipo_comprobante", ""),
                               "medio_pago": c.get("medio_pago", ""),
                               "sin_datos_pago": not tiene_datos})

        # 3) Pagos parciales sin comprobante
        for pp in p.get("pagos_parciales", []):
            if pp.get("monto") and not pp.get("num_comprobante"):
                tiene_datos = pp.get("fecha_pago") or pp.get("medio_pago") or p.get("empresa_pagadora")
                result.append({**base, "tipo": "parcial", "numero": pp.get("numero"),
                               "monto": pp.get("monto"), "fecha_pago": pp.get("fecha_pago"),
                               "tipo_comprobante": pp.get("tipo_comprobante", ""),
                               "medio_pago": pp.get("medio_pago", ""),
                               "sin_datos_pago": not tiene_datos})

    return sorted(result, key=lambda x: x["nombre"])


def emitir_comprobante(payment_id: str, tipo: str, numero: int | None,
                       num_comprobante: str, tipo_comprobante: str,
                       fecha_emision: str = "", comprobante_id: str = None):
    pid = ObjectId(payment_id)
    fe = fecha_emision.strip() or None
    cid = comprobante_id or None
    if tipo == "principal":
        upd = {
            "num_comprobante": num_comprobante,
            "tipo_comprobante": tipo_comprobante or None,
            "fecha_emision_comprobante": fe,
            "comprobante_emitido": True,
        }
        if cid:
            upd["comprobante_id"] = cid
        payments_col.update_one({"_id": pid}, {"$set": upd})
    elif tipo == "cuota":
        upd = {"cuotas.$.num_comprobante": num_comprobante,
               "cuotas.$.tipo_comprobante": tipo_comprobante or None,
               "cuotas.$.fecha_emision_comprobante": fe}
        if cid:
            upd["cuotas.$.comprobante_id"] = cid
        payments_col.update_one(
            {"_id": pid, "cuotas.numero": numero},
            {"$set": upd},
        )
    elif tipo == "parcial":
        upd = {"pagos_parciales.$.num_comprobante": num_comprobante,
               "pagos_parciales.$.tipo_comprobante": tipo_comprobante or None,
               "pagos_parciales.$.fecha_emision_comprobante": fe}
        if cid:
            upd["pagos_parciales.$.comprobante_id"] = cid
        payments_col.update_one(
            {"_id": pid, "pagos_parciales.numero": numero},
            {"$set": upd},
        )


def get_or_create_payment(member_id: str, periodo: str) -> str:
    """Devuelve el payment_id del socio para el período; lo crea si no existe.
    Usa upsert atómico para evitar duplicados bajo concurrencia."""
    existing = payments_col.find_one({"member_id": member_id, "periodo": periodo}, {"_id": 1})
    if existing:
        return str(existing["_id"])
    socio = members_col.find_one({"member_id": member_id}, {"cuota_desde": 1, "baja": 1, "bajas_anteriores": 1}) or {}
    if primera_cuota_posterior(socio, periodo):
        raise ValueError(f"{member_id} aún no era socio en {periodo}: su primera cuota es la de {socio['cuota_desde']}.")
    if (fuera := fuera_del_padron(socio, periodo)):
        raise ValueError(f"{member_id} no tiene cuota {periodo}: {fuera}.")
    new_id = ObjectId()
    nuevo = {"_id": new_id, "member_id": member_id, "periodo": periodo, "estado": "debe",
             "created_at": datetime.now(timezone.utc)}
    # Nace con la cuota de la categoría del socio (como generar_cobros_periodo y create_member)
    m = members_col.find_one({"member_id": member_id}, {"member_id": 1, "ubicacion": 1, "tipo_socio": 1}) or {}
    producto_id = _producto_cuota_id(periodo, tipo_cuota_de_socio(m)) if m else None
    if producto_id:
        nuevo["producto_id"] = producto_id
    result = payments_col.update_one(
        {"member_id": member_id, "periodo": periodo},
        {"$setOnInsert": nuevo},
        upsert=True,
    )
    if result.upserted_id:
        return str(result.upserted_id)
    # Another process inserted it first
    p = payments_col.find_one({"member_id": member_id, "periodo": periodo}, {"_id": 1})
    return str(p["_id"]) if p else str(new_id)


_TIPOS_CUOTA_COMPLETA = ("cuota_anual", "cuota_provincia")
_TIPOS_FRACCION       = ("fraccionamiento",)
_TIPOS_PARCIAL        = ("parcial",)
_TIPOS_PAGO           = _TIPOS_CUOTA_COMPLETA + _TIPOS_FRACCION + _TIPOS_PARCIAL
_ESTADOS_NO_MODIFICAR = ("pagado", "exonerado", "no_aplica")

_CRUCE_LABELS: dict = {
    "ok":                  ("Cruzado",              "green"),
    "ya_pagado":           ("Ya pagado",             "blue"),
    "no_fk":               ("No vinculado",           "amber"),
    "no_product":          ("Producto no encontrado","red"),
    "tipo_no_pago":        ("Tipo no aplica",        "amber"),
    "sin_periodo":         ("Sin período",            "red"),
    "sin_cuota_num":       ("Sin N° cuota",           "red"),
    "estado_incompatible": ("Estado incompatible",    "amber"),
    "cuota_no_existe":     ("Cuota no existe",        "red"),
    "nota_credito":        ("Con nota de crédito",    "slate"),
    "error":               ("Error interno",          "red"),
}


def _banco_origen_a_pagos(items: list, banco: str, corregir: bool) -> None:
    """El banco desde el que transfirieron, del comprobante a los pagos que salda (por FK). Solo donde falta, salvo que el
    equipo lo acabe de corregir en el comprobante."""
    for it in items:
        if it.get("nc_id") or not ObjectId.is_valid(str(it.get("payment_id") or "")) or not tributos.salda_cuota(it):
            continue
        q, vacio = {"_id": ObjectId(it["payment_id"])}, {} if corregir else {"banco_origen": {"$in": [None, ""]}}
        lista = {"cuota": "cuotas", "parcial": "pagos_parciales"}.get(it.get("tipo_pago"))
        if lista:
            payments_col.update_one({**q, lista: {"$elemMatch": {"numero": it.get("cuota_numero"), **vacio}}},
                                    {"$set": {f"{lista}.$.banco_origen": banco}})
        else:
            payments_col.update_one({**q, **vacio}, {"$set": {"banco_origen": banco}})


def sync_comprobante_to_payments(items: list, numero: str, tipo: str,
                                  fecha_emision: str, empresa: str = "",
                                  comprobante_id: str = None,
                                  medio_pago: str = "",
                                  fecha_pago: str = "", corregido: set | None = None) -> list[dict]:
    """Cruza cada item del comprobante con el payment exacto via FK directa.
    Requiere payment_id + tipo_pago en cada item. Sin ellos el item queda sin sincronizar.
    Un pago (o cuota) que ya estaba pagado recibe del comprobante el método y la fecha que le falten; lo que ya tiene
    solo cambia si el equipo acaba de corregirlo en el comprobante (`corregido`: «medio_pago», «fecha_pago»).
    Una nota de crédito nunca marca pagos: su efecto se aplica con registrar_nota_credito."""
    results: list[dict] = []
    seen: set = set()
    corregido = corregido or set()

    def _dato(clave: str, valor: str, actual) -> str | None:
        """Lo que se escribe en algo ya pagado; None = se queda como está."""
        return valor if valor and valor != actual and (not actual or clave in corregido) else None
    if tipo == "nota_credito":
        return results
    if comprobante_id:
        try:
            _c = comprobantes_col.find_one({"_id": ObjectId(comprobante_id)}, {"tipo": 1, "empresa_id": 1, "banco_origen": 1})
        except Exception:
            _c = None
        if _c and _c.get("tipo") == "nota_credito":
            return results
    # La empresa del comprobante llega al pago por su FK, no por el texto (que puede ser la razón social). Solo una
    # factura dice qué empresa pagó: el cliente de una boleta es una persona y nunca es «empresa pagadora».
    empresa_pago = empresa if tipo == "factura" else None
    empresa_id_comp = str((_c or {}).get("empresa_id") or "") if comprobante_id and tipo == "factura" else ""

    def _res(item: dict, status: str, msg: str) -> dict:
        label, color = _CRUCE_LABELS.get(status, (status, "slate"))
        return {
            "member_id":    item.get("member_id") or "",
            "producto":     item.get("producto_nombre") or item.get("codigo_sunat") or "—",
            "codigo_sunat": item.get("codigo_sunat") or "",
            "status":       status,
            "label":        label,
            "color":        color,
            "msg":          msg,
        }

    if comprobante_id and (_c or {}).get("banco_origen"):
        _banco_origen_a_pagos(items, _c["banco_origen"], "banco_origen" in corregido)

    # Lo que este comprobante cobra por cada pago principal (puede venir en varias líneas): sirve para ver
    # si se cobró menos que el precio (descuento).
    cobrado_por_pago: dict = {}
    producto_por_pago: dict = {}
    for item in items:
        if (item.get("payment_id") and item.get("tipo_pago") == "principal" and not item.get("nc_id")
                and tributos.salda_cuota(item)):
            cobrado_por_pago[item["payment_id"]] = cobrado_por_pago.get(item["payment_id"], 0.0) + _sf(item.get("monto"))
            producto_por_pago.setdefault(item["payment_id"], item.get("producto_id") or "")

    for item in items:
        mid = item.get("member_id")
        if not mid:
            continue
        if not tributos.salda_cuota(item):
            results.append(_res(item, "ok", "Entrada u otra venta: no toca cuotas"))
            continue
        if item.get("nc_id"):
            # Línea anulada o corregida con nota de crédito: su pago lo decidió la nota.
            results.append(_res(item, "nota_credito", "Línea afectada por una nota de crédito: no se sincroniza"))
            continue

        monto        = _sf(item.get("monto"))
        direct_pid   = item.get("payment_id")
        direct_tipo  = item.get("tipo_pago")
        direct_cuota = item.get("cuota_numero")

        # ── FAST PATH: FK directa ────────────────────────────────────────────
        if direct_pid and direct_tipo:
            key = (direct_pid, direct_tipo, direct_cuota)
            if key in seen:
                continue
            seen.add(key)
            try:
                pay = payments_col.find_one({"_id": ObjectId(direct_pid)},
                                            {"estado": 1, "cuotas": 1, "fecha_pago": 1, "medio_pago": 1})
            except Exception:
                results.append(_res(item, "error", "payment_id inválido (FK directa)"))
                continue
            if not pay:
                results.append(_res(item, "error", "Payment no encontrado (FK directa)"))
                continue

            if direct_tipo == "principal":
                current_estado = pay.get("estado")
                if current_estado in _ESTADOS_NO_MODIFICAR:
                    # Ya finalizado: vincula el comprobante y completa fecha y método, sin cambiar estado.
                    fp = (_dato("fecha_pago", fecha_pago, pay.get("fecha_pago"))
                          or (fecha_emision or None if not pay.get("fecha_pago") else None))
                    update_payment(direct_pid, estado=current_estado,
                                   num_comprobante=numero, tipo_comprobante=tipo,
                                   fecha_emision_comprobante=fecha_emision or None,
                                   fecha_pago=fp, medio=_dato("medio_pago", medio_pago, pay.get("medio_pago")),
                                   empresa=empresa_pago, empresa_id=empresa_id_comp or None,
                                   comprobante_id=comprobante_id)
                    results.append(_res(item, "ok",
                        f"Comprobante vinculado (estado '{current_estado}' preservado)"))
                else:
                    # Pago completo (tipo principal) siempre resulta en "pagado".
                    # Si había un fraccionamiento con cuotas sin pagar, se cancela el plan.
                    if current_estado == "fraccionamiento":
                        cuotas = pay.get("cuotas") or []
                        ninguna_pagada = not any(c.get("estado") == "pagado" for c in cuotas)
                        if ninguna_pagada:
                            payments_col.update_one(
                                {"_id": ObjectId(direct_pid)},
                                {"$set": {"cuotas": []}},
                            )
                    update_payment(direct_pid, estado="pagado",
                                   fecha_pago=fecha_pago or fecha_emision or None,
                                   num_comprobante=numero, tipo_comprobante=tipo,
                                   fecha_emision_comprobante=fecha_emision or None,
                                   empresa=empresa_pago, empresa_id=empresa_id_comp or None,
                                   medio=medio_pago or None,
                                   comprobante_id=comprobante_id)
                    results.append(_res(item, "ok", "Pago marcado como pagado"))
                try:
                    _detectar_descuento(direct_pid, round(cobrado_por_pago.get(direct_pid, 0.0), 2),
                                        producto_por_pago.get(direct_pid, ""), comprobante_id, numero)
                    if item.get("descuento_motivo"):
                        _p = payments_col.find_one({"_id": ObjectId(direct_pid)}, {"descuento": 1}) or {}
                        _d = _p.get("descuento") or {}
                        if _d.get("comprobante_id") == comprobante_id and not _d.get("confirmado"):
                            payments_col.update_one({"_id": ObjectId(direct_pid)}, {"$set": {
                                "descuento.motivo": str(item["descuento_motivo"])[:120], "descuento.confirmado": True}})
                except Exception as e:
                    print(f"[db] Descuento de {direct_pid}: {e}")

            elif direct_tipo == "cuota":
                cuotas = pay.get("cuotas") or []
                target = next((c for c in cuotas if c.get("numero") == direct_cuota), None)
                if not target:
                    results.append(_res(item, "cuota_no_existe",
                        f"Cuota #{direct_cuota} no existe"))
                    continue
                if target.get("estado") == "pagado":
                    # Cuota ya pagada: vincula el comprobante y completa lo que falte (update_cuota siempre escribe
                    # la fecha: sin pasarla quedaba vacía)
                    update_cuota(direct_pid, direct_cuota, estado="pagado",
                                 fecha_pago=(_dato("fecha_pago", fecha_pago, target.get("fecha_pago"))
                                             or target.get("fecha_pago") or fecha_emision or None),
                                 medio_pago=_dato("medio_pago", medio_pago, target.get("medio_pago")),
                                 num_comprobante=numero, tipo_comprobante=tipo,
                                 comprobante_id=comprobante_id)
                    results.append(_res(item, "ok",
                        f"Comprobante vinculado en cuota #{direct_cuota} (ya estaba pagada)"))
                else:
                    update_cuota(direct_pid, direct_cuota, estado="pagado",
                                 fecha_pago=fecha_pago or fecha_emision or None,
                                 num_comprobante=numero, tipo_comprobante=tipo,
                                 medio_pago=medio_pago or None,
                                 comprobante_id=comprobante_id)
                    results.append(_res(item, "ok", f"Cuota #{direct_cuota} marcada como pagada"))

            elif direct_tipo == "parcial":
                # Idempotency: if a partial with this comprobante_id already exists, update it
                existing_pay = payments_col.find_one(
                    {"_id": ObjectId(direct_pid), "pagos_parciales.comprobante_id": comprobante_id},
                    {"pagos_parciales.$": 1},
                ) if comprobante_id else None
                if existing_pay and existing_pay.get("pagos_parciales"):
                    existing_num = existing_pay["pagos_parciales"][0].get("numero")
                    update_pago_parcial(direct_pid, existing_num, monto=monto,
                                        fecha_pago=fecha_pago or fecha_emision or None,
                                        num_comprobante=numero, tipo_comprobante=tipo,
                                        medio=medio_pago or None,
                                        comprobante_id=comprobante_id)
                    results.append(_res(item, "ok", f"Pago parcial #{existing_num} actualizado"))
                else:
                    add_pago_parcial(direct_pid, monto=monto,
                                     fecha_pago=fecha_pago or fecha_emision or None,
                                     num_comprobante=numero, tipo_comprobante=tipo,
                                     medio=medio_pago or None,
                                     comprobante_id=comprobante_id)
                    results.append(_res(item, "ok", f"Pago parcial de S/ {monto:.2f} registrado"))
            continue

        # ── SIN FK: no se sincroniza ─────────────────────────────────────────
        results.append(_res(item, "no_fk",
            "Sin payment_id + tipo_pago — vincula el comprobante desde Cobranzas"))

    return results


def mark_payment_empresa(payment_id: str, empresa: str, num_comprobante: str,
                          tipo_comprobante: str, fecha_emision: str,
                          comprobante_id: str | None = None, empresa_id: str | None = None):
    """Marca el pago principal como pagado por empresa y registra el comprobante."""
    from bson import ObjectId
    emp_doc = empresa_de(empresa_id=empresa_id or "", campos={"_id": 1})
    empresa_id = str(emp_doc["_id"]) if emp_doc else None
    payments_col.update_one(
        {"_id": ObjectId(payment_id)},
        {"$set": {
            "estado":             "pagado",
            "empresa_pagadora":   empresa,
            "empresa_id":         empresa_id,
            "num_comprobante":    num_comprobante or None,
            "comprobante_id":     comprobante_id or None,
            "tipo_comprobante":   tipo_comprobante or None,
            "fecha_emision_comprobante": fecha_emision or None,
            "comprobante_emitido": bool(num_comprobante),
        }},
    )


# ── Marketing ─────────────────────────────────────────────────────────────────

def get_marketing_stats(periodo: str | None = None) -> dict:
    periodo = _periodo_o_actual(periodo)
    total_activos = members_col.count_documents({"estado": "activo"})
    con_email = members_col.count_documents({
        "estado": "activo",
        "emails": {"$elemMatch": {"estado": "habilitado"}},
    })

    by_titulo = list(members_col.aggregate([
        {"$match": {"estado": "activo"}},
        {"$group": {"_id": "$titulo", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$limit": 12},
    ]))
    by_ubicacion = list(members_col.aggregate([
        {"$match": {"estado": "activo"}},
        {"$group": {"_id": "$ubicacion", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]))
    by_pago = list(payments_col.aggregate([
        {"$match": {"periodo": periodo}},
        {"$group": {"_id": "$estado", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]))
    by_empresa = list(payments_col.aggregate([
        {"$match": {"periodo": periodo, "empresa_pagadora": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$empresa_pagadora", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$limit": 8},
    ]))

    return {
        "total_activos": total_activos,
        "con_email": con_email,
        "sin_email": total_activos - con_email,
        "by_titulo":    [{"label": d["_id"] or "Sin título",    "count": d["count"]} for d in by_titulo],
        "by_ubicacion": [{"label": d["_id"] or "Sin ubicación", "count": d["count"]} for d in by_ubicacion],
        "by_pago":      [{"label": d["_id"] or "Sin estado",    "count": d["count"]} for d in by_pago],
        "by_empresa":   [{"label": d["_id"],                    "count": d["count"]} for d in by_empresa],
    }


def get_marketing_emails(titulo: str = "", ubicacion: str = "",
                          estado_pago: str = "", empresa: str = "",
                          periodo: str | None = None) -> list:
    periodo = _periodo_o_actual(periodo)
    q: dict = {"estado": "activo", "emails": {"$elemMatch": {"estado": "habilitado"}}}
    if titulo:
        q["titulo"] = titulo
    if ubicacion:
        q["ubicacion"] = ubicacion

    members = list(members_col.find(q, {
        "member_id": 1, "apellidos": 1, "nombres": 1,
        "titulo": 1, "ubicacion": 1, "centro_trabajo": 1, "emails": 1,
    }))

    if estado_pago or empresa:
        pay_q: dict = {"periodo": periodo}
        if estado_pago:
            pay_q["estado"] = estado_pago
        if empresa:
            pay_q.update(_build_empresa_filter(empresa))
        a_cargo = pagos_a_cargo_de_empresa() if estado_pago in catalogos.ESTADOS_CON_DEUDA else {}
        valid_ids = {p["member_id"] for p in payments_col.find(pay_q, {"member_id": 1, "estado": 1})
                     if not a_cargo_de_empresa(p, a_cargo)}
        members = [m for m in members if m["member_id"] in valid_ids]

    member_ids = [m["member_id"] for m in members]
    pay_map = {
        p["member_id"]: p.get("estado", "")
        for p in payments_col.find(
            {"member_id": {"$in": member_ids}, "periodo": periodo},
            {"member_id": 1, "estado": 1},
        )
    }

    result = []
    for m in members:
        habilitados = [e["email"] for e in m.get("emails", []) if e.get("estado") == "habilitado"]
        principal   = correo_principal(m)
        if not principal:
            continue
        secundarios = [e for e in habilitados if e != principal]
        result.append({
            "member_id":       m["member_id"],
            "nombre":          f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip(),
            "email":           principal,
            "email_secundario": secundarios[0] if secundarios else "",
            "titulo":          m.get("titulo", ""),
            "ubicacion":       m.get("ubicacion", ""),
            "centro_trabajo":  m.get("centro_trabajo", ""),
            "estado_pago":     pay_map.get(m["member_id"], ""),
        })

    return sorted(result, key=lambda x: x["nombre"])


# ── Campañas por lotes ─────────────────────────────────────────────────────────

campanas_col = _db["campanas"]


def create_campana(asunto: str, cuerpo: str, fuente: str, filtros: dict,
                   destinatarios: list, disclaimer: bool = True) -> str:
    """fuente: 'socios' | 'publico'. Congela la lista completa de destinatarios."""
    from datetime import datetime, timezone
    ahora = datetime.now(timezone.utc)
    dest_docs = [
        {
            "email":      d.get("email", ""),
            "nombre":     d.get("nombre", "") or d.get("nombres", ""),
            "apellido":   d.get("apellido", "") or d.get("apellidos", ""),
            "id":         str(d.get("member_id") or d.get("_id") or ""),
            "estado":     "pendiente",
            "enviado_at": None,
            "rebotado":   False,
            "error":      None,
        }
        for d in destinatarios if d.get("email")
    ]
    doc = {
        "asunto":        asunto.strip(),
        "cuerpo":        cuerpo.strip(),
        "fuente":        fuente,
        "filtros":       filtros,
        "disclaimer":    disclaimer,
        "estado":        "pendiente",
        "total":         len(dest_docs),
        "enviados":      0,
        "fallidos":      0,
        "rebotados":     0,
        "destinatarios": dest_docs,
        "created_at":    ahora,
        "updated_at":    ahora,
    }
    return str(campanas_col.insert_one(doc).inserted_id)


def get_campanas(limit: int = 50) -> list:
    docs = list(campanas_col.find({}, {"destinatarios": 0}).sort("created_at", -1).limit(limit))
    return _clean(docs)


def get_campana(campana_id: str) -> dict | None:
    from bson import ObjectId
    try:
        doc = campanas_col.find_one({"_id": ObjectId(campana_id)})
    except Exception:
        return None
    return _clean(doc) if doc else None


def marcar_rebote_campana(email: str) -> None:
    """Llamado desde el webhook de Brevo: marca el email como rebotado en todas las campañas activas."""
    from datetime import datetime, timezone
    campanas_col.update_many(
        {"destinatarios": {"$elemMatch": {"email": email, "estado": "enviado"}}},
        {"$set":  {"destinatarios.$[elem].rebotado": True},
         "$inc":  {"rebotados": 1}},
        array_filters=[{"elem.email": email, "elem.estado": "enviado"}],
    )


def delete_campana(campana_id: str) -> None:
    from bson import ObjectId
    campanas_col.delete_one({"_id": ObjectId(campana_id)})


# ── Comunicaciones ─────────────────────────────────────────────────────────────

comunicaciones_col = _db.comunicaciones
plantillas_col     = _db.plantillas_comunicaciones

_PLANTILLAS_DEFAULT = [
    {
        "key": "libre",
        "nombre": "Libre",
        "asunto": "",
        "cuerpo": "",
        "orden": 0,
    },
    {
        "key": "recordatorio",
        "nombre": "Recordatorio cuota",
        "asunto": "Recordatorio de cuota IPIDET",
        "cuerpo": (
            "Estimado/a asociado/a,\n\n"
            "Le recordamos que tiene pendiente el pago de su cuota anual de membresía IPIDET.\n\n"
            "Para realizar su pago o consultar opciones de fraccionamiento, comuníquese con nosotros.\n\n"
            "Cordialmente,\nEquipo IPIDET"
        ),
        "orden": 1,
    },
    {
        "key": "mora",
        "nombre": "Aviso de mora",
        "asunto": "Aviso de mora — IPIDET",
        "cuerpo": (
            "Estimado/a asociado/a,\n\n"
            "Le informamos que su cuota de membresía se encuentra vencida. "
            "Le pedimos regularizar su situación a la brevedad posible para mantener los beneficios de su membresía.\n\n"
            "Para coordinar el pago, comuníquese con nosotros.\n\n"
            "Cordialmente,\nEquipo IPIDET"
        ),
        "orden": 2,
    },
    {
        "key": "evento",
        "nombre": "Invitación a evento",
        "asunto": "Invitación — Próximo evento IPIDET",
        "cuerpo": (
            "Estimado/a asociado/a,\n\n"
            "Tenemos el agrado de invitarle al próximo evento organizado por IPIDET.\n\n"
            "[Detalla aquí: nombre del evento, fecha, hora, modalidad y enlace de inscripción]\n\n"
            "Esperamos contar con su presencia.\n\n"
            "Cordialmente,\nEquipo IPIDET"
        ),
        "orden": 3,
    },
    {
        "key": "actualizacion_datos",
        "nombre": "Actualización de datos",
        "asunto": "Actualización de datos — IPIDET",
        "cuerpo": (
            "Estimado/a asociado/a,\n\n"
            "Nos comunicamos para solicitarle la actualización de sus datos en nuestra base de socios "
            "(correo electrónico, celular, centro de trabajo y DNI).\n\n"
            "Puede enviarnos sus datos actualizados respondiendo a este correo.\n\n"
            "Su información actualizada nos permite brindarle un mejor servicio y mantenerle informado/a "
            "sobre las actividades y beneficios de IPIDET.\n\n"
            "Agradecemos su colaboración.\n\n"
            "Cordialmente,\nEquipo IPIDET"
        ),
        "orden": 4,
    },
]


def get_plantillas(tipo: str = "") -> list:
    q: dict = {"activa": {"$ne": False}}
    if tipo:
        q["$or"] = [{"tipo": tipo}, {"tipo": {"$exists": False}}] if tipo == "socios" else [{"tipo": tipo}]
    docs = list(plantillas_col.find(q).sort("orden", 1))
    if not docs and not tipo:
        _seed_plantillas()
        docs = list(plantillas_col.find(q).sort("orden", 1))
    return [_clean(d) for d in docs]


def _seed_plantillas():
    now = datetime.now(timezone.utc)
    for p in _PLANTILLAS_DEFAULT:
        plantillas_col.update_one(
            {"key": p["key"]},
            {"$setOnInsert": {**p, "activa": True, "created_at": now}},
            upsert=True,
        )


def create_plantilla(nombre: str, asunto: str, cuerpo: str, tipo: str = "socios") -> str:
    max_orden = plantillas_col.find_one(sort=[("orden", -1)]) or {}
    orden = (max_orden.get("orden") or 0) + 1
    import uuid as _uuid
    key = _uuid.uuid4().hex[:8]
    result = plantillas_col.insert_one({
        "key": key,
        "nombre": nombre,
        "asunto": asunto,
        "cuerpo": cuerpo,
        "tipo": tipo,
        "orden": orden,
        "activa": True,
        "created_at": datetime.now(timezone.utc),
    })
    return str(result.inserted_id)


def update_plantilla(plantilla_id: str, nombre: str = None, asunto: str = None, cuerpo: str = None, tipo: str = None):
    fields: dict = {"updated_at": datetime.now(timezone.utc)}
    if nombre is not None:
        fields["nombre"] = nombre
    if asunto is not None:
        fields["asunto"] = asunto
    if cuerpo is not None:
        fields["cuerpo"] = cuerpo
    if tipo is not None:
        fields["tipo"] = tipo
    plantillas_col.update_one({"_id": ObjectId(plantilla_id)}, {"$set": fields})


def delete_plantilla(plantilla_id: str):
    plantillas_col.update_one(
        {"_id": ObjectId(plantilla_id)},
        {"$set": {"activa": False}},
    )


def get_comunicacion_destinatarios(
    periodo: str | None = None,
    estados_pago: list[str] | None = None,
    empresa: str = "",
    ubicacion: str = "",
    titulo: str = "",
    centro_trabajo: str = "",
    keywords: str = "",
    excluir_estados_pago: list[str] | None = None,
    excluir_empresa: str = "",
    excluir_ubicacion: str = "",
    excluir_titulo: str = "",
    excluir_centro_trabajo: str = "",
    excluir_keywords: str = "",
    excluir_ids: list[str] | None = None,
    evento_id: str = "",
    evento_relacion: str = "",
    ingreso_web: str = "",
) -> list:
    """Socios activos con email habilitado que coincidan con los filtros.

    evento_id + evento_relacion (asistio | inscrito | no_asistio | no_inscrito): según su relación con
    ese evento, por la plataforma (inscritos) o por Zoom (zoom_registrants unido por member_id).
    ingreso_web (conexion_web.FILTROS: nunca | ingreso | sin_completar): si ya ingresó a la página web."""
    periodo = _periodo_o_actual(periodo)
    q: dict = {
        "estado": "activo",
        "emails": {"$elemMatch": {"estado": "habilitado"}},
        "excluir_comunicaciones": {"$ne": True},
    }
    if titulo:
        q["titulo"] = titulo
    if ubicacion:
        q["ubicacion"] = ubicacion
    if centro_trabajo:
        q["centro_trabajo"] = {"$regex": _re.escape(centro_trabajo.strip()), "$options": "i"}
    if keywords:
        kw = _re.escape(keywords.strip())
        q["$and"] = q.pop("$and", []) + [{"$or": [
            {"apellidos":     {"$regex": kw, "$options": "i"}},
            {"nombres":       {"$regex": kw, "$options": "i"}},
            {"centro_trabajo":{"$regex": kw, "$options": "i"}},
            {"notas":         {"$regex": kw, "$options": "i"}},
        ]}]
    if excluir_titulo:
        q["titulo"] = {**q.get("titulo", {}), "$ne": excluir_titulo} if isinstance(q.get("titulo"), dict) else {"$ne": excluir_titulo}
    if excluir_ubicacion:
        q["ubicacion"] = {**q.get("ubicacion", {}), "$ne": excluir_ubicacion} if isinstance(q.get("ubicacion"), dict) else {"$ne": excluir_ubicacion}
    if excluir_centro_trabajo:
        q["centro_trabajo"] = {
            **(q["centro_trabajo"] if isinstance(q.get("centro_trabajo"), dict) else {}),
            "$not": {"$regex": _re.escape(excluir_centro_trabajo.strip()), "$options": "i"},
        }
    if excluir_keywords:
        kw_ex = _re.escape(excluir_keywords.strip())
        q["$and"] = q.pop("$and", []) + [{"$nor": [
            {"apellidos":     {"$regex": kw_ex, "$options": "i"}},
            {"nombres":       {"$regex": kw_ex, "$options": "i"}},
            {"centro_trabajo":{"$regex": kw_ex, "$options": "i"}},
            {"notas":         {"$regex": kw_ex, "$options": "i"}},
        ]}]

    members = list(members_col.find(q, {
        "member_id": 1, "apellidos": 1, "nombres": 1,
        "titulo": 1, "ubicacion": 1, "emails": 1,
    }))

    # Filtros de pago solo aplican cuando hay un período definido
    if periodo and (estados_pago or empresa):
        pay_q: dict = {"periodo": periodo}
        if estados_pago:
            pay_q["estado"] = {"$in": estados_pago}
        a_cargo = pagos_a_cargo_de_empresa() if set(estados_pago or []) & set(catalogos.ESTADOS_CON_DEUDA) else {}
        if empresa:
            pay_q.update(_build_empresa_filter(empresa))
        valid_ids = {p["member_id"] for p in payments_col.find(pay_q, {"member_id": 1, "estado": 1})
                     if not a_cargo_de_empresa(p, a_cargo)}   # esa deuda se le cobra a su empresa
        members = [m for m in members if m["member_id"] in valid_ids]

    if periodo and (excluir_estados_pago or excluir_empresa):
        ex_q: dict = {"periodo": periodo}
        if excluir_estados_pago:
            ex_q["estado"] = {"$in": excluir_estados_pago}
        if excluir_empresa:
            ex_q.update(_build_empresa_filter(excluir_empresa))
        excluded_ids = {p["member_id"] for p in payments_col.find(ex_q, {"member_id": 1})}
        members = [m for m in members if m["member_id"] not in excluded_ids]

    if excluir_ids:
        excluir_set = set(excluir_ids)
        members = [m for m in members if m["member_id"] not in excluir_set]

    if evento_id and evento_relacion in ("asistio", "inscrito", "no_asistio", "no_inscrito"):
        inscritos, asistieron = socios_de_evento(evento_id)
        regla = {"asistio": lambda mid: mid in asistieron,
                 "inscrito": lambda mid: mid in inscritos,
                 "no_asistio": lambda mid: mid in inscritos and mid not in asistieron,
                 "no_inscrito": lambda mid: mid not in inscritos}[evento_relacion]
        members = [m for m in members if regla(m["member_id"])]

    if ingreso_web:
        from webapp import conexion_web
        cuentas_web = conexion_web.cuentas()
        members = [m for m in members if conexion_web.cumple(m, ingreso_web, cuentas_web)]

    member_ids = [m["member_id"] for m in members]
    pay_map = {}
    if periodo and member_ids:
        pay_map = {
            p["member_id"]: p.get("estado", "")
            for p in payments_col.find(
                {"member_id": {"$in": member_ids}, "periodo": periodo},
                {"member_id": 1, "estado": 1},
            )
        }

    result = []
    for m in members:
        email = correo_principal(m)
        if not email:
            continue
        emails_cc = [
            e["email"] for e in m.get("emails", [])
            if e.get("estado") == "habilitado" and e["email"] != email
        ]
        result.append({
            "member_id":   m["member_id"],
            "nombre":      f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip(),
            "email":       email,
            "emails_cc":   emails_cc,
            "titulo":      m.get("titulo", ""),
            "ubicacion":   m.get("ubicacion", ""),
            "estado_pago": pay_map.get(m["member_id"], "sin registro") if periodo else "",
        })

    return sorted(result, key=lambda x: x["nombre"])


def save_comunicacion_log(asunto: str, plantilla: str, filtros: dict,
                           destinatarios: list, usuario: str = "",
                           fallidos_detalle: list | None = None,
                           campania: str = "", cuerpo: str = "") -> str:
    from datetime import datetime, timezone
    fd = fallidos_detalle or []
    member_ids_enviados = [
        d.get("member_id") for d in destinatarios
        if d.get("member_id")
    ]
    doc = {
        "fecha":               datetime.now(timezone.utc),
        "usuario":             usuario,
        "asunto":              asunto,
        "plantilla":           plantilla,
        "filtros":             filtros,
        "total_enviados":      len(destinatarios) - len(fd),
        "total_fallidos":      len(fd),
        "fallidos_detalle":    fd,
        "destinatarios":       destinatarios,
        "member_ids_enviados": member_ids_enviados,
    }
    if campania:
        doc["campania"] = campania
    if cuerpo:
        # Texto del mensaje (sin personalizar): el agente de correos lo usa para responder consultas sobre él.
        doc["cuerpo"] = cuerpo[:20000]
    try:   # cobranza: se marca y se guarda la deuda de cada uno al enviar, para medir después lo que se recuperó
        from webapp import cobranza
        if cobranza.es_de_cobranza(asunto, cuerpo, plantilla, filtros):
            doc["cobranza"] = True
            fallidos = {f.get("email") for f in fd}
            ok_ids = [d.get("member_id") for d in destinatarios if d.get("member_id") and d.get("email") not in fallidos]
            doc["member_ids_enviados"] = ok_ids
            doc["deuda_al_enviar"] = cobranza.foto_de_deuda(ok_ids)
    except Exception as e:   # noqa: BLE001 — el registro del envío nunca falla por esto
        print(f"[comunicaciones] marca de cobranza: {e}")
    return str(comunicaciones_col.insert_one(doc).inserted_id)


def comunicaciones_de_socio(member_id: str, limite: int = 40) -> list[dict]:
    """Los correos que se le enviaron desde Comunicaciones (por `member_id`), del más reciente al más antiguo."""
    from webapp import variables_correo
    salida = []
    for c in comunicaciones_col.find({"destinatarios.member_id": member_id},
                                     {"fecha": 1, "asunto": 1, "usuario": 1, "cobranza": 1, "filtros.periodo": 1,
                                      "fallidos_detalle": 1, "destinatarios": {"$elemMatch": {"member_id": member_id}}}
                                     ).sort("fecha", -1).limit(limite):
        d = (c.get("destinatarios") or [{}])[0]
        periodo = (c.get("filtros") or {}).get("periodo") or str(c["fecha"].year)
        asunto = variables_correo.sustituir(c.get("asunto") or "", d, {"periodo": periodo})
        salida.append({"fecha": c["fecha"], "asunto": asunto, "email": d.get("email") or "", "usuario": c.get("usuario") or "",
                       "cobranza": bool(c.get("cobranza")),
                       "fallo": any(f.get("email") == d.get("email") for f in c.get("fallidos_detalle") or [])})
    return salida


def get_campania_info(campania_nombre: str) -> dict:
    """Retorna lotes enviados y member_ids acumulados para una campaña."""
    if not campania_nombre.strip():
        return {"campania": "", "num_lotes": 0, "total_enviados": 0, "member_ids_enviados": [], "ultima_fecha": None}
    lotes = list(comunicaciones_col.find(
        {"campania": campania_nombre},
        {"member_ids_enviados": 1, "fecha": 1, "total_enviados": 1},
    ).sort("fecha", 1))
    seen: set = set()
    all_ids: list = []
    for lote in lotes:
        for mid in (lote.get("member_ids_enviados") or []):
            if mid and mid not in seen:
                seen.add(mid)
                all_ids.append(mid)
    return {
        "campania":            campania_nombre,
        "num_lotes":           len(lotes),
        "total_enviados":      len(all_ids),
        "member_ids_enviados": all_ids,
        "ultima_fecha":        lotes[-1]["fecha"].isoformat() if lotes else None,
    }


def get_campanias_recientes(limit: int = 10) -> list:
    """Retorna las campañas más recientes con conteo acumulado."""
    pipeline = [
        {"$match": {"campania": {"$exists": True, "$nin": ["", None]}}},
        {"$group": {
            "_id":            "$campania",
            "num_lotes":      {"$sum": 1},
            "total_enviados": {"$sum": "$total_enviados"},
            "ultima_fecha":   {"$max": "$fecha"},
        }},
        {"$sort": {"ultima_fecha": -1}},
        {"$limit": limit},
    ]
    return [
        {
            "nombre":         d["_id"],
            "num_lotes":      d["num_lotes"],
            "total_enviados": d["total_enviados"],
            "ultima_fecha":   d["ultima_fecha"].isoformat() if d.get("ultima_fecha") else None,
        }
        for d in comunicaciones_col.aggregate(pipeline)
    ]


def get_comunicaciones_history(limit: int = 20) -> list:
    docs = list(comunicaciones_col.find(
        {}, {"destinatarios": 0}
    ).sort("fecha", -1).limit(limit))
    return _clean(docs)


def get_member_titulos() -> list[str]:
    """Para las listas de los formularios (se recuerda un momento, como los catálogos)."""
    return list(catalogos._cached("titulos_socios", lambda: sorted(
        members_col.distinct("titulo", {"estado": "activo", "titulo": {"$nin": [None, ""]}}))))


def get_publico_titulos() -> list[str]:
    """Títulos distintos en la colección publico (incluye los que vienen de Zoom)."""
    raw = publico_col.distinct("titulo", {"titulo": {"$nin": [None, ""]}})
    return sorted(set(raw))


def get_member_ubicaciones() -> list[str]:
    return list(catalogos._cached("ubicaciones_socios", lambda: sorted(
        members_col.distinct("ubicacion", {"estado": "activo", "ubicacion": {"$nin": [None, ""]}}))))


# ── WooCommerce ↔ MongoDB cross-reference ──────────────────────────────────────

def get_wc_payment(order_id: int) -> dict | None:
    """Busca el pago en MongoDB que corresponde a una orden WC (pagado_por = 'WC#<id>')."""
    tag = f"WC#{order_id}"
    cuota_numero = None
    pay = payments_col.find_one({"pagado_por": tag})
    if not pay:
        pay = payments_col.find_one({"cuotas.pagado_por": tag})
        if pay:
            for c in pay.get("cuotas", []):
                if c.get("pagado_por") == tag:
                    cuota_numero = c.get("numero")
                    break
    if not pay:
        return None
    member = members_col.find_one({"member_id": pay["member_id"]}, {"nombres": 1, "apellidos": 1})
    result = _clean(pay)
    result["nombre_completo"] = f"{member.get('apellidos','').strip()}, {member.get('nombres','').strip()}".strip(", ") if member else ""
    if cuota_numero is not None:
        result["cuota_numero"] = cuota_numero
    return result


def get_wc_payment_by_wp_user_id(wp_user_id: int, periodo: str = None) -> dict | None:
    """Busca el socio por wp_user_id y, si hay periodo, su pago correspondiente."""
    member = members_col.find_one({"wp_user_id": wp_user_id}, {"member_id": 1, "nombres": 1, "apellidos": 1})
    if not member:
        return None
    nombre = f"{member.get('apellidos','').strip()}, {member.get('nombres','').strip()}".strip(", ")
    if periodo:
        pay = payments_col.find_one({"member_id": member["member_id"], "periodo": periodo})
        if pay:
            result = _clean(pay)
            result["nombre_completo"] = nombre
            return result
    return {"member_id": member["member_id"], "nombre_completo": nombre, "solo_socio": True}


def get_member_by_email_exact(email: str) -> dict | None:
    """Busca un socio cuyo array emails[] contenga este email (case-insensitive)."""
    email = email.strip().lower()
    member = members_col.find_one(
        {"emails.email": {"$regex": f"^{_re.escape(email)}$", "$options": "i"}},
        {"member_id": 1, "nombres": 1, "apellidos": 1, "estado": 1, "emails": 1},
    )
    return _clean(member) if member else None


def vincular_wp_usuario(wc_email: str, member_id: str, wp_user_id: int = None) -> dict:
    """
    Vincula un usuario de WordPress a un socio MongoDB:
    agrega el email WC al array emails[] y guarda el wp_user_id permanente.
    """
    wc_email = wc_email.strip().lower()
    member = members_col.find_one({"member_id": member_id}, {"emails": 1, "nombres": 1, "apellidos": 1})
    if not member:
        return {"ok": False, "error": f"Socio {member_id} no encontrado"}

    existing = [e.get("email", "").lower() for e in member.get("emails", [])]
    update: dict = {}
    if wc_email not in existing:
        update["$addToSet"] = {"emails": {"email": wc_email, "estado": "habilitado", "principal": False}}
    if wp_user_id:
        update.setdefault("$set", {})["wp_user_id"] = wp_user_id

    if update:
        members_col.update_one({"member_id": member_id}, update)

    action = "already_exists" if wc_email in existing and not wp_user_id else "linked"
    return {"ok": True, "action": action, "member_id": member_id}


def vincular_wc_order(order_id: int, member_id: str, wc_email: str, periodo: str, cuota_numero: int = None) -> dict:
    """
    Vincula una orden WC a un socio de MongoDB:
    1. Agrega el email de WC al socio (si no lo tiene ya).
    2. Si se indica periodo, marca el pago de ese período con pagado_por = 'WC#<order_id>'
       (y lo crea si no existe). Sin periodo solo vincula el email.
    Devuelve {"ok": True} o {"ok": False, "error": "..."}.
    """
    member = members_col.find_one({"member_id": member_id}, {"emails": 1})
    if not member:
        return {"ok": False, "error": f"Socio {member_id} no encontrado"}

    # 1. Agregar email WC si no existe
    wc_email_l = wc_email.strip().lower()
    existing = [e.get("email", "").lower() for e in member.get("emails", [])]
    if wc_email_l and wc_email_l not in existing:
        members_col.update_one(
            {"member_id": member_id},
            {"$addToSet": {"emails": {"email": wc_email_l, "estado": "habilitado", "principal": False}}},
        )

    # 2. Actualizar pago del período (opcional)
    if not periodo:
        return {"ok": True, "action": "linked_email_only"}

    tag = f"WC#{order_id}"
    pay = payments_col.find_one({"member_id": member_id, "periodo": periodo})
    if pay:
        if cuota_numero is not None:
            payments_col.update_one(
                {"_id": pay["_id"], "cuotas.numero": cuota_numero},
                {"$set": {"cuotas.$.pagado_por": tag}},
            )
            return {"ok": True, "payment_id": str(pay["_id"]), "action": "cuota_updated", "cuota_numero": cuota_numero}
        payments_col.update_one({"_id": pay["_id"]}, {"$set": {"pagado_por": tag}})
        return {"ok": True, "payment_id": str(pay["_id"]), "action": "updated"}
    else:
        # No existe registro de pago para ese período — lo creamos en estado "pagado"
        new_pay = {
            "member_id": member_id,
            "periodo": periodo,
            "estado": "pagado",
            "pagado_por": tag,
            "empresa_pagadora": None,
            "fecha_pago": None,
            "medio_pago": "WooCommerce",
            "num_comprobante": None,
            "tipo_comprobante": None,
            "link_constancia": None,
            "raw_original": "",
        }
        result = payments_col.insert_one(new_pay)
        return {"ok": True, "payment_id": str(result.inserted_id), "action": "created"}


def get_wc_payment_by_email(email: str, periodo: str | None) -> dict | None:
    """Busca socio por email. Si hay período, intenta traer también el pago; si no, devuelve solo el socio."""
    member = members_col.find_one(
        {"emails.email": {"$regex": f"^{_re.escape(email)}$", "$options": "i"}},
        {"member_id": 1, "nombres": 1, "apellidos": 1},
    )
    if not member:
        return None
    nombre = f"{member.get('apellidos','').strip()}, {member.get('nombres','').strip()}".strip(", ")
    if periodo:
        pay = payments_col.find_one({"member_id": member["member_id"], "periodo": periodo})
        if pay:
            result = _clean(pay)
            result["nombre_completo"] = nombre
            return result
    return {"member_id": member["member_id"], "nombre_completo": nombre, "solo_socio": True}


# ── Facturas a crédito ────────────────────────────────────────────────────────


# ── Eventos ───────────────────────────────────────────────────────────────────

eventos_col = _db.eventos_ipidet


def _q_eventos(search: str = "", estado: str = "", origen: str = "", tipo: str = "", anio: str = "") -> dict:
    q: dict = {}
    if search:
        q["$or"] = [
            {"titulo": {"$regex": _re.escape(search), "$options": "i"}},
            {"lugar":  {"$regex": _re.escape(search), "$options": "i"}},
        ]
    if estado:
        q["estado"] = estado
    if origen == "plataforma":     # creados en el panel (con inscritos, Zoom, cobros…)
        q["origen.wp_id"] = {"$exists": False}
    elif origen == "archivo":      # traídos de la página anterior (WordPress)
        q["origen.wp_id"] = {"$exists": True}
    if tipo == "sin":
        q["tipo_evento"] = {"$in": [None, ""]}
    elif tipo:
        q["tipo_evento"] = tipo
    if _re.fullmatch(r"\d{4}", anio or ""):
        q["fecha"] = {"$regex": f"^{anio}-"}
    return q


def get_eventos(search: str = "", estado: str = "", page: int = 1, per_page: int = 40,
                origen: str = "", tipo: str = "", anio: str = ""):
    """Del más reciente al más antiguo, en las páginas y dentro de cada página (pedido del usuario, 2026-11-29).
    Antes iba de antiguo a reciente: con el archivo de WordPress, la primera página eran eventos de 2016."""
    q = _q_eventos(search, estado, origen, tipo, anio)
    total = eventos_col.count_documents(q)
    skip = (page - 1) * per_page
    docs = list(eventos_col.find(q).sort([("fecha", -1), ("hora", -1)]).skip(skip).limit(per_page))
    for d in docs:
        d["_id"] = str(d["_id"])
        n_ins  = len(d.get("inscritos", []))
        n_zoom = len(d.get("zoom_registrants", []))
        total_ins = n_ins + n_zoom
        cupo = d.get("cupo_max")
        d["n_inscritos"]     = total_ins
        d["cupo_disponible"] = (cupo - total_ins) if cupo else None
        d["lleno"]           = bool(cupo and total_ins >= cupo)
    return docs, total


def estadisticas_eventos(anio: str = "", tipo: str = "", origen: str = "") -> dict:
    """Para la vista gráfica de Eventos: totales, eventos por mes o por año, por tipo y asistencia por evento.
    Asistencia = inscritos de la plataforma + registrados de Zoom; «asistió» es lo que marcó el equipo o informó Zoom."""
    q = _q_eventos(estado="", origen=origen, tipo=tipo, anio=anio)
    q["estado"] = {"$ne": "cancelado"}
    hoy = str(_date.today())
    filas = []
    for e in eventos_col.find(q, {"titulo": 1, "fecha": 1, "tipo_evento": 1, "inscritos": 1, "zoom_registrants": 1, "origen": 1}):
        regs = (e.get("inscritos") or []) + (e.get("zoom_registrants") or [])
        asis = [r for r in regs if r.get("asistio")]
        filas.append({
            "_id": str(e["_id"]), "titulo": e.get("titulo") or "", "fecha": e.get("fecha") or "",
            "tipo": e.get("tipo_evento") or "Sin tipo", "realizado": bool(e.get("fecha")) and e["fecha"] < hoy,
            "inscritos": len(regs), "asistentes": len(asis),
            "socios": sum(1 for r in asis if r.get("member_id") or r.get("es_socio")),
        })
    realizados = [f for f in filas if f["realizado"]]
    con_datos = sorted([f for f in filas if f["inscritos"]], key=lambda f: f["fecha"], reverse=True)
    por_periodo: dict[str, int] = {}
    if anio:
        for mes in range(1, 13):
            por_periodo[f"{anio}-{mes:02d}"] = 0
        for f in realizados + [f for f in filas if not f["realizado"]]:
            if f["fecha"][:7] in por_periodo:
                por_periodo[f["fecha"][:7]] += 1
    else:
        for f in filas:
            if f["fecha"]:
                por_periodo[f["fecha"][:4]] = por_periodo.get(f["fecha"][:4], 0) + 1
        por_periodo = dict(sorted(por_periodo.items()))
    por_tipo: dict[str, int] = {}
    for f in filas:
        por_tipo[f["tipo"]] = por_tipo.get(f["tipo"], 0) + 1
    ins = sum(f["inscritos"] for f in con_datos)
    asi = sum(f["asistentes"] for f in con_datos)
    nuevos = nuevos_por_evento()
    for f in con_datos:
        f["nuevos"] = (nuevos.get(f["_id"]) or {}).get("nuevos", 0)
    return {
        "total": len(filas), "realizados": len(realizados), "proximos": len(filas) - len(realizados),
        "inscritos": ins, "asistentes": asi, "tasa": round(100 * asi / ins) if ins else None,
        "socios_asistentes": sum(f["socios"] for f in con_datos), "nuevos": sum(f["nuevos"] for f in con_datos),
        "por_periodo": por_periodo, "periodo_es_mes": bool(anio),
        "por_tipo": dict(sorted(por_tipo.items(), key=lambda x: -x[1])),
        "asistencia": con_datos[:15],
        "anios": sorted({(e.get("fecha") or "")[:4] for e in eventos_col.find({}, {"fecha": 1}) if e.get("fecha")}, reverse=True),
    }


def get_evento(evento_id: str) -> dict | None:
    try:
        doc = eventos_col.find_one({"_id": ObjectId(evento_id)})
    except Exception:
        return None
    if not doc:
        return None
    doc["_id"] = str(doc["_id"])
    inscritos = doc.get("inscritos", [])
    doc["n_inscritos"]  = len(inscritos)
    doc["n_asistentes"] = sum(1 for i in inscritos if i.get("asistio") is True)
    doc["n_ausentes"]   = sum(1 for i in inscritos if i.get("asistio") is False)
    doc["n_pendientes"] = sum(1 for i in inscritos if i.get("asistio") is None)
    cupo = doc.get("cupo_max")
    doc["cupo_disponible"] = (cupo - doc["n_inscritos"]) if cupo else None
    doc["lleno"] = bool(cupo and doc["n_inscritos"] >= cupo)
    # Campos Zoom — default vacío si el evento no tiene webinar vinculado
    doc.setdefault("zoom_webinar_id", None)
    doc.setdefault("zoom_titulo", "")
    doc.setdefault("zoom_synced_at", None)
    doc.setdefault("zoom_registrants", [])
    return doc


def create_evento(titulo: str, descripcion: str, fecha: str, hora: str,
                  lugar: str, cupo_max: int | None) -> str:
    doc = {
        "titulo":      titulo,
        "descripcion": descripcion or "",
        "fecha":       fecha,
        "hora":        hora or "",
        "lugar":       lugar or "",
        "cupo_max":    cupo_max,
        "estado":      "activo",
        "inscritos":   [],
        "created_at":  datetime.now(timezone.utc),
    }
    return str(eventos_col.insert_one(doc).inserted_id)


def update_evento(evento_id: str, titulo: str, descripcion: str, fecha: str,
                  hora: str, lugar: str, cupo_max: int | None, estado: str,
                  modalidad: str = "", link_registro: str = "",
                  link_zoom: str = "", link_grabacion: str | None = None,
                  precio: str = "", fecha_limite_inscripcion: str = "", tipo_evento: str | None = None):
    """`link_grabacion` None = no se toca (las grabaciones se editan en su propia sección de la ficha).
    `tipo_evento`: uno del catálogo «tipos_evento» o "" (sin tipo); None = no se toca."""
    extra = {} if link_grabacion is None else {"link_grabacion": link_grabacion.strip()}
    actual = eventos_col.find_one({"_id": ObjectId(evento_id)}, {"tipo_evento": 1, "cobro": 1}) or {}
    if tipo_evento is not None and tipo_evento != actual.get("tipo_evento"):   # el guardado se respeta aunque ya no esté en la lista
        from config import catalogos
        extra["tipo_evento"] = tipo_evento if tipo_evento in catalogos.get_catalogo("tipos_evento") else ""
    if not actual.get("cobro"):     # con cobro, el precio sale de los montos de la sección Web
        extra["precio"] = precio.strip()
    eventos_col.update_one(
        {"_id": ObjectId(evento_id)},
        {"$set": {**extra,
            "titulo":         titulo,
            "descripcion":    descripcion or "",
            "fecha":          fecha,
            "hora":           hora or "",
            "lugar":          lugar or "",
            "cupo_max":       cupo_max,
            "estado":         estado,
            "modalidad":      modalidad or "",
            "link_registro":  link_registro.strip(),
            "link_zoom":      link_zoom.strip(),
            "fecha_limite_inscripcion": fecha_limite_inscripcion.strip(),
        }},
    )


def update_evento_comunicaciones(evento_id: str, flyer_url: str = "",
                                  email_asunto: str = "", email_cuerpo: str = ""):
    eventos_col.update_one(
        {"_id": ObjectId(evento_id)},
        {"$set": {
            "flyer_url":    flyer_url.strip(),
            "email_asunto": email_asunto.strip(),
            "email_cuerpo": email_cuerpo,
        }},
    )


def update_evento_agente(evento_id: str, usar_en_agente: bool, agente_faqs: list, agente_info: str) -> None:
    """Lo que el agente de correos puede decir de este evento.

    `usar_en_agente`: mientras sea False el agente no conoce el evento (sirve para eventos a medio
    cargar); en True sus datos y preguntas cuentan como fuente autorizada, igual que una FAQ.
    """
    faqs = [{"pregunta": str(f.get("pregunta", "")).strip()[:500], "respuesta": str(f.get("respuesta", "")).strip()[:3000]}
            for f in agente_faqs or [] if str(f.get("pregunta", "")).strip() and str(f.get("respuesta", "")).strip()]
    eventos_col.update_one({"_id": ObjectId(evento_id)}, {"$set": {
        "usar_en_agente": bool(usar_en_agente),
        "agente_faqs": faqs[:40],
        "agente_info": (agente_info or "").strip()[:5000],
        "agente_actualizado_at": datetime.now(timezone.utc),
    }})


def delete_evento(evento_id: str):
    eventos_col.update_one(
        {"_id": ObjectId(evento_id)},
        {"$set": {"estado": "cancelado"}},
    )


def inscribir_socio(evento_id: str, member_id: str) -> str | None:
    """Inscribe al socio. Devuelve None si OK, mensaje de error si falla."""
    evento = eventos_col.find_one({"_id": ObjectId(evento_id)})
    if not evento:
        return "Evento no encontrado"
    inscritos = evento.get("inscritos", [])
    if any(i["member_id"] == member_id for i in inscritos):
        return "El socio ya está inscrito"
    cupo = evento.get("cupo_max")
    if cupo and len(inscritos) >= cupo:
        return "El evento está lleno"
    member = members_col.find_one({"member_id": member_id})
    if not member:
        return "Socio no encontrado"
    if member.get("estado") != "activo":
        return "Ya no es asociado: fue retirado del padrón"
    email = next((e["email"] for e in member.get("emails", [])
                  if e.get("estado") == "habilitado"), "")
    nombre = f"{member.get('apellidos', '')} {member.get('nombres', '')}".strip()
    entrada = {
        "member_id": member_id,
        "nombre":    nombre,
        "email":     email,
        "fecha_ins": str(_date.today()),
        "asistio":   None,
    }
    eventos_col.update_one(
        {"_id": ObjectId(evento_id)},
        {"$push": {"inscritos": entrada}},
    )
    return None


def desinscribir_socio(evento_id: str, member_id: str):
    eventos_col.update_one(
        {"_id": ObjectId(evento_id)},
        {"$pull": {"inscritos": {"member_id": member_id}}},
    )


def socios_de_evento(evento_id: str) -> tuple[set[str], set[str]]:
    """(socios inscritos, socios que asistieron) a un evento, por la plataforma o por Zoom."""
    if not ObjectId.is_valid(evento_id or ""):
        return set(), set()
    ev = eventos_col.find_one({"_id": ObjectId(evento_id)},
                              {"inscritos.member_id": 1, "inscritos.asistio": 1,
                               "zoom_registrants.member_id": 1, "zoom_registrants.asistio": 1}) or {}
    filas = [*(ev.get("inscritos") or []), *(ev.get("zoom_registrants") or [])]
    inscritos = {f["member_id"] for f in filas if f.get("member_id")}
    asistieron = {f["member_id"] for f in filas if f.get("member_id") and f.get("asistio")}
    return inscritos, asistieron


def seguimiento_comercial_evento(evento_id: str) -> dict:
    """Números para el seguimiento después de un evento: socios y no socios que asistieron o no, y
    cuántos no socios asistentes ya tienen una postulación abierta."""
    if not ObjectId.is_valid(evento_id or ""):
        return {}
    ev = eventos_col.find_one({"_id": ObjectId(evento_id)}, {"zoom_registrants.email": 1, "zoom_registrants.asistio": 1,
                                                             "zoom_registrants.es_socio": 1}) or {}
    regs = ev.get("zoom_registrants") or []
    inscritos, asistieron = socios_de_evento(evento_id)
    no_socios = [r for r in regs if not r.get("es_socio") and r.get("email")]
    no_socios += [o for o in _db.web_ordenes.find(
        {"tipo": "evento", "evento_id": evento_id, "estado": "confirmada", "member_id": None},
        {"email": 1, "asistio": 1}) if o.get("email")]
    asist_ns = {r["email"].lower() for r in no_socios if r.get("asistio")}
    ids = [str(p["_id"]) for p in publico_col.find({"email": {"$in": list(asist_ns)}}, {"_id": 1})]
    con_postulacion = postulantes_col.count_documents({"prospecto_id": {"$in": ids},
                                                       "etapa": {"$in": ["consulta", "documentos", "evaluacion", "aprobado"]}}) if ids else 0
    return {
        "socios_asistieron": len(asistieron), "socios_no_asistieron": len(inscritos - asistieron),
        "no_socios_asistieron": len(asist_ns),
        "no_socios_no_asistieron": len({r["email"].lower() for r in no_socios if not r.get("asistio")} - asist_ns),
        "no_socios_postulando": con_postulacion,
    }


def eventos_de_socio(member_id: str) -> list[dict]:
    """Eventos a los que se inscribió el socio: por la plataforma (inscritos) o por Zoom (zoom_registrants,
    unido por email o DNI al sincronizar). Más reciente primero."""
    res = []
    for ev in eventos_col.find(
        {"$or": [{"inscritos.member_id": member_id}, {"zoom_registrants.member_id": member_id}]},
        {"titulo": 1, "fecha": 1, "modalidad": 1, "estado": 1,
         "inscritos.member_id": 1, "inscritos.asistio": 1,
         "zoom_registrants.member_id": 1, "zoom_registrants.asistio": 1, "zoom_registrants.duracion_min": 1},
    ):
        ins = next((i for i in ev.get("inscritos") or [] if i.get("member_id") == member_id), None)
        zoom = [z for z in ev.get("zoom_registrants") or [] if z.get("member_id") == member_id]
        asistio = any(z.get("asistio") for z in zoom) or bool(ins and ins.get("asistio"))
        sin_dato = not zoom and (not ins or ins.get("asistio") is None)
        res.append({
            "evento_id": str(ev["_id"]), "titulo": ev.get("titulo") or "", "fecha": ev.get("fecha") or "",
            "estado": ev.get("estado") or "", "via": "Zoom" if zoom else "Plataforma",
            "asistio": None if sin_dato else asistio,
            "duracion_min": sum(z.get("duracion_min") or 0 for z in zoom) or None,
        })
    res.sort(key=lambda e: e["fecha"], reverse=True)
    return res


def pagos_eventos_de_socio(member_id: str) -> dict[str, dict]:
    """{evento_id: inscripción de pago vigente} del socio, con su comprobante (FK)."""
    res: dict[str, dict] = {}
    for o in _db.web_ordenes.find({"tipo": "evento", "member_id": member_id, "activa": True, "monto": {"$gt": 0}}):
        cid, comp = o.get("comprobante_id"), None
        if cid and ObjectId.is_valid(cid):
            comp = comprobantes_col.find_one({"_id": ObjectId(cid), "estado": {"$ne": "anulado"}}, {"numero": 1})
        res[o["evento_id"]] = {"evento_id": o["evento_id"], "titulo": o.get("descripcion", ""),
                               "monto": o.get("monto_pagado") or o["monto"], "estado": o.get("estado"),
                               "numero": (comp or {}).get("numero") or ""}
    return res


def marcar_asistencia(evento_id: str, member_id: str, asistio: bool | None):
    eventos_col.update_one(
        {"_id": ObjectId(evento_id), "inscritos.member_id": member_id},
        {"$set": {"inscritos.$.asistio": asistio}},
    )


def get_eventos_proximos(limit: int = 5) -> list:
    """Para API de bots: próximos eventos activos desde hoy."""
    hoy = str(_date.today())
    docs = list(
        eventos_col.find({"estado": "activo", "fecha": {"$gte": hoy}})
        .sort("fecha", 1).limit(limit)
    )
    return _clean(docs)


def get_evento_stats(evento_id: str) -> dict:
    evento = get_evento(evento_id)
    if not evento:
        return {}
    inscritos = evento.get("inscritos", [])
    member_ids = [i["member_id"] for i in inscritos]
    members_map = {}
    if member_ids:
        members_map = {m["member_id"]: m for m in
                       members_col.find({"member_id": {"$in": member_ids}},
                                        {"titulo": 1, "tipo_socio": 1, "centro_trabajo": 1, "member_id": 1})}
    by_titulo: dict = {}
    by_tipo:   dict = {}
    by_empresa: dict = {}
    for i in inscritos:
        m = members_map.get(i["member_id"], {})
        t = m.get("titulo") or "Sin datos"
        tp = m.get("tipo_socio") or "Sin datos"
        emp = m.get("centro_trabajo") or ""
        by_titulo[t]  = by_titulo.get(t, 0) + 1
        by_tipo[tp]   = by_tipo.get(tp, 0) + 1
        if emp:
            by_empresa[emp] = by_empresa.get(emp, 0) + 1
    n_ins = evento["n_inscritos"]
    n_asis = evento["n_asistentes"]
    return {
        "n_inscritos":    n_ins,
        "n_asistentes":   n_asis,
        "n_ausentes":     evento["n_ausentes"],
        "n_pendientes":   evento["n_pendientes"],
        "pct_asistencia": round(n_asis / n_ins * 100, 1) if n_ins else 0,
        "pct_ausencia":   round(evento["n_ausentes"] / n_ins * 100, 1) if n_ins else 0,
        "by_titulo":  sorted(by_titulo.items(),  key=lambda x: -x[1]),
        "by_tipo":    sorted(by_tipo.items(),    key=lambda x: -x[1]),
        "by_empresa": sorted(by_empresa.items(), key=lambda x: -x[1])[:10],
    }


def toggle_checklist_item(evento_id: str, item_id: str, done: bool):
    eventos_col.update_one(
        {"_id": ObjectId(evento_id)},
        {"$set": {f"checklist.{item_id}": done}},
    )


def add_expositor(evento_id: str, nombre: str, titulo: str = "",
                  empresa: str = "", linkedin: str = "", bio: str = "", ponente_id: str = "") -> int:
    doc = eventos_col.find_one({"_id": ObjectId(evento_id)}, {"expositores": 1})
    existentes = doc.get("expositores", []) if doc else []
    numero = (max((e["numero"] for e in existentes), default=0) + 1)
    entrada = {
        "numero":     numero,
        "nombre":     nombre.strip(),
        "titulo":     titulo.strip(),
        "empresa":    empresa.strip(),
        "linkedin":   linkedin.strip(),
        "bio":        bio.strip(),
        "confirmado": False,
        "ponente_id": ponente_id,
    }
    eventos_col.update_one({"_id": ObjectId(evento_id)}, {"$push": {"expositores": entrada}})
    return numero


def update_expositor(evento_id: str, numero: int, nombre: str, titulo: str = "",
                     empresa: str = "", linkedin: str = "", bio: str = "",
                     confirmado: bool = False):
    eventos_col.update_one(
        {"_id": ObjectId(evento_id), "expositores.numero": numero},
        {"$set": {
            "expositores.$.nombre":     nombre.strip(),
            "expositores.$.titulo":     titulo.strip(),
            "expositores.$.empresa":    empresa.strip(),
            "expositores.$.linkedin":   linkedin.strip(),
            "expositores.$.bio":        bio.strip(),
            "expositores.$.confirmado": confirmado,
        }},
    )


def delete_expositor(evento_id: str, numero: int):
    eventos_col.update_one(
        {"_id": ObjectId(evento_id)},
        {"$pull": {"expositores": {"numero": numero}}},
    )


def _parse_zoom_custom_fields(custom_questions: list) -> dict:
    """
    Mapea las preguntas personalizadas del formulario de Zoom a campos canónicos.
    Usa coincidencia por palabras clave en el título de la pregunta — el operador
    puede nombrar las preguntas libremente siempre que contengan estas palabras:
      título/profesion → titulo
      empresa/instituc/organiz/trabajo → empresa
      ciudad/departamento/ubicacion → ciudad
      celular/telefono/phone/movil → celular
      dni/documento/cedula/ruc → dni
    """
    _KEYWORDS = {
        "titulo":  ("título", "titulo", "profesion", "profesión", "especialidad"),
        "empresa": ("empresa", "instituc", "organiz", "trabajo", "empleador", "compañ"),
        "ciudad":  ("ciudad", "departamento", "ubicacion", "ubicación", "región", "region"),
        "celular": ("celular", "teléfono", "telefono", "phone", "móvil", "movil", "whatsapp"),
        "dni":     ("dni", "documento", "cédula", "cedula", "ruc", "identificacion"),
    }
    result: dict = {}
    for q in custom_questions:
        title = (q.get("title") or "").lower()
        value = (q.get("value") or "").strip()
        if not value:
            continue
        for campo, kws in _KEYWORDS.items():
            if campo not in result and any(kw in title for kw in kws):
                result[campo] = value
                break
    return result


def sync_zoom_data(
    evento_id: str,
    zoom_webinar_id: str,
    zoom_titulo: str,
    registrants: list[dict],
    participants: list[dict] | None,
) -> dict:
    """
    Pone al día los datos de Zoom en el evento. Si Zoom no entrega el reporte de asistencia (None o vacío: aún en vivo,
    vencido o sin respuesta), se conserva la asistencia ya guardada del mismo webinar; y si no entrega inscritos, no se
    borra la lista que había (ValueError).
    registrants: lista de inscritos de Zoom (del endpoint /registrants).
    participants: lista de asistentes reales (del endpoint /report/participants).
    Los participantes de Zoom son público general, NO socios de IPIDET.
    Devuelve stats del resultado.
    """
    from datetime import datetime, timezone as _tz

    antes = eventos_col.find_one({"_id": ObjectId(evento_id)}, {"zoom_webinar_id": 1, "zoom_titulo": 1, "zoom_registrants": 1}) or {}
    previos = (antes.get("zoom_registrants") or []) if str(antes.get("zoom_webinar_id") or "") == str(zoom_webinar_id) else []
    if previos and not registrants:
        raise ValueError(f"Zoom no devolvió inscritos: se conservan los {len(previos)} que ya estaban.")
    if previos and not zoom_titulo:
        zoom_titulo = antes.get("zoom_titulo") or ""
    zoom_titulo = zoom_titulo or str(zoom_webinar_id)
    asistencia_previa = {} if participants else {r["email"]: r.get("duracion_min") for r in previos
                                                 if r.get("asistio") and r.get("email")}
    participants = participants or []
    attended_emails = set(asistencia_previa) | {
        p["user_email"].lower()
        for p in participants
        if p.get("user_email")
    }
    duration_by_email: dict[str, int] = dict(asistencia_previa)
    for p in participants:
        em = (p.get("user_email") or "").lower()
        if em:
            duration_by_email[em] = duration_by_email.get(em, 0) + int(p.get("duration", 0)) // 60

    # Mapas de cruce con el padrón — email y DNI (una sola query)
    by_email: dict[str, str] = {}  # email_lower → member_id
    by_dni:   dict[str, str] = {}  # dni_limpio  → member_id
    retirados: set[str] = set()    # conservan el vínculo con su ficha, pero ya no son socios
    for m in members_col.find({}, {"member_id": 1, "emails": 1, "dni": 1, "estado": 1}):
        mid = m["member_id"]
        if m.get("estado") != "activo":
            retirados.add(mid)
        for e in m.get("emails", []):
            em = (e.get("email") or "").lower().strip()
            if em:
                by_email[em] = mid
        dni_raw = (m.get("dni") or "").strip()
        if dni_raw:
            by_dni[dni_raw] = mid

    zoom_list = []
    for r in registrants:
        email  = (r.get("email") or "").lower().strip()
        nombre = f"{r.get('first_name', '')} {r.get('last_name', '')}".strip() or email
        asistio = email in attended_emails if email else False

        # Leer campos extra del formulario de registro Zoom
        extra = _parse_zoom_custom_fields(r.get("custom_questions") or [])

        # Cruce: email primero, DNI como fallback
        member_id_val = by_email.get(email)
        match_via = "email" if member_id_val else None
        if not member_id_val and extra.get("dni"):
            member_id_val = by_dni.get(extra["dni"].strip())
            if member_id_val:
                match_via = "dni"

        entry: dict = {
            "email":         email,
            "nombre":        nombre,
            "registrado_at": r.get("create_time") or r.get("join_time", ""),
            "asistio":       asistio,
            "duracion_min":  duration_by_email.get(email) if asistio else None,
            "es_socio":      member_id_val is not None and member_id_val not in retirados,
            "match_via":     match_via,
        }
        if member_id_val:
            entry["member_id"] = member_id_val
        # Campos extra del formulario Zoom (solo si vienen con valor)
        for k in ("titulo", "empresa", "ciudad", "celular", "dni"):
            if extra.get(k):
                entry[k] = extra[k]
        zoom_list.append(entry)

    # Ordenar: asistentes primero, luego por nombre
    zoom_list.sort(key=lambda x: (not x["asistio"], x["nombre"].lower()))

    now = datetime.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    eventos_col.update_one(
        {"_id": ObjectId(evento_id)},
        {"$set": {
            "zoom_webinar_id": zoom_webinar_id,
            "zoom_titulo":     zoom_titulo,
            "zoom_synced_at":  now,
            "zoom_registrants": zoom_list,
        }},
    )
    n_asistentes = sum(1 for z in zoom_list if z["asistio"])
    return {
        "total_registrados": len(zoom_list),
        "total_asistentes":  n_asistentes,
        "pct_asistencia":    round(n_asistentes / len(zoom_list) * 100, 1) if zoom_list else 0,
        "_zoom_list":        zoom_list,  # evita re-query al llamador
    }


# ── Pendientes y Atención ─────────────────────────────────────────────────────

pendientes_col = _db.pendientes


def get_pendientes(estado: str = "", prioridad: str = "", search: str = "") -> list:
    q: dict = {}
    if estado:
        q["estado"] = estado
    else:
        q["estado"] = {"$ne": "resuelto"}  # por defecto ocultar resueltos
    if prioridad:
        q["prioridad"] = prioridad
    if search:
        rx = {"$regex": _re.escape(search.strip()), "$options": "i"}
        q["$or"] = [{"titulo": rx}, {"descripcion": rx}, {"nombre_miembro": rx}]
    orden = {"alta": 0, "media": 1, "baja": 2}
    docs = list(pendientes_col.find(q).sort("created_at", -1))
    docs.sort(key=lambda d: (orden.get(d.get("prioridad", "media"), 1), d.get("created_at", datetime.min)))
    return _clean(docs)


def create_pendiente(titulo: str, descripcion: str = "", prioridad: str = "media",
                     member_id: str = "", nombre_miembro: str = "") -> str:
    doc = {
        "titulo": titulo.strip(),
        "descripcion": descripcion.strip(),
        "prioridad": prioridad,
        "estado": "pendiente",
        "member_id": member_id.strip() or None,
        "nombre_miembro": nombre_miembro.strip() or None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "resuelto_at": None,
    }
    return str(pendientes_col.insert_one(doc).inserted_id)


def update_pendiente(pendiente_id: str, titulo: str, descripcion: str,
                     prioridad: str, estado: str,
                     member_id: str = "", nombre_miembro: str = "") -> None:
    fields: dict = {
        "titulo": titulo.strip(),
        "descripcion": descripcion.strip(),
        "prioridad": prioridad,
        "estado": estado,
        "member_id": member_id.strip() or None,
        "nombre_miembro": nombre_miembro.strip() or None,
        "updated_at": datetime.now(timezone.utc),
    }
    if estado == "resuelto":     # editar uno ya resuelto conserva la fecha en que se resolvió
        antes = pendientes_col.find_one({"_id": ObjectId(pendiente_id)}, {"resuelto_at": 1}) or {}
        fields["resuelto_at"] = antes.get("resuelto_at") or datetime.now(timezone.utc)
    else:
        fields["resuelto_at"] = None
    pendientes_col.update_one({"_id": ObjectId(pendiente_id)}, {"$set": fields})


def delete_pendiente(pendiente_id: str) -> None:
    pendientes_col.delete_one({"_id": ObjectId(pendiente_id)})


# ── Tareas IA ──────────────────────────────────────────────────────────────────

ia_col = _db.ia_tareas


def get_ia_tareas(solo_pendientes: bool = False) -> list:
    q: dict = {}
    if solo_pendientes:
        # Excluir completadas Y las que están en stand_by (no deben ejecutarse aún)
        q["estado"]   = {"$ne": "completado"}
        q["stand_by"] = {"$ne": True}
    docs = list(ia_col.find(q).sort([("stand_by", 1), ("created_at", 1)]))
    return _clean(docs)


def create_ia_tarea(texto: str) -> str:
    doc = {
        "texto":      texto.strip(),
        "estado":     "pendiente",
        "stand_by":   False,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    return str(ia_col.insert_one(doc).inserted_id)


def update_ia_tarea(tarea_id: str, texto: str | None = None,
                    estado: str | None = None, stand_by: bool | None = None) -> None:
    fields: dict = {"updated_at": datetime.now(timezone.utc)}
    if texto is not None:
        fields["texto"] = texto.strip()
    if estado is not None:
        fields["estado"] = estado
    if stand_by is not None:
        fields["stand_by"] = stand_by
    ia_col.update_one({"_id": ObjectId(tarea_id)}, {"$set": fields})


def toggle_ia_tarea_stand_by(tarea_id: str) -> None:
    doc = ia_col.find_one({"_id": ObjectId(tarea_id)})
    if doc:
        update_ia_tarea(tarea_id, stand_by=not bool(doc.get("stand_by")))


# Constancias de asociado: se generan en el momento y no se guardan (constancia.generar_de_socio).


def delete_ia_tarea(tarea_id: str) -> None:
    ia_col.delete_one({"_id": ObjectId(tarea_id)})


# ── Productos facturables ──────────────────────────────────────────────────────

# «cuota_ingreso» / «cuota_ingreso_filial»: la cuota única de quien es admitido, según su categoría (ordinario S/ 780,
# filial S/ 50; decisión del usuario, 2026-12-24). No es una cuota anual: no entra a Cobranzas, a los períodos de cobro
# ni a los precios de la web, y nunca salda pagos (tributos.TIPOS_QUE_SALDAN_CUOTA).
TIPOS_PRODUCTO = ["cuota_anual", "cuota_provincia", "cuota_ingreso", "cuota_ingreso_filial", "evento", "fraccionamiento", "otro"]
INGRESO_POR_CATEGORIA = {"ordinario": "cuota_ingreso", "filial": "cuota_ingreso_filial"}


def _codigo_sunat_para_producto(tipo: str, periodo: str) -> str | None:
    """Deriva el código SUNAT canónico para un producto dado su tipo y período."""
    if tipo == "cuota_anual" and periodo:
        return f"CUOTA-{periodo}"
    if tipo == "cuota_provincia" and periodo:
        return f"CUOTA-F-{periodo}"
    if tipo == "fraccionamiento":
        return "FRACC-CUOTA"
    if tipo == "cuota_ingreso":
        return "INGRESO"
    if tipo == "cuota_ingreso_filial":
        return "INGRESO-F"
    return None


def _sync_productos_codigo_sunat():
    """Backfill: asigna codigo_sunat a los productos que no lo tengan.
    Solo escribe el campo si está vacío o ausente — no pisa ediciones manuales.
    Genera el código dinámicamente desde tipo + periodo, sin años hardcodeados."""
    for prod in productos_col.find(
        {"codigo_sunat": {"$in": [None, ""]}}
    ):
        codigo = _codigo_sunat_para_producto(prod.get("tipo", ""), prod.get("periodo", ""))
        if codigo:
            productos_col.update_one({"_id": prod["_id"]}, {"$set": {"codigo_sunat": codigo}})


try:
    _sync_productos_codigo_sunat()
except Exception as _e:  # sin conexión al importar: no debe impedir que la web arranque
    print(f"[db] Aviso: no se pudo completar codigo_sunat de productos: {_e}")


def get_productos(tipo: str = "", solo_activos: bool = False) -> list:
    q: dict = {}
    if tipo:
        q["tipo"] = tipo
    if solo_activos:
        q["activo"] = True
    docs = list(productos_col.find(q).sort([("activo", -1), ("tipo", 1), ("nombre", 1)]))
    return _clean(docs)


def create_producto(nombre: str, tipo: str, precio: float | None,
                    periodo: str, descripcion: str,
                    codigo_wc: str = "", codigo_sunat: str = "",
                    cuota_numero: int | None = None,
                    wc_product_id: int | None = None, tipo_afectacion: str = "") -> str:
    codigo_sunat = codigo_sunat.strip() or _codigo_sunat_para_producto(tipo, periodo.strip()) or ""
    doc = {
        "nombre":        nombre.strip(),
        "tipo":          tipo,
        "precio":        precio,
        "periodo":       periodo.strip(),
        "descripcion":   descripcion.strip(),
        "wc_product_id": wc_product_id,
        "codigo_wc":     codigo_wc.strip(),
        "codigo_sunat":  codigo_sunat.strip(),
        "cuota_numero":  cuota_numero,
        "tipo_afectacion": tipo_afectacion if tipo_afectacion in tributos.AFECTACIONES else "",
        "activo":        True,
        "created_at":    datetime.now(timezone.utc),
    }
    producto_id = str(productos_col.insert_one(doc).inserted_id)
    catalogos.invalidar()
    return producto_id


def update_producto(producto_id: str, nombre: str, tipo: str, precio: float | None,
                    periodo: str, descripcion: str, activo: bool,
                    wc_product_id: int | None = None,
                    codigo_wc: str = "", codigo_sunat: str = "",
                    cuota_numero: int | None = None, tipo_afectacion: str | None = None) -> None:
    productos_col.update_one(
        {"_id": ObjectId(producto_id)},
        {"$set": {
            "nombre":        nombre.strip(),
            "tipo":          tipo,
            "precio":        precio,
            "periodo":       periodo.strip(),
            "descripcion":   descripcion.strip(),
            "activo":        activo,
            "wc_product_id": wc_product_id,
            "codigo_wc":     codigo_wc.strip(),
            "codigo_sunat":  codigo_sunat.strip(),
            "cuota_numero":  cuota_numero,
            **({} if tipo_afectacion is None else
               {"tipo_afectacion": tipo_afectacion if tipo_afectacion in tributos.AFECTACIONES else ""}),
        }},
    )
    catalogos.invalidar()


def delete_producto(producto_id: str) -> None:
    productos_col.delete_one({"_id": ObjectId(producto_id)})
    catalogos.invalidar()


# ── Comprobantes (boletas / facturas) ─────────────────────────────────────────

def get_comprobante_stats() -> dict:
    hoy = _date.today()
    este_mes = hoy.strftime("%Y-%m")
    q = {"estado": {"$ne": "anulado"}}
    docs = list(comprobantes_col.find(q, {"tipo": 1, "fecha_emision": 1, "estado": 1, "monto_total": 1,
                                          "efecto_pago": 1}))
    # Facturas al crédito de Comprobantes (cuotas_credito / fecha_vencimiento). Estado por cuotas
    # (forma_pago.estado); el monto es lo que falta cobrar.
    cs = {"total_pendiente": 0.0, "total_vencido": 0.0, "total_cobrado": 0.0, "n_pendientes": 0, "n_vencidos": 0}
    from webapp import forma_pago as _fp
    _hoy_iso = hoy.isoformat()
    for d in comprobantes_col.find(
            {"estado": {"$nin": ["anulado", "pre_registrado"]}, "anulado_por_nc": {"$ne": True},
             "tipo": {"$in": ["factura", "boleta"]},
             "$or": [{"cuotas_credito.0": {"$exists": True}}, {"fecha_vencimiento": {"$nin": [None, ""]}}]},
            {"cuotas_credito": 1, "fecha_vencimiento": 1, "estado_credito": 1, "fecha_cobro": 1, "monto_total": 1}):
        est = _fp.estado(d, _hoy_iso)
        por_cobrar = round(sum(c["monto"] for c in _fp.cuotas_de(d) if c["estado"] != "pagado"), 2)
        if est == "pendiente":
            cs["total_pendiente"] += por_cobrar
            cs["n_pendientes"] += 1
        elif est == "vencido":
            cs["total_vencido"] += por_cobrar
            cs["n_vencidos"] += 1
        elif est == "cobrado":
            cs["total_cobrado"] += _sf(d.get("monto_total"))
    emitidos = [d for d in docs if d.get("estado") != "pre_registrado"]
    notas = [d for d in emitidos if d.get("tipo") == "nota_credito"]
    return {
        "total":                len(emitidos) - len(notas),
        "boletas":              sum(1 for d in emitidos if d.get("tipo") == "boleta"),
        "facturas":             sum(1 for d in emitidos if d.get("tipo") == "factura"),
        "notas_credito":        len(notas),
        "notas_credito_monto":  round(sum(_sf(d.get("monto_total")) for d in notas), 2),
        "notas_sin_efecto":     sum(1 for d in notas if not d.get("efecto_pago")),
        "este_mes":             sum(1 for d in emitidos if (d.get("fecha_emision") or "").startswith(este_mes)),
        "pre_registrados":      sum(1 for d in docs if d.get("estado") == "pre_registrado"),
        "credito_pendiente":    cs["total_pendiente"],
        "credito_vencido":      cs["total_vencido"],
        "credito_cobrado":      cs["total_cobrado"],
        "credito_n_pendientes": cs["n_pendientes"],
        "credito_n_vencidos":   cs["n_vencidos"],
    }


# Los XML pesan más que todo lo demás del comprobante: una lista nunca los trae
SIN_XML = {"xml_raw": 0, "sunat_xml": 0}


def borradores_de_pagos(payment_ids: list[str]) -> dict[str, str]:
    """{payment_id: comprobante_id} de los pagos (o cuotas) que ya tienen su comprobante preparado y sin emitir (FK)."""
    if not payment_ids:
        return {}
    pedidos, res = set(payment_ids), {}
    for c in comprobantes_col.find({"estado": "pre_registrado"}, {"items.payment_id": 1}):
        for it in c.get("items") or []:
            if it.get("payment_id") in pedidos:
                res[it["payment_id"]] = str(c["_id"])
    return res


def cuotas_por_facturar(member_id: str) -> list[dict]:
    """Cuotas de los fraccionamientos de ese socio que aún no tienen comprobante, para elegir cuál cobra una línea."""
    return [{"payment_id": str(p["_id"]), "periodo": p.get("periodo") or "", "numero": c.get("numero"),
             "de": len(p["cuotas"]), "monto": c.get("monto") or 0, "estado": c.get("estado") or "pendiente"}
            for p in payments_col.find({"member_id": member_id, "cuotas.0": {"$exists": True}},
                                       {"periodo": 1, "cuotas": 1}).sort("periodo", 1)
            for c in p["cuotas"] if not c.get("comprobante_id")]


def medios_por_fk(docs: list) -> None:
    """Pone `medio_efectivo` en cada comprobante: su `medio_pago` o, si no lo tiene, el de los pagos que salda por FK
    (`payment_id`; una cuota o un parcial, por su número). Una sola consulta para toda la lista; nada por nombre."""
    falta = [d for d in docs if not (d.get("medio_pago") or "").strip()]
    pids = {str(it.get("payment_id")) for d in falta for it in d.get("items") or []
            if ObjectId.is_valid(str(it.get("payment_id") or ""))}
    pagos = ({str(p["_id"]): p for p in payments_col.find({"_id": {"$in": [ObjectId(i) for i in pids]}},
                                                         {"medio_pago": 1, "cuotas": 1, "pagos_parciales": 1})}
             if pids else {})
    for d in docs:
        medio = (d.get("medio_pago") or "").strip()
        if not medio:
            medios = []
            for it in d.get("items") or []:
                p = pagos.get(str(it.get("payment_id") or ""))
                if not p:
                    continue
                fila = p
                if it.get("tipo_pago") in ("cuota", "parcial"):
                    fila = next((x for x in p.get("cuotas" if it["tipo_pago"] == "cuota" else "pagos_parciales") or []
                                 if str(x.get("numero")) == str(it.get("cuota_numero"))), {})
                if (fila.get("medio_pago") or "").strip():
                    medios.append(fila["medio_pago"].strip())
            medio = ", ".join(dict.fromkeys(medios))
        d["medio_efectivo"] = medio


def postulantes_de_lineas(docs: list) -> dict[str, dict]:
    """{postulante_id: {postulante_id, nombre, apellido, titulo, email}} de las líneas de quien pagó su ingreso y aún no
    es socio (`postulante_id` sin `member_id`): sin esto, el comprobante no dice de quién es el pago hasta su alta.
    Dos consultas para toda la lista."""
    ids = {str(it["postulante_id"]) for d in docs for it in d.get("items") or []
           if not it.get("member_id") and ObjectId.is_valid(str(it.get("postulante_id") or ""))}
    if not ids:
        return {}
    pos = {str(p["_id"]): str(p.get("prospecto_id") or "") for p in postulantes_col.find(
        {"_id": {"$in": [ObjectId(i) for i in ids]}}, {"prospecto_id": 1})}
    pubs = {str(p["_id"]): p for p in publico_col.find(
        {"_id": {"$in": [ObjectId(x) for x in pos.values() if ObjectId.is_valid(x)]}},
        {"nombre": 1, "apellido": 1, "titulo": 1, "email": 1, "email_estado": 1})}
    res = {}
    for pid, pub in pos.items():
        p = pubs.get(pub) or {}
        res[pid] = {"postulante_id": pid, "nombre": p.get("nombre") or "", "apellido": p.get("apellido") or "",
                    "titulo": p.get("titulo") or "",
                    "email": (p.get("email") or "") if p.get("email_estado") != "rebotado" else ""}
    return res


def poner_postulantes(docs: list) -> None:
    """`postulantes_info` [{postulante_id, nombre}] de cada comprobante: los admitidos de sus líneas aún sin alta."""
    pers = postulantes_de_lineas(docs)
    for d in docs:
        ids = dict.fromkeys(str(it["postulante_id"]) for it in d.get("items") or []
                            if it.get("postulante_id") and not it.get("member_id"))
        d["postulantes_info"] = [{"postulante_id": i, "nombre": f"{pers[i]['apellido']} {pers[i]['nombre']}".strip()}
                                 for i in ids if i in pers]


def _ids_postulantes_por_nombre(rx: str) -> list[str]:
    pubs = [str(p["_id"]) for p in publico_col.find(
        {"$or": [{"nombre": {"$regex": rx, "$options": "i"}}, {"apellido": {"$regex": rx, "$options": "i"}}]}, {"_id": 1})]
    return [str(p["_id"]) for p in postulantes_col.find({"prospecto_id": {"$in": pubs}}, {"_id": 1})] if pubs else []


def get_comprobantes_unified(
    search: str = "", tipo: str = "", empresa: str = "",
    fecha: str = "", sunat: str = "", origen: str = "",
    sort_by: str = "fecha_emision", sort_dir: str = "desc",
    page: int = 1, per_page: int = 50, estado_doc: str = "", medio: str = "",
) -> tuple:
    """Lista de comprobantes. tipo «credito» = los que son al crédito (cuotas o vencimiento). `medio` = método de pago
    (el del comprobante o, si no tiene, el de los pagos que salda: medios_por_fk); «sin» = sin método."""
    include_comp = tipo in ("", "boleta", "factura", "recibo", "nota_credito", "credito")
    member_cache: dict = {}
    nombres_socios = _NombresSocios()

    def _enrich(doc):
        info = []
        for mid in doc.get("socios") or []:
            if isinstance(mid, dict):
                mid = mid.get("member_id", "")
            if mid not in member_cache:
                m = nombres_socios.get(mid)
                member_cache[mid] = (f"{m.get('apellidos','').strip()} {m.get('nombres','').strip()}".strip() if m else mid)
            info.append({"member_id": mid, "nombre": member_cache[mid]})
        doc["socios_info"] = info

    all_docs: list = []
    if include_comp:
        # Lo anulado con número se conserva como registro (baja, nota de crédito o registro equivocado);
        # un borrador descartado no tiene número y no se lista.
        q: dict = {"$nor": [{"estado": "anulado", "numero": {"$in": ["", None]}}]}
        if estado_doc == "vigentes":
            q["estado"] = {"$ne": "anulado"}
            q["anulado_por_nc"] = {"$ne": True}
        elif estado_doc == "anulados":
            q["$and"] = [{"$or": [{"estado": "anulado"}, {"anulado_por_nc": True}]}]
        elif estado_doc == "borradores":
            q["estado"] = "pre_registrado"
        if tipo == "credito":
            q.setdefault("$and", []).append(
                {"$or": [{"cuotas_credito.0": {"$exists": True}}, {"fecha_vencimiento": {"$nin": [None, ""]}}]})
        elif tipo:
            q["tipo"] = tipo
        if empresa:
            q["empresa"] = {"$regex": _re.escape(empresa), "$options": "i"}
        if fecha:
            q["fecha_emision"] = fecha
        if sunat == "emitido":
            q["sunat_estado"] = "emitido"
        elif sunat == "pendiente":
            q["tipo"] = {"$in": ["boleta", "factura"]}
            q["sunat_estado"] = {"$not": {"$in": ["emitido", "anulado_sunat"]}}
        elif sunat == "error":
            q["sunat_estado"] = {"$in": ["error", "por_verificar"]}
        if origen in catalogos.ORIGENES_EMISION:
            q["origen_emision"] = origen
        elif origen == "sin_definir":
            q["origen_emision"] = {"$in": [None, ""]}
            q["estado"] = {"$nin": ["anulado", "pre_registrado"]}
        if search:
            _srx = _re.escape(search)
            or_c: list = [
                {"numero":          {"$regex": _srx, "$options": "i"}},
                {"empresa":         {"$regex": _srx, "$options": "i"}},
                {"producto_nombre": {"$regex": _srx, "$options": "i"}},
                {"concepto":        {"$regex": _srx, "$options": "i"}},
            ]
            mtch = list(members_col.find(
                {"$or": [{"nombres": {"$regex": _srx, "$options": "i"}},
                         {"apellidos": {"$regex": _srx, "$options": "i"}}]},
                {"member_id": 1},
            ))
            if mtch:
                or_c.append({"socios": {"$in": [m["member_id"] for m in mtch]}})
            or_c.append({"destinatario_nombre": {"$regex": _srx, "$options": "i"}})
            de_postulantes = _ids_postulantes_por_nombre(_srx)
            if de_postulantes:
                or_c.append({"items.postulante_id": {"$in": de_postulantes}})
            if _re.fullmatch(r"(?i)ipidet-\d+", search.strip()):
                or_c.append({"socios": search.strip().upper()})
            # N.º de operación del banco: los comprobantes de los depósitos con esa operación (últimos 6 dígitos)
            from webapp import ingresos as _ing
            _op = _ing.operacion_valida(search)
            if _op:
                or_c.append({"constancias.operacion_n": _op})   # la de la constancia, aunque aún no esté en el banco
                ids = [ObjectId(p["comprobante_id"]) for d in _ing.depositos_col.find(
                           {"estado": "vigente", "operacion_n": _op}, {"partes.comprobante_id": 1})
                       for p in d.get("partes") or [] if ObjectId.is_valid(p["comprobante_id"])]
                if ids:
                    or_c.append({"_id": {"$in": ids}})
            q["$or"] = or_c
        for d in comprobantes_col.find(q, SIN_XML):
            d["_id"] = str(d["_id"])
            d["_tipo_doc"] = "comprobante"
            d["monto_total"] = d.get("monto_total") or 0
            lineas = d.get("items") or []
            if lineas:
                pnames = list({it.get("producto_nombre", "") for it in lineas if it.get("producto_nombre")})
                d["display_producto"] = pnames[0] if len(pnames) == 1 else "Varios"
            else:
                d["display_producto"] = d.get("producto_nombre") or "—"
            d["lineas"] = lineas
            d["socios_map"] = {}
            _enrich(d)
            # Al crédito: el estado sale de sus cuotas (una cuota vencida se ve sola, sin guardarla)
            if forma_pago.es_credito(d):
                d["cuotas_vista"] = forma_pago.cuotas_de(d)
                d["estado_credito"] = forma_pago.estado(d, _date.today().isoformat())
            all_docs.append(d)

    medios_por_fk(all_docs)
    if medio == "sin":
        all_docs = [d for d in all_docs if not d["medio_efectivo"]]
    elif medio:
        all_docs = [d for d in all_docs if medio in d["medio_efectivo"].split(", ")]

    rev = sort_dir == "desc"
    if sort_by == "monto":
        all_docs.sort(key=lambda d: d.get("monto_total") or 0, reverse=rev)
    elif sort_by == "empresa":
        all_docs.sort(key=lambda d: (d.get("empresa") or "").lower(), reverse=rev)
    elif sort_by == "numero":
        all_docs.sort(key=lambda d: d.get("numero") or "", reverse=rev)
    elif sort_by in ("fecha_pago", "fecha_vencimiento"):
        # Sin esa fecha van al final en los dos sentidos
        con = [d for d in all_docs if d.get(sort_by) or (sort_by == "fecha_pago" and d.get("fecha_cobro"))]
        sin = [d for d in all_docs if d not in con]
        con.sort(key=lambda d: d.get(sort_by) or d.get("fecha_cobro") or "", reverse=rev)
        all_docs = con + sin
    else:
        all_docs.sort(key=lambda d: d.get("fecha_emision") or "", reverse=rev)
    # Los borradores (sin número ni fecha) van siempre arriba: son lo que falta emitir
    all_docs.sort(key=lambda d: 0 if d.get("estado") == "pre_registrado" else 1)

    total = len(all_docs)
    start = (page - 1) * per_page
    pagina = all_docs[start:start + per_page]
    poner_postulantes(pagina)
    return pagina, total


def get_comprobantes(search: str = "", tipo: str = "", empresa: str = "",
                     fecha: str = "",
                     sort_by: str = "fecha_carga", sort_dir: str = "desc",
                     page: int = 1, per_page: int = 50) -> tuple:
    q: dict = {"estado": {"$ne": "anulado"}}
    if tipo:
        q["tipo"] = tipo
    if empresa:
        q["empresa"] = {"$regex": _re.escape(empresa), "$options": "i"}
    if fecha:
        q["fecha_emision"] = fecha
    if search:
        _srx = _re.escape(search)
        or_conds: list = [
            {"numero":          {"$regex": _srx, "$options": "i"}},
            {"empresa":         {"$regex": _srx, "$options": "i"}},
            {"producto_nombre": {"$regex": _srx, "$options": "i"}},
            {"concepto":        {"$regex": _srx, "$options": "i"}},
        ]
        matching = list(members_col.find(
            {"$or": [
                {"nombres":   {"$regex": _srx, "$options": "i"}},
                {"apellidos": {"$regex": _srx, "$options": "i"}},
            ]}, {"member_id": 1}
        ))
        if matching:
            or_conds.append({"socios": {"$in": [m["member_id"] for m in matching]}})
        q["$or"] = or_conds
    _sort_map = {
        "numero":       "numero",
        "tipo":         "tipo",
        "fecha_emision":"fecha_emision",
        "fecha_carga":  "fecha_carga",
        "empresa":      "empresa",
        "monto":        "monto_total",
    }
    _sort_field = _sort_map.get(sort_by, "fecha_carga")
    _sort_mongo  = -1 if sort_dir == "desc" else 1
    total = comprobantes_col.count_documents(q)
    docs = list(
        comprobantes_col.find(q, SIN_XML)
        .sort(_sort_field, _sort_mongo)
        .skip((page - 1) * per_page)
        .limit(per_page)
    )
    member_cache: dict = {}
    nombres_socios = _NombresSocios()
    for doc in docs:
        doc["_id"] = str(doc["_id"])
        socios_info = []
        for mid in doc.get("socios", []):
            if mid not in member_cache:
                m = nombres_socios.get(mid)
                member_cache[mid] = f"{m.get('nombres','') if m else ''} {m.get('apellidos','') if m else ''}".strip()
            socios_info.append({"member_id": mid, "nombre": member_cache[mid] or mid})
        doc["socios_info"] = socios_info
    medios_por_fk(docs)
    poner_postulantes(docs)
    return docs, total


def completar_lineas(items: list) -> list:
    """Completa cada línea con su producto y su código SUNAT, solo por FK (R8): una línea que salda un pago toma el
    producto de ese pago (`payments.producto_id`) y toda línea con producto toma su código. No pisa lo que la línea ya
    trae ni adivina por nombre. Lo usan create_comprobante y update_comprobante, así un borrador armado desde la página
    web, Cobranzas o Fraccionamientos queda igual que uno del constructor (pedido del usuario, 2026-12-23)."""
    if not items:
        return items
    pids = {it["payment_id"] for it in items
            if not it.get("producto_id") and ObjectId.is_valid(str(it.get("payment_id") or ""))}
    prod_de_pago = {str(p["_id"]): str(p.get("producto_id") or "") for p in payments_col.find(
        {"_id": {"$in": [ObjectId(x) for x in pids]}}, {"producto_id": 1})} if pids else {}
    for it in items:
        if not it.get("producto_id") and prod_de_pago.get(str(it.get("payment_id") or "")):
            it["producto_id"] = prod_de_pago[str(it["payment_id"])]
    ids = {it["producto_id"] for it in items if not it.get("codigo_sunat") and ObjectId.is_valid(str(it.get("producto_id") or ""))}
    codigos = {str(p["_id"]): p.get("codigo_sunat") or "" for p in productos_col.find(
        {"_id": {"$in": [ObjectId(x) for x in ids]}}, {"codigo_sunat": 1})} if ids else {}
    for it in items:
        if not it.get("codigo_sunat") and codigos.get(str(it.get("producto_id") or "")):
            it["codigo_sunat"] = codigos[str(it["producto_id"])]
    return items


def ruc_valido(ruc: str) -> bool:
    """11 dígitos, prefijo de SUNAT (10, 15, 16, 17, 20) y dígito verificador (módulo 11)."""
    if not _re.fullmatch(r"(10|15|16|17|20)\d{9}", ruc or ""):
        return False
    suma = sum(int(d) * p for d, p in zip(ruc[:10], (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)))
    dv = 11 - suma % 11
    return {10: 0, 11: 1}.get(dv, dv) == int(ruc[10])


def empresa_por_ruc(ruc: str, razon_social: str = "", direccion: str = "", crear: bool = True) -> dict | None:
    """La empresa se identifica por su RUC, como una persona por su DNI (decisión del usuario, 2026-12-23): nunca por
    el nombre. Si el RUC es válido y no está en Empresas, la crea con la razón social y la dirección del comprobante,
    marcada «por revisar» (para completar su contacto). Devuelve {_id, ruc, razon_social, nombre} o None."""
    ruc = _re.sub(r"\D", "", str(ruc or ""))
    if not ruc_valido(ruc):
        return None
    campos = {"ruc": 1, "razon_social": 1, "nombre": 1}
    emp = companies_col.find_one({"ruc": ruc}, campos)
    if emp or not crear or not (razon_social or "").strip():
        return emp
    nombre = " ".join(razon_social.split())[:200]
    try:
        companies_col.insert_one({
            "nombre": nombre, "razon_social": nombre, "ruc": ruc, "direccion": " ".join((direccion or "").split())[:300],
            "tipo": "empresa", "contacto_nombre": "", "contacto_email": "", "contacto_telefono": "",
            "activo": True, "por_revisar": True, "origen": "comprobante", "created_at": datetime.now(timezone.utc),
        })
    except DuplicateKeyError:
        pass    # otra solicitud la creó en el mismo instante (índice único por RUC)
    return companies_col.find_one({"ruc": ruc}, campos)


def empresa_de(empresa_id: str = "", ruc: str = "", campos: dict | None = None) -> dict | None:
    """La empresa registrada por su FK (`empresa_id`) o su RUC (su DNI). Nunca por el nombre: nada se adivina
    (decisión del usuario, 2026-12-23). Única forma de identificar una empresa en toda la plataforma (pagos,
    comprobantes, correos, facturación por empresa); nunca crea nada (para eso, empresa_por_ruc)."""
    campos = campos or {"nombre": 1, "razon_social": 1, "ruc": 1, "contacto_email": 1, "contacto_nombre": 1}
    if ObjectId.is_valid(str(empresa_id or "")):
        e = companies_col.find_one({"_id": ObjectId(str(empresa_id))}, campos)
        if e:
            return e
    r = _re.sub(r"\D", "", str(ruc or ""))
    if ruc_valido(r):
        return companies_col.find_one({"ruc": r}, campos)
    return None


def _empresa_del_comprobante(empresa: str, ruc: str, direccion: str = "",
                             empresa_id: str = "") -> tuple[str, str, str | None]:
    """(empresa, ruc, empresa_id) de un comprobante: por la empresa elegida de la lista (FK) o por su RUC, que la crea
    si falta. Sin ninguno de los dos (boletas con DNI, recibos, registros antiguos) queda sin vínculo: el texto
    nunca se usa para adivinar la empresa."""
    emp, ruc = (empresa or "").strip(), _re.sub(r"\D", "", str(ruc or ""))
    elegida = empresa_de(empresa_id=empresa_id) if empresa_id else None
    if elegida:
        nombre = emp or elegida.get("razon_social") or elegida.get("nombre") or ""
        return nombre, ruc or elegida.get("ruc") or "", str(elegida["_id"])
    if ruc_valido(ruc):
        e = empresa_por_ruc(ruc, emp, direccion)
        if e:
            return emp or e.get("razon_social") or e.get("nombre") or "", ruc, str(e["_id"])
        return emp, ruc, None
    return emp, ruc, None   # sin RUC válido: el número (p. ej. un DNI) se conserva tal cual


def create_comprobante(numero: str, tipo: str, fecha_emision: str, monto_total: float,
                        producto_nombre: str, concepto: str, empresa: str,
                        socios: list, items: list = None, ruc: str = "",
                        estado: str = "emitido",
                        destinatario_id: str = "",
                        destinatario_nombre: str = "",
                        destinatario_dni: str = "",
                        medio_pago: str = "",
                        xml_raw: str = "",
                        fecha_vencimiento: str = "",
                        estado_credito: str = "",
                        fecha_pago: str = "", tributos_xml: dict | None = None,
                        cuotas_credito: list | None = None, origen_emision: str = "",
                        direccion: str = "", empresa_id: str = "") -> str:
    # Derive socios from items if provided
    if items:
        completar_lineas(items)
        if not (medio_pago or "").strip():   # nace con el método de los pagos que salda (por FK)
            _tmp = {"items": items}
            medios_por_fk([_tmp])
            medio_pago = _tmp["medio_efectivo"]
        tributos.sellar(items)
        seen = set()
        socios = [it["member_id"] for it in items
                  if it.get("member_id") and it["member_id"] not in seen and not seen.add(it["member_id"])]
    emp, ruc_emp, empresa_id = _empresa_del_comprobante(empresa, ruc, direccion, empresa_id)
    doc = {
        "numero":               numero.strip(),
        "tipo":                 tipo,
        "fecha_emision":        fecha_emision,
        "fecha_carga":          datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "monto_total":          monto_total,
        "producto_nombre":      producto_nombre.strip(),
        "concepto":             concepto.strip(),
        "empresa":              emp,
        "empresa_id":           empresa_id,
        "ruc_empresa":          ruc_emp,
        "socios":               socios,
        "items":                items or [],
        "estado":               estado,
        "medio_pago":           medio_pago.strip() if medio_pago else "",
        "fecha_pago":           fecha_pago.strip() if fecha_pago else "",
        "xml_raw":              xml_raw or "",
        "fecha_vencimiento":    fecha_vencimiento.strip() if fecha_vencimiento else "",
        "estado_credito":       estado_credito or ("pendiente" if fecha_vencimiento else ""),
        "destinatario_id":      destinatario_id.strip() if destinatario_id else "",
        "destinatario_nombre":  destinatario_nombre.strip() if destinatario_nombre else "",
        "destinatario_dni":     destinatario_dni.strip() if destinatario_dni else "",
        "origen_emision":       origen_emision if origen_emision in catalogos.ORIGENES_EMISION else "",
        "created_at":           datetime.now(timezone.utc),
    }
    if not doc["items"]:
        # Sin líneas: lo usan las cuotas. Una venta sin socio debe decir si lleva IGV.
        doc["tipo_afectacion"] = tributos.EXONERADO if socios else ""
    if tributos_xml:
        doc["tributos"] = tributos_xml
    if cuotas_credito:
        doc["cuotas_credito"] = cuotas_credito
        doc["fecha_vencimiento"] = cuotas_credito[-1]["fecha_venc"]
        doc["estado_credito"] = doc["estado_credito"] or "pendiente"
    result = comprobantes_col.insert_one(doc)
    return str(result.inserted_id)


def _nombre_clave(texto: str) -> frozenset:
    import unicodedata
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().upper()
    return frozenset(p for p in _re.split(r"[^A-Z0-9]+", t) if len(p) > 1)


def buscar_borrador_para_xml(data: dict) -> dict | None:
    """Borrador (pre_registrado) del mismo tipo que corresponde a un XML importado.

    Factura: por RUC del cliente (en el borrador o en su empresa). Boleta: por DNI del borrador, por
    el socio que tiene ese DNI en el padrón, por los socios del XML o, al final, por el nombre del
    cliente. Si hay varios, gana el de igual monto y luego el más reciente."""
    tipo, doc, monto = data.get("tipo"), (data.get("ruc_empresa") or "").strip(), data.get("monto_total") or 0
    base = {"estado": "pre_registrado", "tipo": tipo}
    condiciones: list[dict] = []
    if len(doc) == 11 and doc.isdigit():
        condiciones.append({"ruc_empresa": doc})
        ids = [str(c["_id"]) for c in companies_col.find({"ruc": doc}, {"_id": 1})]
        if ids:
            condiciones.append({"empresa_id": {"$in": ids}})
    elif len(doc) == 8 and doc.isdigit():
        condiciones.append({"destinatario_dni": doc})
        socios = [m["member_id"] for m in members_col.find({"dni": doc}, {"member_id": 1})]
        socios += [it["member_id"] for it in data.get("items") or [] if it.get("member_id")]
        if socios:
            condiciones += [{"destinatario_id": {"$in": socios}}, {"socios": {"$in": socios}}]
    candidatos = list(comprobantes_col.find({**base, "$or": condiciones}).sort("created_at", -1)) if condiciones else []
    if not candidatos and len(doc) == 8 and data.get("razon_social"):
        clave = _nombre_clave(data["razon_social"])
        candidatos = [c for c in comprobantes_col.find(base).sort("created_at", -1)
                      if clave and _nombre_clave(c.get("destinatario_nombre") or "") == clave]
    # Un borrador de la web, o con una entrada u otra venta, solo se completa con un XML del mismo monto:
    # si no, la boleta de la cuota de un socio completaría el borrador de su evento (o al revés).
    candidatos = [c for c in candidatos if all(not i.get("orden_id") and tributos.salda_cuota(i)
                                               for i in c.get("items") or [])
                  or abs(float(c.get("monto_total") or 0) - float(monto)) < 0.01]
    if not candidatos:
        return None
    mismo_monto = [c for c in candidatos if abs(float(c.get("monto_total") or 0) - float(monto)) < 0.01]
    return (mismo_monto or candidatos)[0]


def borradores_ya_emitidos() -> list[dict]:
    """Borradores de «Preparar» que parecen ya emitidos: hay un comprobante del mismo tipo y monto,
    creado después, para el mismo socio, la misma empresa (RUC) o el mismo nombre de cliente.
    Pasaba cuando el XML no encontraba su borrador y creaba otro comprobante (dos registros)."""
    res = []
    for b in comprobantes_col.find({"estado": "pre_registrado"}).sort("created_at", -1).limit(300):
        socios = [s for s in (b.get("socios") or []) + [b.get("destinatario_id")] if s]
        ors: list[dict] = []
        if socios:
            ors.append({"socios": {"$in": socios}})
        if b.get("ruc_empresa"):
            ors.append({"ruc_empresa": b["ruc_empresa"]})
        if b.get("empresa_id"):
            ors.append({"empresa_id": b["empresa_id"]})
        base = {"estado": {"$nin": ["pre_registrado", "anulado"]}, "tipo": b.get("tipo"),
                "monto_total": b.get("monto_total")}
        if b.get("created_at"):
            base["created_at"] = {"$gte": b["created_at"]}
        # Primero por FK: el pago de este borrador ya tiene un comprobante emitido (dato exacto).
        ya = [c for c in pagos_ya_facturados(b.get("items") or [], excluir_id=str(b["_id"])) if not c["borrador"]]
        otro = {"_id": ya[0]["comprobante_id"], "numero": ya[0]["numero"]} if ya else None
        # Un pago de ingreso se reconoce solo por su postulación y su producto: el ingreso y la cuota anual pueden valer
        # lo mismo, y una empresa paga por varios admitidos. Solo se compara con lo que no dice de quién es.
        de_ingreso = [i for i in b.get("items") or [] if i.get("postulante_id")]
        if de_ingreso:
            if not otro:
                otro = comprobantes_col.find_one({"estado": base["estado"], "tipo": {"$ne": "nota_credito"},
                    "anulado_por_nc": {"$ne": True}, "$or": [{"items": {"$elemMatch": {
                        "postulante_id": i["postulante_id"], "producto_id": i.get("producto_id")}}} for i in de_ingreso]}, {"numero": 1})
            base["items"] = {"$not": {"$elemMatch": {"$or": [{"postulante_id": {"$nin": [None, ""]}},
                                                             {"payment_id": {"$nin": [None, ""]}}]}}}
        if not otro and ors:
            otro = comprobantes_col.find_one({**base, "$or": ors}, {"numero": 1})
        if not otro and b.get("destinatario_nombre"):
            clave = _nombre_clave(b["destinatario_nombre"])
            otro = next((c for c in comprobantes_col.find(base, {"numero": 1, "xml_raw": 1}).limit(200)
                         if clave and clave <= _nombre_clave(c.get("xml_raw", "")[:20000])), None)
        if otro:
            res.append({"id": str(b["_id"]), "cliente": b.get("destinatario_nombre") or b.get("empresa") or "",
                        "tipo": b.get("tipo"), "monto": b.get("monto_total"), "creado": b.get("created_at"),
                        "emitido_id": str(otro["_id"]), "emitido_numero": otro.get("numero", "")})
    return res


def update_comprobante(comprobante_id: str, fields: dict) -> None:
    allowed = {"numero", "tipo", "fecha_emision", "monto_total",
               "producto_nombre", "concepto", "empresa", "empresa_id", "ruc_empresa",
               "socios", "items", "estado", "medio_pago", "fecha_pago", "xml_raw", "fecha_vencimiento",
               "estado_credito", "fecha_cobro", "cuotas_credito",
               "sunat_estado", "sunat_xml", "sunat_hash", "sunat_cdr_code",
               "sunat_cdr_desc", "sunat_accepted", "sunat_error", "sunat_emitido_at",
               "origen_emision", "sunat_baja", "sunat_verificacion", "orden_compra", "constancias", "banco_origen"}
    update = {k: v for k, v in fields.items() if k in allowed}
    if update.get("items"):
        completar_lineas(update["items"])
        tributos.sellar(update["items"], historico=True)
    if "empresa" in update or "ruc_empresa" in update:
        if "empresa" in update and "ruc_empresa" not in update:
            actual = comprobantes_col.find_one({"_id": ObjectId(comprobante_id)}, {"ruc_empresa": 1, "empresa": 1}) or {}
            # Mismo cliente: conserva su RUC; otro nombre sin RUC nuevo = sin RUC (se vincula solo por nombre exacto)
            mismo = (actual.get("empresa") or "").strip().lower() == (update["empresa"] or "").strip().lower()
            update["ruc_empresa"] = actual.get("ruc_empresa", "") if mismo else ""
        emp, ruc, eid = _empresa_del_comprobante(update.get("empresa", ""), update.get("ruc_empresa", ""),
                                                 empresa_id=update.get("empresa_id") or "")
        if "empresa" in update:
            update["empresa"] = emp
        update["ruc_empresa"], update["empresa_id"] = ruc, eid
    if update:
        comprobantes_col.update_one({"_id": ObjectId(comprobante_id)}, {"$set": update})


_SIN_COMPROBANTE = {
    "num_comprobante": None, "comprobante_id": None, "tipo_comprobante": None,
    "fecha_emision_comprobante": None, "comprobante_emitido": False,
}


def _desvincular_pagos(comprobante_id: str, items: list, modo: str) -> list[dict]:
    """Quita el comprobante de los pagos de esas líneas (solo por FK, R8). Devuelve lo que tocó.

    modo «anular»     → lo que hacía siempre anular un comprobante: el pago vuelve a «debe».
    modo «devolucion» → igual, y además se borra la fecha y el medio de pago (no hubo ingreso).
    modo «reemplazo»  → el pago conserva su estado: solo queda sin comprobante.
    Un pago parcial solo se desvincula: si se devolvió dinero, el parcial se corrige en Cobranzas.
    """
    devolver = modo in ("anular", "devolucion")
    tocados: list[dict] = []
    vistos: set = set()
    for item in items:
        pid, tipo = item.get("payment_id"), item.get("tipo_pago")
        if not pid:
            continue
        try:
            oid = ObjectId(pid)
        except Exception:
            continue
        clave = (pid, tipo, item.get("cuota_numero"))
        if clave in vistos:
            continue
        vistos.add(clave)
        r = None
        if tipo == "principal":
            cambios = dict(_SIN_COMPROBANTE)
            if devolver:
                cambios["estado"] = "debe"
            if modo == "devolucion":
                cambios.update({"fecha_pago": None, "medio_pago": None, "banco_origen": None, "pagado_por": None})
            r = payments_col.update_one({"_id": oid, "comprobante_id": comprobante_id}, {"$set": cambios})
            payments_col.update_one({"_id": oid, "descuento.origen": "comprobante",
                                     "descuento.comprobante_id": comprobante_id}, {"$unset": {"descuento": ""}})
        elif tipo == "cuota" and item.get("cuota_numero") is not None:
            cambios = {"cuotas.$.num_comprobante": None, "cuotas.$.comprobante_id": None,
                       "cuotas.$.fecha_emision_comprobante": None}
            if devolver:
                cambios.update({"cuotas.$.estado": "pendiente", "cuotas.$.fecha_pago": None})
            if modo == "devolucion":
                cambios["cuotas.$.medio_pago"] = None
            r = payments_col.update_one(
                {"_id": oid, "cuotas": {"$elemMatch": {"numero": item["cuota_numero"],
                                                       "comprobante_id": comprobante_id}}},
                {"$set": cambios},
            )
            _sync_estado_from_cuotas(pid)
        elif tipo == "parcial":
            r = payments_col.update_one(
                {"_id": oid, "pagos_parciales.comprobante_id": comprobante_id},
                {"$set": {"pagos_parciales.$.num_comprobante": None, "pagos_parciales.$.comprobante_id": None}},
            )
            _sync_estado_from_parciales(pid)
        if r is not None and r.modified_count:
            tocados.append({"payment_id": pid, "tipo_pago": tipo, "cuota_numero": item.get("cuota_numero"),
                            "member_id": item.get("member_id"), "accion": modo})
    return tocados


def delete_comprobante(comprobante_id: str, efecto: str = "anular", registro: dict | None = None) -> list[dict]:
    """Anula el comprobante en la plataforma (estado «anulado»). `efecto` decide los pagos vinculados:
    «anular» o «devolucion» → vuelven a «debe»; «reemplazo» → siguen pagados, sin comprobante.
    `registro` = {motivo, usuario, ...} queda en `anulacion`. Quién puede anular qué lo decide la ruta."""
    comp = comprobantes_col.find_one({"_id": ObjectId(comprobante_id)}, {"items": 1, "tipo": 1})
    if comp and comp.get("tipo") == "nota_credito":
        anular_nota_credito(comprobante_id)
        return []
    cambios: dict = {"estado": "anulado"}
    if registro:
        cambios["anulacion"] = {**registro, "efecto": efecto, "fecha": datetime.now(timezone.utc)}
    comprobantes_col.update_one({"_id": ObjectId(comprobante_id)}, {"$set": cambios})
    if not comp:
        return []
    tocados = _desvincular_pagos(comprobante_id, comp.get("items") or [], efecto)
    # Pagos que apuntan al comprobante sin estar en sus líneas
    resto = dict(_SIN_COMPROBANTE)
    if efecto != "reemplazo":
        resto["estado"] = "debe"
    payments_col.update_many({"comprobante_id": comprobante_id}, {"$set": resto})
    return tocados


def motivo_no_eliminar_comprobante(comp: dict) -> str:
    """Por qué un registro de comprobante no se puede eliminar ("" = se puede). Solo se elimina lo anulado que nunca
    llegó a SUNAT desde la plataforma y que nada referencia (pagos, banco, notas de crédito): un registro equivocado
    o duplicado. Lo que la plataforma envió a SUNAT se conserva siempre (se corrige con nota de crédito o baja)."""
    if comp.get("estado") != "anulado":
        return "Primero anúlalo: solo se elimina un registro anulado."
    if comp.get("sunat_estado") or comp.get("sunat_xml") or comp.get("sunat_hash") or comp.get("sunat_baja"):
        return ("La plataforma lo envió a SUNAT: se conserva. Si sigue vigente en SUNAT, anúlalo con una nota de "
                "crédito.")
    cid = str(comp["_id"])
    if payments_col.count_documents({"$or": [{"comprobante_id": cid}, {"cuotas.comprobante_id": cid},
                                             {"pagos_parciales.comprobante_id": cid}]}, limit=1):
        return "Todavía hay un pago de Cobranzas vinculado a este comprobante."
    if comprobantes_col.count_documents({"$or": [{"doc_ref_id": cid}, {"notas_credito.id": cid}]}, limit=1):
        return "Tiene una nota de crédito que lo referencia."
    if _db.bancos_movimientos.count_documents({"conciliacion.vinculos.id": cid}, limit=1):
        return "Está conciliado con un movimiento del banco: quítalo de esa conciliación primero."
    return ""


def eliminar_registro_comprobante(comprobante_id: str, usuario: str) -> dict:
    """Borra un registro anulado que nunca existió en SUNAT (ver motivo_no_eliminar_comprobante). Guarda una copia
    en `comprobantes_eliminados` (quién y cuándo). Devuelve el registro borrado."""
    comp = comprobantes_col.find_one({"_id": ObjectId(comprobante_id)})
    if not comp:
        raise ValueError("Comprobante no encontrado")
    motivo = motivo_no_eliminar_comprobante(comp)
    if motivo:
        raise ValueError(motivo)
    _db.comprobantes_eliminados.insert_one({**comp, "_id": ObjectId(), "comprobante_id": comprobante_id,
                                           "eliminado_por": usuario, "eliminado_at": datetime.now(timezone.utc)})
    comprobantes_col.delete_one({"_id": comp["_id"]})
    return comp


# ── Notas de crédito ──────────────────────────────────────────────────────────
# Una nota de crédito es un comprobante con tipo «nota_credito» y FK `doc_ref_id` al comprobante
# que modifica. Sus líneas son solo descriptivas (sin payment_id): lo que cambia en los pagos lo
# decide el equipo con `efecto_pago` y se aplica sobre las líneas del original (`lineas_ref`).

def _saldo_comprobante(original: dict) -> float:
    """Lo que aún se puede acreditar: monto del comprobante menos sus notas de crédito vigentes."""
    acreditado = sum(_sf(n.get("monto")) for n in (original.get("notas_credito") or []))
    return round(_sf(original.get("monto_total")) - acreditado, 2)


def _recalcular_notas_de(original_id: str) -> None:
    """Rehace en el original la lista de notas vigentes, lo acreditado y si quedó anulado."""
    notas = list(comprobantes_col.find(
        {"tipo": "nota_credito", "doc_ref_id": original_id, "estado": {"$ne": "anulado"}},
        {"numero": 1, "monto_total": 1, "fecha_emision": 1, "motivo_codigo": 1},
    ).sort("fecha_emision", 1))
    original = comprobantes_col.find_one({"_id": ObjectId(original_id)}, {"monto_total": 1})
    if not original:
        return
    acreditado = round(sum(_sf(n.get("monto_total")) for n in notas), 2)
    comprobantes_col.update_one({"_id": ObjectId(original_id)}, {"$set": {
        "notas_credito": [{"id": str(n["_id"]), "numero": n.get("numero", ""), "monto": _sf(n.get("monto_total")),
                           "fecha": n.get("fecha_emision", ""), "motivo_codigo": n.get("motivo_codigo", "")}
                          for n in notas],
        "monto_acreditado": acreditado,
        "anulado_por_nc": bool(notas) and acreditado >= _sf(original.get("monto_total")) - 0.009,
    }})


def info_para_nota_credito(original_id: str) -> dict | None:
    """Lo que necesita el formulario: datos del original, sus líneas con el estado de cada pago y el saldo."""
    try:
        original = comprobantes_col.find_one({"_id": ObjectId(original_id)})
    except Exception:
        return None
    if not original:
        return None
    lineas = []
    for idx, it in enumerate(original.get("items") or []):
        pago = None
        if it.get("payment_id"):
            try:
                pago = payments_col.find_one({"_id": ObjectId(it["payment_id"])},
                                             {"estado": 1, "periodo": 1, "comprobante_id": 1})
            except Exception:
                pago = None
        m = members_col.find_one({"member_id": it.get("member_id")}, {"nombres": 1, "apellidos": 1}) \
            if it.get("member_id") else None
        lineas.append({
            "idx": idx,
            "member_id": it.get("member_id") or "",
            "nombre": f"{(m or {}).get('apellidos', '')} {(m or {}).get('nombres', '')}".strip(),
            "producto_nombre": it.get("producto_nombre") or "",
            "monto": _sf(it.get("monto")),
            "tipo_pago": it.get("tipo_pago") or "",
            "cuota_numero": it.get("cuota_numero"),
            "periodo": (pago or {}).get("periodo", ""),
            "estado_pago": (pago or {}).get("estado", ""),
            "vinculado": bool(pago),
        })
    return {
        "id": str(original["_id"]),
        "numero": original.get("numero", ""),
        "tipo": original.get("tipo", ""),
        "estado": original.get("estado", ""),
        "fecha_emision": original.get("fecha_emision", ""),
        "monto_total": _sf(original.get("monto_total")),
        "saldo": _saldo_comprobante(original),
        "empresa": original.get("empresa", ""),
        "destinatario": original.get("destinatario_nombre", ""),
        "sunat_emitido": original.get("sunat_estado") == "emitido",
        "notas_credito": original.get("notas_credito") or [],
        "lineas": lineas,
    }


def _lineas_elegidas(original: dict, lineas_idx: list | None) -> list:
    items = original.get("items") or []
    if lineas_idx is None:
        return list(items)
    elegidas = []
    for i in lineas_idx:
        try:
            elegidas.append(items[int(i)])
        except (ValueError, IndexError, TypeError):
            raise ValueError("Una de las líneas elegidas no existe en el comprobante")
    return elegidas


def _aplicar_efecto(nc_id: str, original: dict, efecto: str, lineas: list,
                    lineas_idx: list | None) -> list[dict]:
    if efecto == "ninguno":
        return []
    tocados = _desvincular_pagos(str(original["_id"]), lineas, efecto)
    # Las líneas afectadas quedan marcadas con la nota: ninguna sincronización (al arrancar el
    # servidor, «vincular pagos» o al editar el comprobante) vuelve a marcar esos pagos como pagados.
    items = list(original.get("items") or [])
    for i in (range(len(items)) if lineas_idx is None else lineas_idx):
        if 0 <= int(i) < len(items):
            items[int(i)] = {**items[int(i)], "nc_id": nc_id}
    if items:
        comprobantes_col.update_one({"_id": original["_id"]}, {"$set": {"items": items}})
    # Comprobante sin líneas vinculadas (datos antiguos): pagos que lo apuntan directamente.
    if not any(it.get("payment_id") for it in lineas) and not (original.get("items") or []):
        for p in payments_col.find({"comprobante_id": str(original["_id"])}, {"member_id": 1}):
            tocados += _desvincular_pagos(str(original["_id"]), [{
                "payment_id": str(p["_id"]), "tipo_pago": "principal", "member_id": p.get("member_id"),
            }], efecto)
    return tocados


def registrar_nota_credito(original_id: str, numero: str, fecha_emision: str, motivo_codigo: str,
                           motivo: str, monto: float, lineas_idx: list | None, efecto: str,
                           origen: str = "manual", items_xml: list | None = None,
                           xml_raw: str = "", sunat: dict | None = None,
                           validar_saldo: bool = True, tributos_xml: dict | None = None) -> tuple[str, list[dict]]:
    """Registra una nota de crédito sobre un comprobante y aplica su efecto en los pagos.

    `lineas_idx` = posiciones de las líneas del original que afecta (None = todas).
    `efecto` = clave de catalogos.EFECTOS_NOTA_CREDITO, o "" si queda por definir (importación XML).
    Devuelve (id de la nota, pagos que cambiaron).
    """
    from config import catalogos
    numero = (numero or "").strip().upper()
    if not numero:
        raise ValueError("Falta el número de la nota de crédito")
    if motivo_codigo not in catalogos.MOTIVOS_NOTA_CREDITO:
        raise ValueError("Elige el motivo de la nota de crédito")
    if efecto and efecto not in catalogos.EFECTOS_NOTA_CREDITO:
        raise ValueError("Efecto en la cobranza no válido")
    monto = round(_sf(monto), 2)
    if monto <= 0:
        raise ValueError("El monto debe ser mayor a cero")
    original = comprobantes_col.find_one({"_id": ObjectId(original_id)})
    if not original or original.get("tipo") not in ("boleta", "factura"):
        raise ValueError("El comprobante que modifica no existe o no es boleta ni factura")
    if original.get("estado") != "emitido":
        raise ValueError("Solo se puede hacer una nota de crédito de un comprobante emitido")
    if comprobantes_col.find_one({"tipo": "nota_credito", "numero": numero, "estado": {"$ne": "anulado"}}):
        raise ValueError(f"Ya existe la nota de crédito {numero}")
    saldo = _saldo_comprobante(original)
    if validar_saldo and monto > saldo + 0.009:
        raise ValueError(f"El monto supera lo que queda por acreditar del comprobante (S/ {saldo:.2f})")
    lineas = _lineas_elegidas(original, lineas_idx)
    if efecto in ("devolucion", "reemplazo") and lineas_idx is not None and not lineas:
        raise ValueError("Elige qué líneas del comprobante afecta la nota")

    if items_xml:
        items = [{k: it.get(k) for k in ("member_id", "producto_nombre", "monto", "codigo_sunat")}
                 for it in items_xml]
    else:
        items = [{"member_id": it.get("member_id"), "producto_nombre": it.get("producto_nombre"),
                  "monto": _sf(it.get("monto")), "codigo_sunat": it.get("codigo_sunat")} for it in lineas]
        # Descuento parcial con una sola línea: la línea lleva el monto de la nota.
        if len(items) == 1 or not items:
            items = [{**(items[0] if items else {}), "monto": monto}]
    socios = list(dict.fromkeys(it["member_id"] for it in items if it.get("member_id"))) or original.get("socios") or []
    tributos_nota = tributos_xml or tributos.totales(tributos.lineas_de_nota(original, monto, lineas_idx, motivo))
    ahora = datetime.now(timezone.utc)
    doc = {
        "numero":              numero,
        "tipo":                "nota_credito",
        "fecha_emision":       fecha_emision or _date.today().isoformat(),
        "fecha_carga":         ahora.strftime("%Y-%m-%d"),
        "monto_total":         monto,
        "producto_nombre":     catalogos.MOTIVOS_NOTA_CREDITO[motivo_codigo],
        "concepto":            (motivo or catalogos.MOTIVOS_NOTA_CREDITO[motivo_codigo]).strip(),
        "motivo_codigo":       motivo_codigo,
        "motivo":              (motivo or catalogos.MOTIVOS_NOTA_CREDITO[motivo_codigo]).strip(),
        "doc_ref_id":          str(original["_id"]),
        "doc_ref_numero":      original.get("numero", ""),
        "doc_ref_tipo":        original.get("tipo", ""),
        "lineas_ref":          [int(i) for i in lineas_idx] if lineas_idx is not None else None,
        "empresa":             original.get("empresa", ""),
        "empresa_id":          original.get("empresa_id"),
        "ruc_empresa":         original.get("ruc_empresa", ""),
        "destinatario_id":     original.get("destinatario_id", ""),
        "destinatario_nombre": original.get("destinatario_nombre", ""),
        "destinatario_dni":    original.get("destinatario_dni", ""),
        "socios":              socios,
        "items":               items,
        "tributos":            tributos_nota,
        "estado":              "emitido",
        "origen":              origen,
        "efecto_pago":         efecto,
        "pagos_afectados":     [],
        "xml_raw":             xml_raw or "",
        "created_at":          ahora,
    }
    if sunat:
        doc.update(sunat)
    nc_id = str(comprobantes_col.insert_one(doc).inserted_id)
    tocados = _aplicar_efecto(nc_id, original, efecto, lineas, lineas_idx) if efecto else []
    if efecto:
        comprobantes_col.update_one({"_id": ObjectId(nc_id)},
                                    {"$set": {"pagos_afectados": tocados, "efecto_aplicado_at": ahora}})
    _recalcular_notas_de(str(original["_id"]))
    return nc_id, tocados


def aplicar_efecto_nota_credito(nc_id: str, efecto: str, lineas_idx: list | None) -> list[dict]:
    """Define el efecto de una nota que quedó pendiente (importada por XML). Se aplica una sola vez."""
    from config import catalogos
    if efecto not in catalogos.EFECTOS_NOTA_CREDITO:
        raise ValueError("Elige qué pasa con la cobranza")
    nc = comprobantes_col.find_one({"_id": ObjectId(nc_id), "tipo": "nota_credito"})
    if not nc:
        raise ValueError("Nota de crédito no encontrada")
    if nc.get("efecto_pago"):
        raise ValueError("El efecto de esta nota ya se aplicó")
    if not nc.get("doc_ref_id"):
        raise ValueError(f"El comprobante {nc.get('doc_ref_numero') or ''} no está en la plataforma. "
                         "Impórtalo primero; la nota se vincula sola.")
    original = comprobantes_col.find_one({"_id": ObjectId(nc["doc_ref_id"])})
    if not original:
        raise ValueError("El comprobante que modifica ya no existe")
    lineas = _lineas_elegidas(original, lineas_idx)
    if efecto in ("devolucion", "reemplazo") and lineas_idx is not None and not lineas:
        raise ValueError("Elige qué líneas del comprobante afecta la nota")
    tocados = _aplicar_efecto(nc_id, original, efecto, lineas, lineas_idx)
    comprobantes_col.update_one({"_id": ObjectId(nc_id)}, {"$set": {
        "efecto_pago": efecto, "pagos_afectados": tocados, "efecto_aplicado_at": datetime.now(timezone.utc),
        "lineas_ref": [int(i) for i in lineas_idx] if lineas_idx is not None else None,
    }})
    return tocados


def anular_nota_credito(nc_id: str) -> None:
    """Quita el registro de la nota. No restaura los pagos: eso se corrige en Cobranzas."""
    nc = comprobantes_col.find_one({"_id": ObjectId(nc_id), "tipo": "nota_credito"}, {"doc_ref_id": 1})
    if not nc:
        return
    comprobantes_col.update_one({"_id": nc["_id"]}, {"$set": {"estado": "anulado"}})
    if nc.get("doc_ref_id"):
        _recalcular_notas_de(nc["doc_ref_id"])


def vincular_notas_pendientes(comprobante_id: str, numero: str) -> int:
    """Al cargar un comprobante, se le unen las notas de crédito importadas antes que él."""
    r = comprobantes_col.update_many(
        {"tipo": "nota_credito", "doc_ref_numero": numero, "doc_ref_id": None, "estado": {"$ne": "anulado"}},
        {"$set": {"doc_ref_id": comprobante_id}},
    )
    if r.modified_count:
        _recalcular_notas_de(comprobante_id)
    return r.modified_count


def sync_comp_credito_to_payments(comprobante_id: str, nuevo_estado: str, fecha_cobro: str = "") -> None:
    """Sincroniza el estado de cobranza de un comprobante crédito hacia los payments vinculados: «debe» mientras la
    empresa no paga (Cobranzas lo muestra «a cargo de la empresa») y «pagado» al cobrarlo."""
    catalogos.invalidar()
    comp = comprobantes_col.find_one({"_id": ObjectId(comprobante_id)})
    if not comp:
        return
    empresa = comp.get("empresa") or None
    for item in (comp.get("items") or []):
        pid = item.get("payment_id")
        if not pid or item.get("tipo_pago") != "principal" or item.get("nc_id"):   # lo de una nota de crédito lo decidió ella
            continue
        try:
            update_payment(pid, estado=nuevo_estado,
                           fecha_pago=fecha_cobro or None,
                           empresa=empresa,
                           comprobante_id=comprobante_id)
        except Exception:
            pass


def cobrar_cuota_credito(comprobante_id: str, numero: int | None, fecha: str) -> dict:
    """Marca pagada una cuota (o todas las pendientes si numero es None). Al quedar todas pagadas, el
    comprobante pasa a cobrado y sus cuotas de socio a «pagado» en Cobranzas."""
    comp = comprobantes_col.find_one({"_id": ObjectId(comprobante_id)})
    if not comp or not forma_pago.es_credito(comp):
        raise ValueError("Ese comprobante no es al crédito.")
    cuotas = forma_pago.cuotas_de(comp)
    objetivo = [c for c in cuotas if c["estado"] != "pagado" and (numero is None or c["numero"] == numero)]
    if not objetivo:
        raise ValueError("Esa cuota ya estaba pagada.")
    for c in objetivo:
        c.update(estado="pagado", fecha_pago=fecha)
    cambios = {"cuotas_credito": cuotas}
    todas = all(c["estado"] == "pagado" for c in cuotas)
    if todas:
        cambios.update(estado_credito="cobrado", fecha_cobro=max(c["fecha_pago"] for c in cuotas))
    comprobantes_col.update_one({"_id": comp["_id"]}, {"$set": cambios})
    if todas:
        sync_comp_credito_to_payments(comprobante_id, "pagado", cambios["fecha_cobro"])
    return {"cuotas": cuotas, "cobrado": todas}


def cobrar_segun_banco(comprobante_id: str, cubiertas: dict[int, str]) -> bool:
    """Una factura al crédito dice lo mismo que el banco (decisión del usuario, 2026-12-29): la cuota cuyo abono está
    conciliado queda cobrada con la fecha del banco, y si se quita esa conciliación vuelve a pendiente. `cubiertas` =
    {n.º de cuota: fecha del abono} (bancos.cobrar_creditos). Lo cobrado a mano no se toca. True si algo cambió."""
    comp = comprobantes_col.find_one({"_id": ObjectId(comprobante_id)}, SIN_XML)
    if (not comp or comp.get("estado") in ("anulado", "pre_registrado") or comp.get("anulado_por_nc")
            or comp.get("tipo") == "nota_credito" or not forma_pago.es_credito(comp)):
        return False
    cuotas = forma_pago.cuotas_de(comp)
    antes = [dict(c) for c in cuotas]
    for c in cuotas:
        fecha = cubiertas.get(int(c["numero"]))
        if fecha and (c["estado"] != "pagado" or c.get("por_banco")):
            c.update(estado="pagado", fecha_pago=fecha, por_banco=True)
        elif not fecha and c.pop("por_banco", None):
            c.update(estado="pendiente", fecha_pago="")
    if cuotas == antes:
        return False
    cambios: dict = {"cuotas_credito": cuotas}
    todas = all(c["estado"] == "pagado" for c in cuotas)
    if todas:
        cobro = max(c["fecha_pago"] for c in cuotas)
        cambios.update(estado_credito="cobrado", fecha_cobro=cobro)
        # Sin fecha de pago, con la que puso el banco antes o con una posterior al abono (la del vencimiento): manda el banco
        if comp.get("fecha_pago_por_banco") or not comp.get("fecha_pago") or comp["fecha_pago"] > cobro:
            cambios.update(fecha_pago=cobro, fecha_pago_por_banco=True)
    else:
        cambios.update(estado_credito="pendiente", fecha_cobro="")
        if comp.get("fecha_pago_por_banco"):
            cambios.update(fecha_pago="", fecha_pago_por_banco=False)
    comprobantes_col.update_one({"_id": comp["_id"]}, {"$set": cambios})
    if todas:
        sync_comp_credito_to_payments(comprobante_id, "pagado", cambios["fecha_cobro"])
    elif all(c["estado"] == "pagado" for c in antes):
        sync_comp_credito_to_payments(comprobante_id, "debe")
    return True


def numero_ocupado(tipo: str, numero: str, excluir_id: str | None = None) -> dict | None:
    """El comprobante vigente que ya usa ese tipo y número (sin contar anulados ni borradores), o None.
    Una nota de crédito y una factura de la serie E001 pueden compartir número: se compara por tipo."""
    numero = (numero or "").strip()
    if not numero:
        return None
    q: dict = {"numero": {"$regex": f"^{_re.escape(numero)}$", "$options": "i"},
               "tipo": tipo, "estado": {"$nin": ["anulado", "pre_registrado"]}}
    if excluir_id and ObjectId.is_valid(excluir_id):
        q["_id"] = {"$ne": ObjectId(excluir_id)}
    return comprobantes_col.find_one(q, {"numero": 1, "empresa": 1, "fecha_emision": 1, "destinatario_nombre": 1})


def pagos_ya_facturados(items: list, excluir_id: str | None = None) -> list[dict]:
    """Líneas que cobran un pago (o una cuota) que ya tiene otro comprobante o un borrador: hacer otro sería
    facturar dos veces lo mismo. Solo por FK (R8): `payment_id` + `tipo_pago` (+ `cuota_numero`). Una línea que
    una nota de crédito ya resolvió (`nc_id`) no cuenta. Devuelve [{member_id, periodo, numero, comprobante_id,
    borrador, creado}] — `borrador` = el otro aún no tiene número."""
    res: list[dict] = []
    vistos: set = set()
    excluir = ObjectId(excluir_id) if excluir_id and ObjectId.is_valid(str(excluir_id)) else None
    for it in items or []:
        pid, tipo = str(it.get("payment_id") or ""), it.get("tipo_pago")
        if not pid or tipo not in ("principal", "cuota") or not ObjectId.is_valid(pid):
            continue
        if tipo == "cuota" and it.get("cuota_numero") is None:
            continue
        clave = (pid, tipo, it.get("cuota_numero"))
        if clave in vistos:
            continue
        vistos.add(clave)
        linea = {"payment_id": pid, "tipo_pago": tipo, "nc_id": None}
        if tipo == "cuota":
            linea["cuota_numero"] = it.get("cuota_numero")
        q: dict = {"items": {"$elemMatch": linea}, "estado": {"$ne": "anulado"},
                   "tipo": {"$in": ["boleta", "factura", "recibo"]}}
        if excluir:
            q["_id"] = {"$ne": excluir}
        otro = comprobantes_col.find_one(q, {"numero": 1, "estado": 1, "created_at": 1})
        pago = payments_col.find_one({"_id": ObjectId(pid)}, {"member_id": 1, "periodo": 1, "comprobante_id": 1,
                                                             "cuotas": 1})
        if not otro and pago:
            # El pago apunta a un comprobante aunque sus líneas no lo digan (registros anteriores).
            ref = pago.get("comprobante_id") if tipo == "principal" else next(
                (c.get("comprobante_id") for c in pago.get("cuotas") or [] if c.get("numero") == it.get("cuota_numero")),
                None)
            if ref and ObjectId.is_valid(str(ref)) and ObjectId(str(ref)) != excluir:
                otro = comprobantes_col.find_one({"_id": ObjectId(str(ref)), "estado": {"$ne": "anulado"},
                                                  "tipo": {"$in": ["boleta", "factura", "recibo"]}},
                                                 {"numero": 1, "estado": 1, "created_at": 1})
        if otro:
            res.append({"member_id": (pago or {}).get("member_id") or it.get("member_id") or "",
                        "periodo": (pago or {}).get("periodo") or "", "numero": otro.get("numero") or "",
                        "comprobante_id": str(otro["_id"]), "borrador": otro.get("estado") == "pre_registrado",
                        "creado": otro.get("created_at")})
    return res


def get_comprobante_by_id(comprobante_id: str) -> dict | None:
    doc = comprobantes_col.find_one({"_id": ObjectId(comprobante_id)})
    if doc:
        doc["_id"] = str(doc["_id"])
    return doc


def get_ultimo_correlativo_info(serie: str, notas_credito: bool = False) -> dict | None:
    """Returns {numero, ambiente} for the highest emitted correlativo in the serie, or None.
    Counts ALL emitted docs regardless of ambiente to avoid number reuse.
    Las notas de crédito llevan su propia numeración: `notas_credito=True` cuenta solo esas."""
    import re as _re
    pattern = f"^{_re.escape(serie)}-\\d+$"
    # Cuenta TODO número usado en la serie (emitido por la plataforma o registrado a mano tras emitirlo en SOL),
    # salvo borradores y anulados: contando solo los de APISPERU se repitió F001-00001 (2026-11-23).
    docs = list(comprobantes_col.find(
        {"$or": [{"sunat_estado": {"$in": ["emitido", "anulado_sunat", "error", "por_verificar", "enviando"]}},
                 {"estado": {"$nin": ["anulado", "pre_registrado"]}}],
         "numero": {"$regex": pattern},
         "tipo": "nota_credito" if notas_credito else {"$ne": "nota_credito"}},
        {"numero": 1, "sunat_ambiente": 1},
    ))
    best_num = -1
    best: dict | None = None
    for doc in docs:
        try:
            n = int(doc["numero"].split("-", 1)[1])
            if n > best_num:
                best_num = n
                best = {
                    "numero":   n,
                    "ambiente": doc.get("sunat_ambiente") or "desconocido",
                }
        except (ValueError, IndexError):
            pass
    return best


def get_ultimo_correlativo_emitido_excepto(numero: str, comprobante_id: str) -> int | None:
    """Último correlativo usado en la serie de `numero` sin contar este comprobante (que ya tiene su número
    reservado al emitir)."""
    serie = (numero or "").split("-", 1)[0]
    pattern = f"^{_re.escape(serie)}-\\d+$"
    mejor = None
    for d in comprobantes_col.find({"$or": [{"sunat_estado": {"$in": ["emitido", "anulado_sunat", "error", "por_verificar",
                                                                       "enviando"]}},
                                            {"estado": {"$nin": ["anulado", "pre_registrado"]}}],
                                    "numero": {"$regex": pattern}, "tipo": {"$ne": "nota_credito"},
                                    "_id": {"$ne": ObjectId(comprobante_id)}}, {"numero": 1}):
        try:
            n = int(d["numero"].split("-", 1)[1])
        except (ValueError, IndexError):
            continue
        mejor = n if mejor is None or n > mejor else mejor
    return mejor


def get_ultimo_correlativo_emitido_nc(serie: str) -> int | None:
    """Último correlativo de nota de crédito emitido por la plataforma en esa serie (BC01, FC01…)."""
    info = get_ultimo_correlativo_info(serie, notas_credito=True)
    return info["numero"] if info else None


_NUMERO_SERIE = _re.compile(r"^([A-Z0-9]{4})-(\d{1,8})$")


def numeracion_por_serie() -> list[dict]:
    """Control de numeración: por serie y clase (comprobantes o notas de crédito), cuántos hay, el primero, el
    último y los números que faltan en medio. Cuenta también los anulados (el número se usó). Las series de la
    plataforma se revisan desde el 1 y no deberían tener huecos; las del portal SOL, desde el primero registrado
    (no se registran todos)."""
    from webapp.sunat_client import es_serie_plataforma
    grupos: dict = {}
    for d in comprobantes_col.find({"estado": {"$ne": "pre_registrado"}, "tipo": {"$in": ["boleta", "factura", "nota_credito"]}},
                                   {"numero": 1, "tipo": 1, "estado": 1, "sunat_estado": 1, "origen_emision": 1,
                                    "sunat_ambiente": 1, "empresa": 1, "destinatario_nombre": 1}):
        m = _NUMERO_SERIE.match((d.get("numero") or "").strip().upper())
        if not m:
            continue
        clase = "nota_credito" if d.get("tipo") == "nota_credito" else d.get("tipo")
        g = grupos.setdefault((m.group(1), clase), {"numeros": {}, "anulados": 0, "manuales": [], "prueba": []})
        if es_serie_plataforma(m.group(1) + "-1") and not d.get("sunat_estado") and d.get("origen_emision") != "plataforma":
            # Registrado a mano con un número de la plataforma: no salió por aquí, no ocupa ese número en SUNAT.
            g["manuales"].append({"numero": d.get("numero"), "estado": d.get("estado"),
                                  "cliente": d.get("empresa") or d.get("destinatario_nombre") or ""})
            continue
        if d.get("sunat_ambiente") in ("beta", "homologacion"):
            g["prueba"].append(d.get("numero"))
        g["numeros"].setdefault(int(m.group(2)), []).append(d)
        g["anulados"] += d.get("estado") == "anulado"
    res = []
    for (serie, clase), g in grupos.items():
        nums = sorted(g["numeros"])
        plataforma = es_serie_plataforma(serie + "-1")
        faltan = []
        if nums:
            desde = 1 if plataforma else nums[0]
            faltan = [n for n in range(desde, nums[-1] + 1) if n not in g["numeros"]]
        repetidos = [n for n, docs in g["numeros"].items() if sum(x.get("estado") != "anulado" for x in docs) > 1]
        res.append({
            "serie": serie, "clase": clase, "origen": "plataforma" if plataforma else "sol",
            "cantidad": len(nums), "anulados": g["anulados"], "primero": nums[0] if nums else None,
            "ultimo": nums[-1] if nums else None, "manuales": g["manuales"], "prueba": g["prueba"],
            "faltan": faltan[:300], "n_faltan": len(faltan), "repetidos": sorted(repetidos),
            "por_verificar": sum(1 for docs in g["numeros"].values() for x in docs
                                 if x.get("sunat_estado") in ("error", "por_verificar")),
        })
    res.sort(key=lambda r: (r["origen"] != "plataforma", r["clase"] == "nota_credito", r["serie"]))
    return res


def _estado_en_correlativo(d: dict) -> tuple[str, str]:
    """(texto, color de badge) del estado de un comprobante en la vista por correlativo."""
    if d.get("sunat_ambiente") in ("beta", "homologacion"):
        return "De prueba (no existe en SUNAT)", "gray"
    if d.get("estado") == "anulado":
        if d.get("sunat_estado") == "anulado_sunat":
            return "Dado de baja en SUNAT", "red"
        motivo = (d.get("anulacion") or {}).get("motivo") or ""
        return "Anulado" + (f" · {catalogos.MOTIVOS_ANULAR_REGISTRO.get(motivo, motivo)}" if motivo else ""), "red"
    notas = ", ".join(n.get("numero") or "" for n in d.get("notas_credito") or [])
    if d.get("anulado_por_nc"):
        return f"Anulado con nota de crédito {notas}".strip(), "red"
    if d.get("sunat_estado") in ("por_verificar", "enviando"):
        return "Por verificar en SUNAT", "amber"
    if d.get("sunat_estado") == "error":
        return "Error al emitir", "amber"
    if notas:
        return f"Vigente · nota de crédito {notas}", "amber"
    return "Vigente", "green"


def correlativo_de_serie(serie: str, clase: str) -> dict | None:
    """Todos los números de una serie, en orden, con lo registrado en cada uno y los que faltan. Mismas reglas que
    `numeracion_por_serie`: en las series de la plataforma se revisa desde el 1 y lo registrado a mano con ese número
    va aparte; en las del portal SOL, desde el primero registrado."""
    from webapp.sunat_client import es_serie_plataforma
    serie = (serie or "").strip().upper()
    if not _re.fullmatch(r"[A-Z0-9]{4}", serie) or clase not in ("boleta", "factura", "nota_credito"):
        return None
    plataforma = es_serie_plataforma(serie + "-1")
    q = {"numero": {"$regex": f"^{serie}-\\d+$", "$options": "i"}, "estado": {"$ne": "pre_registrado"},
         "tipo": "nota_credito" if clase == "nota_credito" else clase}
    por_numero: dict = {}
    manuales = []
    for d in comprobantes_col.find(q, {"xml_raw": 0, "sunat_xml": 0}):
        m = _NUMERO_SERIE.match((d.get("numero") or "").strip().upper())
        if not m:
            continue
        texto, color = _estado_en_correlativo(d)
        fila = {"id": str(d["_id"]), "numero": d.get("numero"), "fecha": d.get("fecha_emision") or "",
                "cliente": d.get("empresa") or d.get("destinatario_nombre") or "", "monto": d.get("monto_total") or 0,
                "estado": texto, "color": color, "origen": d.get("origen_emision") or "",
                "ref": d.get("doc_ref_numero") or ""}
        if plataforma and not d.get("sunat_estado") and d.get("origen_emision") != "plataforma":
            manuales.append(fila)
            continue
        por_numero.setdefault(int(m.group(2)), []).append(fila)
    filas = []
    if por_numero:
        nums = sorted(por_numero)
        for n in range(1 if plataforma else nums[0], nums[-1] + 1):
            docs = por_numero.get(n)
            if not docs:
                filas.append({"n": n, "numero": f"{serie}-{n:05d}" if plataforma else f"{serie}-{n}", "falta": True})
                continue
            vigentes = sum(1 for x in docs if x["color"] != "red" and x["color"] != "gray")
            for x in docs:
                filas.append({**x, "n": n, "repetido": vigentes > 1 and x["color"] not in ("red", "gray")})
    resumen = {"vigentes": sum(1 for f in filas if not f.get("falta") and f["color"] in ("green", "amber")),
               "anulados": sum(1 for f in filas if not f.get("falta") and f["color"] == "red"),
               "faltan": sum(1 for f in filas if f.get("falta")),
               "repetidos": len({f["n"] for f in filas if f.get("repetido")})}
    return {"serie": serie, "clase": clase, "origen": "plataforma" if plataforma else "sol",
            "filas": filas, "manuales": sorted(manuales, key=lambda f: f["numero"] or ""), "resumen": resumen}


def registro_ventas(desde: str, hasta: str) -> list[dict]:
    """Registro de ventas para el contador: comprobantes y notas de crédito emitidos entre dos fechas
    (YYYY-MM-DD, inclusive), con la base, el IGV y el total de `tributos.resumen` (R14). Las notas restan."""
    q = {"estado": {"$ne": "pre_registrado"}, "tipo": {"$in": ["boleta", "factura", "nota_credito"]},
         "fecha_emision": {"$gte": desde, "$lte": hasta}}
    filas = []
    socios_cache: dict = {}
    for c in comprobantes_col.find(q).sort([("fecha_emision", 1), ("numero", 1)]):
        imp = tributos.resumen(c)
        signo = -1 if c.get("tipo") == "nota_credito" else 1
        doc_cli = (c.get("ruc_empresa") or "").strip()
        nombre = c.get("empresa") or c.get("destinatario_nombre") or ""
        if not doc_cli:
            doc_cli = (c.get("destinatario_dni") or "").strip()
        if (not doc_cli or not nombre) and c.get("socios"):
            mid = c["socios"][0] if isinstance(c["socios"][0], str) else c["socios"][0].get("member_id")
            if mid not in socios_cache:
                socios_cache[mid] = members_col.find_one({"member_id": mid}, {"dni": 1, "apellidos": 1, "nombres": 1}) or {}
            m = socios_cache[mid]
            doc_cli = doc_cli or (m.get("dni") or "")
            nombre = nombre or f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip()
        tipo_doc_cli = "6" if len(doc_cli) == 11 else ("1" if len(doc_cli) == 8 else "")
        serie, _, num = (c.get("numero") or "").partition("-")
        if c.get("estado") == "anulado":
            estado = "Dado de baja en SUNAT" if c.get("sunat_estado") == "anulado_sunat" else "Anulado"
        elif c.get("anulado_por_nc"):
            estado = "Anulado con nota de crédito"
        else:
            estado = "Vigente"
        vale = 0 if c.get("estado") == "anulado" else signo
        filas.append({
            "id": str(c["_id"]), "numero_completo": c.get("numero") or "", "clase": c["tipo"],
            "origen_clave": c.get("origen_emision") or "",
            "fecha_emision": c.get("fecha_emision", ""),
            "tipo_cp": {"factura": "01", "boleta": "03", "nota_credito": "07"}[c["tipo"]],
            "tipo": {"factura": "Factura", "boleta": "Boleta", "nota_credito": "Nota de crédito"}[c["tipo"]],
            "serie": serie, "numero": num,
            "tipo_doc_cliente": tipo_doc_cli, "doc_cliente": doc_cli, "cliente": nombre,
            "gravadas": round(vale * float(imp.get("gravadas") or 0), 2),
            "igv": round(vale * float(imp.get("igv") or 0), 2),
            "exoneradas": round(vale * float(imp.get("exoneradas") or 0), 2),
            "inafectas": round(vale * float(imp.get("inafectas") or 0), 2),
            "total": round(vale * float(c.get("monto_total") or 0), 2),
            "estado": estado,
            "origen": catalogos.ORIGENES_EMISION.get(c.get("origen_emision") or "", ("", ""))[0],
            "referencia": c.get("doc_ref_numero", "") if c.get("tipo") == "nota_credito" else "",
            "fecha_pago": c.get("fecha_pago", ""),
            # Las líneas no suman el total (registros antiguos): el desglose de impuestos está incompleto.
            "descuadre": round(float(imp.get("descuadre") or 0), 2) if c.get("estado") != "anulado" else 0,
            "observacion": (f"Las líneas no suman el total (faltan S/ {float(imp.get('descuadre') or 0):,.2f} por desglosar)"
                            if c.get("estado") != "anulado" and abs(float(imp.get("descuadre") or 0)) >= 0.01 else ""),
        })
    return filas


def reservar_emision(comprobante_id: str) -> bool:
    """Un solo envío a SUNAT a la vez por comprobante (doble clic, dos personas). Caduca a los 3 minutos."""
    ahora = datetime.now(timezone.utc)
    r = comprobantes_col.update_one(
        {"_id": ObjectId(comprobante_id), "sunat_estado": {"$nin": ["emitido", "anulado_sunat"]},
         "$or": [{"emitiendo_at": {"$exists": False}}, {"emitiendo_at": None},
                 {"emitiendo_at": {"$lt": datetime.fromtimestamp(ahora.timestamp() - 180, timezone.utc)}}]},
        {"$set": {"emitiendo_at": ahora}})
    return bool(r.modified_count)


def empresa_de_comprobante(comp: dict) -> dict | None:
    """Receptor de una factura: su empresa (FK) o, si no está en Empresas, los datos del propio comprobante."""
    eid = comp.get("empresa_id") or ""
    if eid and ObjectId.is_valid(eid):
        doc = companies_col.find_one({"_id": ObjectId(eid)})
        if doc:       # si su ficha no tiene RUC, vale el que se escribió en el comprobante
            return doc if doc.get("ruc") else {**doc, "ruc": comp.get("ruc_empresa") or ""}
    if comp.get("ruc_empresa") and comp.get("empresa"):
        return {"ruc": comp["ruc_empresa"], "razon_social": comp["empresa"]}
    return None


def update_sunat_estado(
    comprobante_id: str,
    estado: str,
    xml: str = "",
    hash_: str = "",
    cdr_code: str = "",
    cdr_desc: str = "",
    accepted: bool = False,
    error: str = "",
    ambiente: str | None = None,
) -> None:
    """Persiste el resultado de la emisión SUNAT en el comprobante."""
    update: dict = {
        "sunat_estado":     estado,
        "sunat_xml":        xml,
        "sunat_hash":       hash_,
        "sunat_cdr_code":   cdr_code,
        "sunat_cdr_desc":   cdr_desc,
        "sunat_accepted":   accepted,
        "sunat_error":      error,
        "sunat_emitido_at": datetime.now(timezone.utc) if estado == "emitido" else None,
    }
    if ambiente:
        update["sunat_ambiente"] = ambiente
    comprobantes_col.update_one({"_id": ObjectId(comprobante_id)}, {"$set": update})


def get_comprobante_email_info(comp_id: str) -> dict | None:
    """Datos para el correo de un comprobante y su ventana de envío (pedido del usuario, 2026-12-23: «no se ve
    en ningún lugar cuál es el asociado al que le están pagando su cuota»):

    - `socios_info`: cada asociado del comprobante con su nombre para el correo (`variables_correo.trato_de`),
      su correo y lo que el comprobante le cobra (concepto, período por FK al pago, monto).
    - Empresa por FK (`empresa_id`) y, si no, por nombre o razón social; su correo es `contacto_email`.
    - Destinatarios sugeridos: los asociados en «Para» y, si paga una empresa registrada, su correo en copia.
      Si ningún asociado tiene correo, va la empresa en «Para»."""
    import re as _re2
    from webapp import variables_correo
    try:
        comp = comprobantes_col.find_one({"_id": ObjectId(comp_id)})
    except Exception:
        return None
    if not comp:
        return None

    items = comp.get("items") or []
    mids = list(dict.fromkeys([*(comp.get("socios") or []), *[it.get("member_id") for it in items if it.get("member_id")]]))
    fichas = {m["member_id"]: m for m in members_col.find(
        {"member_id": {"$in": mids}},
        {"member_id": 1, "nombres": 1, "apellidos": 1, "titulo": 1, "celular": 1, "dni": 1, "emails": 1})}
    pids = [ObjectId(str(it["payment_id"])) for it in items if ObjectId.is_valid(str(it.get("payment_id") or ""))]
    periodos = {str(p["_id"]): str(p.get("periodo") or "") for p in payments_col.find({"_id": {"$in": pids}}, {"periodo": 1})}
    # Un admitido que paga antes de su alta aún no tiene pago: el período de su cuota lo dice el producto (FK)
    prods = {str(p["_id"]): str(p.get("periodo") or "") for p in productos_col.find(
        {"_id": {"$in": [ObjectId(str(it["producto_id"])) for it in items if ObjectId.is_valid(str(it.get("producto_id") or ""))]}},
        {"periodo": 1})}
    cache_tipo: dict = {}

    def _conceptos(clave: str, valor: str) -> list[dict]:
        res = []
        for it in items:
            if str(it.get(clave) or "") != valor or (clave == "postulante_id" and it.get("member_id")):
                continue
            clase = concepto_de_ingreso(it, cache_tipo)
            per = periodos.get(str(it.get("payment_id") or "")) or (
                prods.get(str(it.get("producto_id") or ""), "") if clase == "anual" else "")
            nombre = str(it.get("producto_nombre") or comp.get("producto_nombre") or "Cuota")
            if it.get("tipo_pago") == "cuota" and it.get("cuota_numero"):
                nombre += f" (cuota {it['cuota_numero']})"
            res.append({"concepto": nombre, "periodo": per, "monto": float(it.get("monto") or 0),
                        "es_ingreso": clase == "ingreso"})
        return res

    socios_info = []
    for mid in mids:
        m = fichas.get(mid)
        if not m:
            continue
        email_principal = correo_principal(m)
        conceptos = _conceptos("member_id", mid)
        socios_info.append({
            "member_id": mid,
            "nombre": f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip(),
            **variables_correo.trato_de(m),
            "email": email_principal or "",
            "celular": m.get("celular") or "",
            "dni": m.get("dni") or "",
            "conceptos": conceptos,
            "periodos": sorted({c["periodo"] for c in conceptos if c["periodo"]}),
            "paga_ingreso": any(c["es_ingreso"] for c in conceptos),
        })
    # Quien pagó su ingreso y aún no es socio: su nombre y su correo salen de su postulación (FK de la línea)
    for pid, p in postulantes_de_lineas([comp]).items():
        conceptos = _conceptos("postulante_id", pid)
        socios_info.append({
            "member_id": "", "postulante_id": pid,
            "nombre": f"{p['apellido']} {p['nombre']}".strip(),
            **variables_correo.trato_de({"nombres": p["nombre"], "apellidos": p["apellido"], "titulo": p["titulo"]}),
            "email": p["email"], "celular": "", "dni": "", "conceptos": conceptos,
            "periodos": sorted({c["periodo"] for c in conceptos if c["periodo"]}),
            "paga_ingreso": any(c["es_ingreso"] for c in conceptos),
        })

    empresa = comp.get("empresa") or ""
    empresa_email = ""
    empresa_contacto = ""
    emp = empresa_de(empresa_id=comp.get("empresa_id") or "", ruc=comp.get("ruc_empresa") or "",
                     campos={"contacto_email": 1, "contacto_nombre": 1})
    if emp:
        empresa_email    = (emp.get("contacto_email") or "").strip()
        empresa_contacto = emp.get("contacto_nombre") or ""

    para = [s_["email"] for s_ in socios_info if s_["email"]]
    cc = []
    if empresa and empresa_email:
        if para:
            cc = [empresa_email]
        else:
            para = [empresa_email]
    para = list(dict.fromkeys(para))
    from webapp import asistentes
    cc = asistentes.sumar_copias(para, cc) or []      # la asistente de cada socio que lo pidió: se ve y se puede quitar
    if para and socios_info and socios_info[0]["email"] in para:
        para_label = socios_info[0]["nombre_completo"] + (f" y {len(para) - 1} más" if len(para) > 1 else "")
    else:
        para_label = (f"{empresa_contacto} ({empresa})" if empresa_contacto else empresa) if para else ""

    return {
        "_id":              str(comp["_id"]),
        "numero":           comp.get("numero") or "",
        "tipo":             comp.get("tipo") or "boleta",
        "fecha_emision":    comp.get("fecha_emision") or "",
        "empresa":          empresa,
        "empresa_email":    empresa_email,
        "empresa_contacto": empresa_contacto,
        "has_xml":          bool(comp.get("xml_raw") or comp.get("sunat_xml")),
        "monto_total":      comp.get("monto_total") or 0,
        "tributos":         tributos.resumen(comp),
        "items":            items,
        "concepto":         comp.get("concepto") or comp.get("producto_nombre") or "",
        "socios_info":      socios_info,
        "para_sugeridos":   para,
        "cc_sugeridos":     cc,
        "para_sugerido":    para[0] if para else "",
        "para_label":       para_label,
    }


# Cambiar este valor cuando cambie la lógica de sync_comprobante_to_payments: al arrancar se resincronizan
# una vez todos los comprobantes ligados. Lo nuevo ya se sincroniza al crear, editar o importar, así que no
# hace falta reescribir los pagos cada día (eso tardaba ~50 s y deshacía en silencio correcciones de Cobranzas).
VERSION_SYNC_COMPROBANTES = "2026-12-22"


def backfill_resync_comprobantes_with_payment_id() -> dict:
    """
    Startup migration: re-syncs all non-anulado comprobantes whose items already have
    payment_id set (string). Applies current sync logic to existing data: empresa
    propagation/clearing, medio_pago propagation, fraccionamiento→pagado when full
    annual boleta is linked. Safe to run on every startup — idempotent.
    """
    synced = 0
    cursor = comprobantes_col.find(
        {"estado": {"$nin": ["anulado", "pre_registrado"]},   # un borrador no marca pagos
         "items": {"$elemMatch": {"payment_id": {"$exists": True, "$nin": [None, ""]}}}}
    )
    for comp in cursor:
        items = list(comp.get("items") or [])
        if not items:
            continue
        comp_id    = str(comp["_id"])
        medio_pago = comp.get("medio_pago") or ""
        sync_comprobante_to_payments(
            items          = items,
            numero         = comp.get("numero", ""),
            tipo           = comp.get("tipo", "boleta"),
            fecha_emision  = comp.get("fecha_emision", ""),
            empresa        = comp.get("empresa", ""),
            comprobante_id = comp_id,
            medio_pago     = medio_pago,
            fecha_pago     = comp.get("fecha_pago", ""),
        )
        synced += 1
    return {"resynced_comprobantes": synced}


def backfill_payments_fecha_pago() -> int:
    """
    Startup migration: for payments that are pagado/exonerado/no_aplica, have a
    comprobante_id linked, but no fecha_pago — fill fecha_pago from the comprobante's
    fecha_emision. Idempotent — skips payments that already have fecha_pago.
    """
    filled = 0
    cursor = payments_col.find({
        "estado":        {"$in": list(_ESTADOS_NO_MODIFICAR)},
        "comprobante_id": {"$exists": True, "$nin": [None, ""]},
        "fecha_pago":    {"$in": [None, ""]},
    })
    for pay in cursor:
        comp_id = pay.get("comprobante_id")
        if not comp_id:
            continue
        try:
            comp = comprobantes_col.find_one({"_id": ObjectId(comp_id)}, {"fecha_emision": 1})
        except Exception:
            continue
        if not comp or not comp.get("fecha_emision"):
            continue
        payments_col.update_one(
            {"_id": pay["_id"]},
            {"$set": {"fecha_pago": comp["fecha_emision"]}},
        )
        filled += 1
    return filled


def complete_pre_comprobante(comp_id: str, numero: str, tipo: str,
                              fecha_emision: str, monto_total: float = None,
                              ruc: str = None, tributos_xml: dict | None = None,
                              items: list | None = None) -> dict:
    """Completa un borrador con los datos reales del XML o del número que dio el portal SOL: queda de origen SOL
    (lo que emite la plataforma se completa al emitir, en `sunat_emitir`)."""
    update: dict = {
        "numero":       numero,
        "tipo":         tipo,
        "fecha_emision": fecha_emision,
        "estado":       "emitido",
        "origen_emision": "sol",
    }
    if monto_total is not None:
        update["monto_total"] = monto_total
    if ruc is not None:
        update["ruc_empresa"] = ruc
    if tributos_xml:
        update["tributos"] = tributos_xml
    if items:
        update["items"] = items
    comprobantes_col.update_one({"_id": ObjectId(comp_id)}, {"$set": update})
    doc = comprobantes_col.find_one({"_id": ObjectId(comp_id)})
    if doc:
        doc["_id"] = str(doc["_id"])
    return doc or {}


def get_comprobantes_por_empresa(empresa_id: str) -> list:
    """Comprobantes emitidos a una empresa: por la FK `empresa_id` o por su RUC (nada por nombre)."""
    company = empresa_de(empresa_id=empresa_id, campos={"ruc": 1})
    if not company:
        return []
    llaves: list = [{"empresa_id": str(company["_id"])}]
    if company.get("ruc"):
        llaves.append({"ruc_empresa": company["ruc"]})
    docs = list(comprobantes_col.find({"estado": {"$ne": "anulado"}, "$or": llaves}).sort("fecha_emision", -1))

    # Enrich socios
    all_ids = {mid for d in docs for mid in (d.get("socios") or [])}
    members_map: dict = {}
    if all_ids:
        members_map = {
            m["member_id"]: f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip()
            for m in members_col.find(
                {"member_id": {"$in": list(all_ids)}},
                {"member_id": 1, "apellidos": 1, "nombres": 1},
            )
        }
    result = []
    for d in _clean(docs):
        d["socios_info"] = [
            {"member_id": mid, "nombre": members_map.get(mid, mid)}
            for mid in (d.get("socios") or [])
        ]
        if forma_pago.es_credito(d):   # al crédito: estado y vencimiento salen de sus cuotas
            cuotas = forma_pago.cuotas_de(d)
            d["es_credito"] = True
            d["estado_credito"] = forma_pago.estado(d, _date.today().isoformat())
            d["fecha_vencimiento"] = max((c.get("fecha_venc") or "" for c in cuotas), default="") or d.get("fecha_vencimiento") or ""
        result.append(d)
    return result


def get_productos_list() -> list:
    return list(productos_col.find({"activo": True}, {"nombre": 1, "tipo": 1, "precio": 1, "periodo": 1, "codigo_sunat": 1, "tipo_afectacion": 1}).sort("nombre", 1))


# ── Ingresos (flujo de caja) ───────────────────────────────────────────────────

def get_ingresos(fecha_desde: str = "", fecha_hasta: str = "",
                 periodo: str = "", empresa: str = "", medio: str = "",
                 tipo_fecha: str = "pago",
                 page: int = 1, per_page: int = 100) -> tuple:
    """
    Devuelve (page_docs, total, stats).
    Muestra registros de cobranza con fecha_pago registrada, ordenados por fecha.
    tipo_fecha='pago'    → todos los que tienen fecha_pago
    tipo_fecha='emision' → solo los que además tienen num_comprobante emitido
    """
    result = []
    member_cache: dict = {}
    nombres_socios = _NombresSocios()

    def _nombre(mid: str) -> str:
        if mid not in member_cache:
            m = nombres_socios.get(mid)
            member_cache[mid] = (
                f"{m.get('nombres','') if m else ''} {m.get('apellidos','') if m else ''}".strip() or "?"
            )
        return member_cache[mid]

    def _ok_fecha(fecha: str) -> bool:
        if not fecha:
            return False
        if fecha_desde and fecha < fecha_desde:
            return False
        if fecha_hasta and fecha > fecha_hasta:
            return False
        return True

    pmt_q: dict = {}
    if periodo:
        pmt_q["periodo"] = periodo
    if empresa:
        pmt_q.update(_build_empresa_filter(empresa))
    for pmt in payments_col.find(pmt_q):
        mid      = pmt.get("member_id", "")
        per      = pmt.get("periodo", "")
        emp      = pmt.get("empresa_pagadora") or ""
        pid      = str(pmt["_id"])
        cuotas   = pmt.get("cuotas", [])
        parciales= pmt.get("pagos_parciales", [])
        medio_p  = pmt.get("medio_pago", "") or ""

        # 1. Pago completo (sin cuotas ni parciales)
        if not cuotas and not parciales:
            fecha   = pmt.get("fecha_pago") or ""
            num_cmp = pmt.get("num_comprobante", "") or ""
            if tipo_fecha == "emision" and not num_cmp:
                pass  # modo emisión: solo los que tienen comprobante emitido
            elif _ok_fecha(fecha) and (not medio or medio_p == medio):
                result.append({
                    "_id": pid,
                    "tipo_entrada": "pago",
                    "fecha": fecha,
                    "member_id": mid,
                    "nombre": _nombre(mid),
                    "periodo": per,
                    "concepto": "Pago completo",
                    "monto": pmt.get("monto"),
                    "empresa": emp,
                    "medio_pago": medio_p,
                    "num_comprobante": num_cmp,
                    "tipo_comprobante": pmt.get("tipo_comprobante", ""),
                    "link_constancia": pmt.get("link_constancia", ""),
                })

        # 2. Cuotas de fraccionamiento pagadas
        for c in cuotas:
            if c.get("estado") != "pagado":
                continue
            fecha   = c.get("fecha_pago") or ""
            medio_c = c.get("medio_pago") or medio_p
            num_cmp = c.get("num_comprobante", "") or ""
            if tipo_fecha == "emision" and not num_cmp:
                continue
            if _ok_fecha(fecha) and (not medio or medio_c == medio):
                result.append({
                    "_id": f"{pid}_c{c.get('numero', 0)}",
                    "tipo_entrada": "cuota",
                    "fecha": fecha,
                    "member_id": mid,
                    "nombre": _nombre(mid),
                    "periodo": per,
                    "concepto": f"Fraccionamiento — cuota {c.get('numero', '')}",
                    "monto": c.get("monto"),
                    "empresa": emp,
                    "medio_pago": medio_c,
                    "num_comprobante": num_cmp,
                    "tipo_comprobante": c.get("tipo_comprobante", ""),
                    "link_constancia": c.get("link_constancia", ""),
                })

        # 3. Pagos parciales
        for pp in parciales:
            fecha    = pp.get("fecha_pago") or ""
            medio_pp = pp.get("medio_pago") or medio_p
            num_cmp  = pp.get("num_comprobante", "") or ""
            if tipo_fecha == "emision" and not num_cmp:
                continue
            if _ok_fecha(fecha) and (not medio or medio_pp == medio):
                result.append({
                    "_id": f"{pid}_p{pp.get('numero', 0)}",
                    "tipo_entrada": "parcial",
                    "fecha": fecha,
                    "member_id": mid,
                    "nombre": _nombre(mid),
                    "periodo": per,
                    "concepto": f"Pago parcial {pp.get('numero', '')}",
                    "monto": pp.get("monto"),
                    "empresa": emp,
                    "medio_pago": medio_pp,
                    "num_comprobante": num_cmp,
                    "tipo_comprobante": pp.get("tipo_comprobante", ""),
                    "link_constancia": pp.get("link_constancia", ""),
                })

    # 4. Eventos cobrados. No tienen período de cuota: al filtrar por período no entran.
    if not periodo:
        ordenes_evento = list(_db.web_ordenes.find({"tipo": "evento", "estado": "confirmada", "monto": {"$gt": 0}}))
        ids_comp = [ObjectId(o["comprobante_id"]) for o in ordenes_evento
                    if o.get("comprobante_id") and ObjectId.is_valid(o["comprobante_id"])]
        comps_evento = {str(c["_id"]): c for c in comprobantes_col.find(
            {"_id": {"$in": ids_comp}, "estado": {"$ne": "anulado"}}, {"numero": 1, "tipo": 1})}
        for o in ordenes_evento:
            fact = o.get("facturacion") or {}
            emp = fact.get("razon_social", "") if fact.get("tipo") == "factura" else ""
            comp = comps_evento.get(o.get("comprobante_id") or "", {})
            num_cmp = comp.get("numero") or ""
            if (empresa and empresa.lower() not in emp.lower()) or (tipo_fecha == "emision" and not num_cmp):
                continue
            if _ok_fecha(o.get("fecha_pago") or "") and (not medio or o.get("medio_pago") == medio):
                result.append({
                    "_id": f"evento_{o['_id']}", "tipo_entrada": "evento", "fecha": o["fecha_pago"],
                    "member_id": o.get("member_id") or "", "nombre": o.get("nombre", ""), "periodo": "",
                    "concepto": f"Evento — {o.get('descripcion', '')}", "monto": o.get("monto_pagado") or o["monto"],
                    "empresa": emp, "medio_pago": o.get("medio_pago", ""),
                    "num_comprobante": num_cmp, "tipo_comprobante": comp.get("tipo", "") if num_cmp else "",
                    "link_constancia": "",
                })

    result.sort(key=lambda x: x.get("fecha", ""), reverse=True)
    total = len(result)
    con_monto  = [r for r in result if r.get("monto")]
    sin_monto  = total - len(con_monto)
    stats = {
        "monto_total":  sum(r["monto"] for r in con_monto),
        "con_monto":    len(con_monto),
        "sin_monto":    sin_monto,
    }
    start = (page - 1) * per_page
    return result[start:start + per_page], total, stats


# ── Factura crédito: edición de campos ────────────────────────────────────────


def get_pendientes_stats() -> dict:
    docs = list(pendientes_col.find({}))
    return {
        "total":     sum(1 for d in docs if d.get("estado") != "resuelto"),
        "alta":      sum(1 for d in docs if d.get("prioridad") == "alta" and d.get("estado") != "resuelto"),
        "en_proceso": sum(1 for d in docs if d.get("estado") == "en_proceso"),
        "resueltos": sum(1 for d in docs if d.get("estado") == "resuelto"),
    }


# ── Envíos programados ─────────────────────────────────────────────────────────

programados_col = _db.comunicaciones_programadas


def create_envio_programado(asunto: str, cuerpo: str, filtros: dict,
                             destinatarios: list, fecha_envio: str,
                             disclaimer: bool = True,
                             imagenes_inline: list | None = None) -> str:
    """
    fecha_envio: ISO 8601 string en UTC, ej. "2026-09-18T14:00:00"
    destinatarios: lista de dicts con {member_id, nombre, email, ...}
    imagenes_inline: [{id, filename, data_b64, mime}] — imágenes embebidas como CID
    """
    doc = {
        "asunto":          asunto.strip(),
        "cuerpo":          cuerpo.strip(),
        "filtros":         filtros,
        "destinatarios":   destinatarios,
        "fecha_envio":     fecha_envio,
        "disclaimer":      disclaimer,
        "imagenes_inline": imagenes_inline or [],
        "estado":          "pendiente",
        "resultado":       None,
        "created_at":      datetime.now(timezone.utc),
    }
    return str(programados_col.insert_one(doc).inserted_id)


def get_envios_programados_pendientes() -> list:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    docs = list(programados_col.find({
        "estado":     "pendiente",
        "fecha_envio": {"$lte": now_iso},
    }).sort("fecha_envio", 1))
    return _clean(docs)


def update_envio_programado_estado(envio_id: str, estado: str,
                                    resultado: dict | None = None) -> None:
    update: dict = {"estado": estado}
    if resultado is not None:
        update["resultado"] = resultado
    programados_col.update_one({"_id": ObjectId(envio_id)}, {"$set": update})


def cancel_envio_programado(envio_id: str) -> None:
    programados_col.update_one(
        {"_id": ObjectId(envio_id), "estado": "pendiente"},
        {"$set": {"estado": "cancelado"}},
    )


def get_envios_programados(limit: int = 30) -> list:
    docs = list(programados_col.find({}).sort("fecha_envio", -1).limit(limit))
    for d in docs:
        d["_id"] = str(d["_id"])
        d.setdefault("destinatarios_count", len(d.get("destinatarios", [])))
        d.pop("destinatarios", None)  # don't serialize the full list
    return docs


# ── Público (Prospectos) ──────────────────────────────────────────────────────

def get_publico_stats() -> dict:
    """Contadores de Público en una sola consulta (antes eran siete, de ~0,2 s cada una)."""
    def _si(cond):
        return {"$sum": {"$cond": [cond, 1, 0]}}
    filas = list(publico_col.aggregate([{"$group": {
        "_id": None,
        "total":       {"$sum": 1},
        "nuevos":      _si({"$eq": ["$estado", "nuevo"]}),
        "interesados": _si({"$eq": ["$estado", "interesado"]}),
        "postulantes": _si({"$eq": ["$estado", "postulante"]}),
        "convertidos": _si({"$eq": ["$estado", "convertido"]}),
        # = {"zoom_eventos": {"$exists": True, "$ne": []}}
        "desde_zoom":  _si({"$and": [{"$ne": [{"$type": "$zoom_eventos"}, "missing"]},
                                     {"$ne": ["$zoom_eventos", []]}]}),
        # = {"es_socio": {"$ne": True}, "estado": {"$ne": "inactivo"}}
        "no_socios":   _si({"$and": [{"$ne": ["$es_socio", True]}, {"$ne": ["$estado", "inactivo"]}]}),
    }}]))
    fila = filas[0] if filas else {}
    return {k: fila.get(k, 0) for k in ("total", "nuevos", "interesados", "postulantes",
                                         "convertidos", "desde_zoom", "no_socios")}


def get_all_tags() -> list:
    """Todos los tags distintos en publico con frecuencia de uso, ordenados desc."""
    pipeline = [
        {"$unwind": "$tags"},
        {"$match": {"tags": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$tags", "count": {"$sum": 1}}},
        {"$sort": {"count": -1, "_id": 1}},
    ]
    return [{"tag": d["_id"], "count": d["count"]} for d in publico_col.aggregate(pipeline)]


# ── Segmentación comercial de Público ──────────────────────────────────────────
# Interés según lo que la persona hizo con IPIDET (eventos y su etapa). Es una regla del sistema,
# se calcula al consultar: no hay que mantener campos aparte.
#   caliente: postulante, o asistió a 2 o más eventos, o asistió a uno en los últimos 90 días
#   tibio:    se inscribió a algún evento o está «interesado»
#   frío:     el resto
INTERES_PUBLICO = {"caliente": ("Caliente", "red"), "tibio": ("Tibio", "amber"), "frio": ("Frío", "blue")}
_DIAS_RECIENTE = 90


def _desde_dias(dias: int) -> str:
    return (datetime.now(timezone.utc) - _timedelta(days=dias)).strftime("%Y-%m-%d")


def _q_asistencias_min(n: int) -> dict:
    return {"$expr": {"$gte": [{"$size": {"$filter": {"input": {"$ifNull": ["$zoom_eventos", []]}, "as": "z",
                                                      "cond": {"$eq": ["$$z.asistio", True]}}}}, n]}}


def _q_interes(nivel: str) -> dict:
    caliente = [{"estado": "postulante"}, _q_asistencias_min(2),
                {"zoom_eventos": {"$elemMatch": {"asistio": True, "evento_fecha": {"$gte": _desde_dias(_DIAS_RECIENTE)}}}}]
    tibio = [{"zoom_eventos.0": {"$exists": True}}, {"estado": "interesado"}]
    if nivel == "caliente":
        return {"$or": caliente}
    if nivel == "tibio":
        return {"$and": [{"$nor": caliente}, {"$or": tibio}]}
    if nivel == "frio":
        return {"$nor": caliente + tibio}
    return {}


def interes_prospecto(d: dict) -> dict:
    """Lo mismo que _q_interes, para una ficha ya leída: {nivel, etiqueta, color, inscritos, asistidos, ultimo}."""
    ev = d.get("zoom_eventos") or []
    asistidos = [z for z in ev if z.get("asistio")]
    ultimo = max((z.get("evento_fecha") or "" for z in ev), default="")
    reciente = any((z.get("evento_fecha") or "") >= _desde_dias(_DIAS_RECIENTE) for z in asistidos)
    if d.get("estado") == "postulante" or len(asistidos) >= 2 or reciente:
        nivel = "caliente"
    elif ev or d.get("estado") == "interesado":
        nivel = "tibio"
    else:
        nivel = "frio"
    etiqueta, color = INTERES_PUBLICO[nivel]
    return {"nivel": nivel, "etiqueta": etiqueta, "color": color, "inscritos": len(ev),
            "asistidos": len(asistidos), "ultimo": ultimo}


def _build_prospectos_query(search: str = "", estado: str = "", ciudad: str = "",
                             titulo: str = "", empresa: str = "", fuente: str = "",
                             tags: list = None, es_socio: str = "",
                             zoom_evento_ids: list = None, zoom_asistio: str = "",
                             asistencias_min: int = 0, actividad: str = "", interes: str = "",
                             nuevos_evento: str = "") -> dict:
    """Helper interno — construye la query de prospectos con todos los filtros.

    asistencias_min: asistió al menos a N eventos. actividad: "30"/"90"/"180" = tuvo un evento en esos
    días; "sin_180" = ninguno en 180 días. interes: caliente / tibio / frio (INTERES_PUBLICO)."""
    # Una ficha repetida ya unida a otra no se lista ni recibe envíos: la persona está en la buena
    query: dict = {"misma_persona_que": {"$exists": False}}
    extra: list[dict] = []
    if asistencias_min and int(asistencias_min) > 0:
        extra.append(_q_asistencias_min(int(asistencias_min)))
    if actividad in ("30", "90", "180"):
        extra.append({"zoom_eventos.evento_fecha": {"$gte": _desde_dias(int(actividad))}})
    elif actividad == "sin_180":
        extra.append({"zoom_eventos.evento_fecha": {"$not": {"$gte": _desde_dias(180)}}})
    if interes in INTERES_PUBLICO:
        extra.append(_q_interes(interes))
    if nuevos_evento:
        # Quienes llegaron a la base por primera vez con ese evento
        extra.append({"email": {"$in": sorted(nuevos_por_evento().get(nuevos_evento, {}).get("emails_nuevos", set()))}})
    if extra:
        query["$and"] = extra
    if estado:
        query["estado"] = estado
    if ciudad:
        query["ciudad"] = {"$regex": _re.escape(ciudad), "$options": "i"}
    if titulo:
        query["titulo"] = titulo
    if empresa:
        query["empresa"] = {"$regex": _re.escape(empresa), "$options": "i"}
    if fuente:
        query["fuente"] = fuente
    if tags:
        query["tags"] = {"$in": tags}
    if es_socio == "false":
        query["es_socio"] = {"$ne": True}
    elif es_socio == "true":
        query["es_socio"] = True
    ids = zoom_evento_ids or []
    # "inscrito" y "" son equivalentes: cualquier relación con el evento (inscrito con o sin asistencia)
    _asistio = zoom_asistio if zoom_asistio not in ("", "inscrito") else None
    if ids and zoom_asistio == "excluir":
        # Excluir a quien aparezca en alguno de estos eventos
        query["zoom_eventos.evento_id"] = {"$nin": ids}
    elif ids and _asistio == "true":
        query["zoom_eventos"] = {"$elemMatch": {"evento_id": {"$in": ids}, "asistio": True}}
    elif ids and _asistio == "false":
        # Inscrito pero NO asistió a ninguno de los eventos seleccionados
        query["zoom_eventos"] = {"$elemMatch": {"evento_id": {"$in": ids}, "asistio": {"$ne": True}}}
    elif ids:
        # Inscrito (con o sin asistencia) — usa $elemMatch para consistencia
        query["zoom_eventos"] = {"$elemMatch": {"evento_id": {"$in": ids}}}
    elif zoom_asistio == "excluir":
        query["zoom_eventos"] = {"$not": {"$elemMatch": {}}}
    elif zoom_asistio == "true":
        query["zoom_eventos"] = {"$elemMatch": {"asistio": True}}
    elif zoom_asistio == "false":
        query["zoom_eventos"] = {"$elemMatch": {"asistio": {"$ne": True}}}
    elif zoom_asistio == "tiene":
        query["zoom_eventos.0"] = {"$exists": True}
    if search:
        rx = {"$regex": _re.escape(search), "$options": "i"}
        query["$or"] = [{"nombre": rx}, {"apellido": rx}, {"email": rx},
                        {"empresa": rx}, {"celular": rx}]
    return query


# ── Nuevos inscritos por evento ───────────────────────────────────────────────
# Nuevo = no es socio y la base no sabía de esa persona (ni en Público, ni inscrita a un evento anterior,
# ni escribió a la cola de correos) hasta un día antes de inscribirse. Se calcula al consultar: no hay
# campos extra. Lo anterior a que existieran estos datos (24-10-2026 para Público) cuenta como nuevo.
_TOLERANCIA_NUEVO = _timedelta(days=1)
_cache_nuevos: dict = {}


def _instante(valor):
    """datetime UTC de lo que guarda cada fuente: datetime, ISO con Z o fecha YYYY-MM-DD."""
    if isinstance(valor, datetime):
        return valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)
    texto = str(valor or "").strip()
    if not texto:
        return None
    try:
        d = datetime.fromisoformat(texto.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _inscripciones() -> dict[str, list[dict]]:
    """{evento_id: [{email, cuando, member_id}]} de Zoom, la plataforma y la web."""
    res: dict[str, list[dict]] = {}
    for ev in eventos_col.find({"$or": [{"zoom_registrants.0": {"$exists": True}}, {"inscritos.0": {"$exists": True}}]},
                               {"fecha": 1, "zoom_registrants.email": 1, "zoom_registrants.registrado_at": 1,
                                "zoom_registrants.member_id": 1, "inscritos.email": 1, "inscritos.member_id": 1,
                                "inscritos.fecha_ins": 1}):
        lista = res.setdefault(str(ev["_id"]), [])
        respaldo = _instante(ev.get("fecha"))
        for r in ev.get("zoom_registrants") or []:
            lista.append({"email": (r.get("email") or "").strip().lower(), "member_id": r.get("member_id"),
                          "cuando": _instante(r.get("registrado_at")) or respaldo})
        for i in ev.get("inscritos") or []:
            lista.append({"email": (i.get("email") or "").strip().lower(), "member_id": i.get("member_id"),
                          "cuando": _instante(i.get("fecha_ins")) or respaldo})
    for o in _db.web_ordenes.find({"tipo": "evento", "estado": {"$ne": "anulada"}},
                                  {"evento_id": 1, "email": 1, "member_id": 1, "created_at": 1}):
        res.setdefault(o["evento_id"], []).append({"email": (o.get("email") or "").strip().lower(),
                                                   "member_id": o.get("member_id"),
                                                   "cuando": _instante(o.get("created_at"))})
    return res


def nuevos_por_evento() -> dict[str, dict]:
    """{evento_id: {inscritos, socios, conocidos, nuevos, emails_nuevos}}. Caché de 5 minutos."""
    hit = _cache_nuevos.get("v")
    if hit and _time_mod.monotonic() - hit[0] < 300:
        return hit[1]
    inscripciones = _inscripciones()
    socios = {(e.get("email") or "").strip().lower()
              for m in members_col.find({}, {"emails.email": 1}) for e in m.get("emails") or []} - {""}
    primero: dict[str, datetime] = {}

    def ver(email, cuando):
        if email and cuando and (email not in primero or cuando < primero[email]):
            primero[email] = cuando

    for lista in inscripciones.values():
        for r in lista:
            ver(r["email"], r["cuando"])
    for p in publico_col.find({}, {"email": 1, "created_at": 1}):
        ver((p.get("email") or "").strip().lower(), _instante(p.get("created_at")))
    for c in _db.correos.aggregate([{"$group": {"_id": {"$toLower": "$de_email"}, "f": {"$min": "$fecha"}}}]):
        ver((c["_id"] or "").strip(), _instante(c.get("f")))

    res: dict[str, dict] = {}
    for eid, lista in inscripciones.items():
        vistos, nuevos = set(), set()
        n_socios = n_conocidos = 0
        for r in sorted(lista, key=lambda x: x["cuando"] or datetime.max.replace(tzinfo=timezone.utc)):
            email = r["email"]
            clave = email or f"socio:{r.get('member_id')}"
            if clave in vistos or not (email or r.get("member_id")):
                continue
            vistos.add(clave)
            if r.get("member_id") or email in socios:
                n_socios += 1
            elif r["cuando"] and primero.get(email, r["cuando"]) >= r["cuando"] - _TOLERANCIA_NUEVO:
                nuevos.add(email)
            else:
                n_conocidos += 1
        res[eid] = {"inscritos": len(vistos), "socios": n_socios, "conocidos": n_conocidos,
                    "nuevos": len(nuevos), "emails_nuevos": nuevos}
    _cache_nuevos["v"] = (_time_mod.monotonic(), res)
    return res


def get_zoom_eventos_disponibles() -> list:
    """Lista de eventos Zoom únicos que tienen participantes en publico, ordenados por fecha desc."""
    pipeline = [
        {"$unwind": "$zoom_eventos"},
        {"$group": {
            "_id":    "$zoom_eventos.evento_id",
            "titulo": {"$first": "$zoom_eventos.evento_titulo"},
            "fecha":  {"$first": "$zoom_eventos.evento_fecha"},
            "count":  {"$sum": 1},
        }},
        {"$sort": {"fecha": -1}},
    ]
    return list(publico_col.aggregate(pipeline))


def get_prospectos(search: str = "", estado: str = "", ciudad: str = "",
                   titulo: str = "", empresa: str = "", fuente: str = "",
                   tags: list = None, es_socio: str = "", zoom_evento_ids: list = None,
                   zoom_asistio: str = "", page: int = 1, **segmento) -> tuple:
    query = _build_prospectos_query(search, estado, ciudad, titulo, empresa, fuente,
                                    tags, es_socio, zoom_evento_ids, zoom_asistio, **segmento)
    per_page = 50
    skip = (page - 1) * per_page
    total = publico_col.count_documents(query)
    docs  = list(publico_col.find(query).sort("created_at", -1).skip(skip).limit(per_page))
    for d in docs:
        d["_id"] = str(d["_id"])
    return docs, total


def get_prospectos_all(search: str = "", estado: str = "", ciudad: str = "",
                        titulo: str = "", empresa: str = "", fuente: str = "",
                        tags: list = None, es_socio: str = "", zoom_evento_ids: list = None,
                        zoom_asistio: str = "", **segmento) -> list:
    """Sin paginación — para envíos masivos y preview de campaña."""
    query = _build_prospectos_query(search, estado, ciudad, titulo, empresa, fuente,
                                    tags, es_socio, zoom_evento_ids, zoom_asistio, **segmento)
    docs = list(publico_col.find(query).sort("created_at", -1))
    for d in docs:
        d["_id"] = str(d["_id"])
    return docs


def upsert_prospectos_from_zoom(
    evento_id: str,
    evento_titulo: str,
    evento_fecha: str,
    zoom_webinar_id: str,
    zoom_registrants: list[dict],
) -> dict:
    """
    Upsert de participantes de Zoom en la colección publico.
    zoom_registrants ya viene enriquecido por sync_zoom_data:
    es_socio, member_id, match_via, titulo, empresa, ciudad, celular, dni.
    Deduplicación por email. Re-sync del mismo evento actualiza la entrada.
    """
    now = datetime.now(timezone.utc)
    now_str = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    insertados = actualizados = sin_email = 0

    for r in zoom_registrants:
        email = (r.get("email") or "").lower().strip()
        if not email or "@" not in email:
            sin_email += 1
            continue

        nombre       = r.get("nombre") or ""
        asistio      = r.get("asistio", False)
        duracion_min = r.get("duracion_min")
        es_socio     = r.get("es_socio", False)
        member_id_val = r.get("member_id")

        # Campos extra del formulario Zoom (solo los que vienen con valor)
        extra_fields = {k: r[k] for k in ("titulo", "empresa", "ciudad", "celular", "dni")
                        if r.get(k)}

        zoom_entry = {
            "evento_id":       evento_id,
            "evento_titulo":   evento_titulo,
            "evento_fecha":    evento_fecha,
            "zoom_webinar_id": zoom_webinar_id,
            "asistio":         asistio,
            "duracion_min":    duracion_min,
            "synced_at":       now_str,
        }

        existing = publico_col.find_one(
            {"email": email},
            {"_id": 1, "zoom_eventos": 1, "titulo": 1, "empresa": 1, "ciudad": 1, "celular": 1},
        )

        if existing:
            existing_zoom = existing.get("zoom_eventos") or []
            has_this_event = any(ze.get("evento_id") == evento_id for ze in existing_zoom)
            set_fields: dict = {"updated_at": now}
            if es_socio:     # quien ya figura como socio (alta o vínculo del equipo) no deja de serlo por un registro de Zoom
                set_fields["es_socio"] = True
            if member_id_val:
                set_fields["member_id"] = member_id_val
            # Solo completar campos vacíos — no pisar datos que ya existían
            for k, v in extra_fields.items():
                if not existing.get(k):
                    set_fields[k] = v
            if has_this_event:
                publico_col.update_one(
                    {"_id": existing["_id"], "zoom_eventos.evento_id": evento_id},
                    {"$set": {
                        **set_fields,
                        **{f"zoom_eventos.$.{k}": v for k, v in zoom_entry.items()},
                    }},
                )
            else:
                publico_col.update_one(
                    {"_id": existing["_id"]},
                    {"$set": set_fields, "$push": {"zoom_eventos": zoom_entry}},
                )
            actualizados += 1
        else:
            doc = {
                "nombre":         nombre,
                "apellido":       "",
                "email":          email,
                "celular":        extra_fields.get("celular", ""),
                "titulo":         extra_fields.get("titulo", ""),
                "empresa":        extra_fields.get("empresa", ""),
                "ciudad":         extra_fields.get("ciudad", ""),
                "notas":          "",
                "fuente":         "zoom",
                "fuente_detalle": evento_titulo,
                "tags":           [],
                "estado":         "nuevo",
                "es_socio":       es_socio,
                "member_id":      member_id_val,
                "zoom_eventos":   [zoom_entry],
                "comunicaciones": [],
                "created_at":     now,
                "updated_at":     now,
            }
            if extra_fields.get("dni"):
                doc["dni"] = extra_fields["dni"]
            try:
                publico_col.insert_one(doc)
                insertados += 1
            except Exception:
                actualizados += 1

    return {"insertados": insertados, "actualizados": actualizados, "sin_email": sin_email}


def get_prospecto(prospecto_id: str) -> dict | None:
    try:
        d = publico_col.find_one({"_id": ObjectId(prospecto_id)})
    except Exception:
        return None
    if d:
        d["_id"] = str(d["_id"])
    return d


def create_prospecto(nombre: str, apellido: str, email: str,
                     celular: str = "", titulo: str = "", empresa: str = "",
                     ciudad: str = "", notas: str = "", fuente: str = "manual",
                     fuente_detalle: str = "", tags: list | None = None) -> str:
    email = email.strip().lower()
    existing = ficha_publico_de(email, {"_id": 1})
    if existing:
        return str(existing["_id"])
    doc = {
        "nombre":         nombre.strip(),
        "apellido":       apellido.strip(),
        "email":          email,
        "celular":        celular.strip(),
        "titulo":         titulo.strip(),
        "empresa":        empresa.strip(),
        "ciudad":         ciudad.strip(),
        "notas":          notas.strip(),
        "fuente":         fuente,
        "fuente_detalle": fuente_detalle.strip(),
        "tags":           tags or [],
        "estado":         "nuevo",
        "postulacion":    None,
        "member_id":      None,
        "comunicaciones": [],
        "created_at":     datetime.now(timezone.utc),
        "updated_at":     datetime.now(timezone.utc),
    }
    result = publico_col.insert_one(doc)
    return str(result.inserted_id)


def guardar_prospecto_desde_correo(email: str, datos: dict, estado: str, tags: list,
                                   fuente_detalle: str = "", prospecto_id: str = "") -> tuple[str, bool]:
    """Agrega a Público a quien escribió a IPIDET, o actualiza su ficha. Devuelve (id, creado).

    Con `prospecto_id` (ficha ya vinculada al correo) el estado y las etiquetas quedan como los
    dejó el equipo. Si la ficha se encuentra por email, solo se completan los campos vacíos y las
    etiquetas se suman: no se pisa lo que alguien ya cargó a mano.
    """
    from config import catalogos
    email = (email or "").strip().lower()
    tags = list(dict.fromkeys(t.strip() for t in tags if t and t.strip()))
    datos = {k: (datos.get(k) or "").strip() for k in ("nombre", "apellido", "celular", "titulo",
                                                      "empresa", "ciudad", "notas")}
    # «convertido» solo lo pone la conversión a socio; desde la cola no se llega ni se sale de ahí.
    estado = estado if estado in catalogos.ESTADOS_PUBLICO and estado != "convertido" else ""
    ahora = datetime.now(timezone.utc)

    existente = None
    if prospecto_id:
        try:
            existente = publico_col.find_one({"_id": ObjectId(prospecto_id)})
        except Exception:
            existente = None
    if not existente and email:
        existente = ficha_publico_de(email)

    if existente:
        cambios: dict = {"updated_at": ahora}
        for k, v in datos.items():
            if v and not (existente.get(k) or "").strip():
                cambios[k] = v
        if estado and existente.get("estado") != "convertido":
            cambios["estado"] = estado
        cambios["tags"] = tags if prospecto_id else list(dict.fromkeys((existente.get("tags") or []) + tags))
        publico_col.update_one({"_id": existente["_id"]}, {"$set": cambios})
        return str(existente["_id"]), False

    if not email:
        raise ValueError("El correo no tiene la dirección del remitente")
    nuevo_id = create_prospecto(
        nombre=datos["nombre"] or email.split("@")[0], apellido=datos["apellido"], email=email,
        celular=datos["celular"], titulo=datos["titulo"], empresa=datos["empresa"], ciudad=datos["ciudad"],
        notas=datos["notas"], fuente="correo", fuente_detalle=fuente_detalle[:200], tags=tags,
    )
    if estado and estado != "nuevo":
        publico_col.update_one({"_id": ObjectId(nuevo_id)}, {"$set": {"estado": estado}})
    return nuevo_id, True


def update_prospecto(prospecto_id: str, fields: dict) -> None:
    allowed = {"nombre", "apellido", "email", "celular", "dni", "titulo", "empresa",
               "ciudad", "notas", "fuente", "fuente_detalle", "tags", "estado",
               "postulacion", "member_id"}
    update = {k: v for k, v in fields.items() if k in allowed}
    update["updated_at"] = datetime.now(timezone.utc)
    try:
        publico_col.update_one({"_id": ObjectId(prospecto_id)}, {"$set": update})
    except DuplicateKeyError:
        raise ValueError(f"El correo {update.get('email')} ya está en otra ficha de Público: no se guardó el cambio.")


def delete_prospecto(prospecto_id: str) -> None:
    publico_col.update_one(
        {"_id": ObjectId(prospecto_id)},
        {"$set": {"estado": "inactivo", "updated_at": datetime.now(timezone.utc)}},
    )


def log_comunicacion_prospecto(prospecto_id: str, asunto: str, plantilla_nombre: str = "") -> None:
    publico_col.update_one(
        {"_id": ObjectId(prospecto_id)},
        {"$push": {"comunicaciones": {
            "fecha":    datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
            "asunto":   asunto,
            "plantilla": plantilla_nombre,
        }}},
    )


CAMPOS_IMPORT_PUBLICO = ("nombre", "apellido", "email", "celular", "titulo", "empresa",
                         "ciudad", "estado", "notas", "fuente_detalle", "tags")
_EMAIL_RX = _re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def socios_por_email(emails: list[str]) -> dict[str, str]:
    """{email: member_id} de los emails que pertenecen a un socio activo (cualquiera de sus emails)."""
    lista = list({(e or "").strip().lower() for e in emails if e})
    res: dict[str, str] = {}
    for i in range(0, len(lista), 500):
        parte = set(lista[i:i + 500])
        for m in members_col.find({"estado": "activo", "emails.email": {"$in": list(parte)}}, {"member_id": 1, "emails.email": 1}):
            for e in m.get("emails") or []:
                correo = (e.get("email") or "").strip().lower()
                if correo in parte:
                    res[correo] = m["member_id"]
    return res


def import_prospectos_bulk(rows: list) -> dict:
    """Carga masiva de Público, por email. Cada fila: dict con CAMPOS_IMPORT_PUBLICO y `_fila`.

    Un email nuevo se inserta (fuente «excel»). Si ya existe, solo se completan los campos que
    la ficha tiene vacíos y las etiquetas se suman: una celda en blanco nunca borra un dato, y lo
    que el equipo cargó a mano no se pisa. El estado se aplica si es válido (nunca «convertido»).
    Un email de socio entra marcado como socio (es_socio + member_id, igual que Zoom), sin estado de
    postulante: se informa en `socios` [(fila, member_id)].
    Devuelve {insertados, actualizados, sin_cambios, errores, detalle_errores: [(fila, motivo)], socios}.
    """
    from config import catalogos
    insertados = actualizados = sin_cambios = 0
    detalle: list[tuple[int, str]] = []
    socios: list[tuple[int, str]] = []
    de_socio = socios_por_email([str(r.get("email") or "") for r in rows])
    vistos: set[str] = set()
    for row in rows:
        fila = row.get("_fila", 0)
        email = str(row.get("email") or "").strip().lower()
        if not email:
            detalle.append((fila, "sin email"))
            continue
        if not _EMAIL_RX.match(email):
            detalle.append((fila, f"email no válido ({email[:40]})"))
            continue
        if email in vistos:
            detalle.append((fila, f"email repetido en el archivo ({email})"))
            continue
        vistos.add(email)
        socio = de_socio.get(email)
        if socio:
            socios.append((fila, socio))
        try:
            tags = list(dict.fromkeys(t.strip() for t in str(row.get("tags") or "").split(",") if t.strip()))
            datos = {k: str(row.get(k) or "").strip() for k in
                     ("nombre", "apellido", "celular", "titulo", "empresa", "ciudad", "notas", "fuente_detalle")}
            estado = str(row.get("estado") or "").strip().lower()
            if estado and (estado not in catalogos.ESTADOS_PUBLICO or estado == "convertido"):
                estado = ""
            if socio and estado == "postulante":  # un socio no postula
                estado = ""
            ahora = datetime.now(timezone.utc)
            existente = ficha_publico_de(email)
            if existente:
                cambios: dict = {k: v for k, v in datos.items()
                                 if v and not str(existente.get(k) or "").strip()}
                tags_previos = existente.get("tags") or []
                if any(t not in tags_previos for t in tags):
                    cambios["tags"] = list(dict.fromkeys(tags_previos + tags))
                if estado and estado != existente.get("estado") and existente.get("estado") != "convertido":
                    cambios["estado"] = estado
                if socio and (not existente.get("es_socio") or existente.get("member_id") != socio):
                    cambios.update(es_socio=True, member_id=socio)
                if cambios:
                    cambios["updated_at"] = ahora
                    publico_col.update_one({"_id": existente["_id"]}, {"$set": cambios})
                    actualizados += 1
                else:
                    sin_cambios += 1
                persona_id = str(existente["_id"])
            else:
                persona_id = str(publico_col.insert_one({
                    **datos,
                    "email":          email,
                    "tags":           tags,
                    "fuente":         "excel",
                    "estado":         estado or "nuevo",
                    "es_socio":       bool(socio),
                    "member_id":      socio,
                    "comunicaciones": [],
                    "created_at":     ahora,
                    "updated_at":     ahora,
                }).inserted_id)
                insertados += 1
            if estado == "postulante":
                try:
                    crear_postulacion(persona_id, origen="excel", usuario="importación")
                except ValueError as exc:   # ya es socio: queda en Público, sin postulación
                    detalle.append((fila, f"no se abrió su postulación: {exc}"))
        except Exception as exc:
            detalle.append((fila, f"no se pudo guardar ({type(exc).__name__})"))
    return {"insertados": insertados, "actualizados": actualizados, "sin_cambios": sin_cambios,
            "errores": len(detalle), "detalle_errores": detalle, "socios": socios}


# ── Postulantes (proceso de admisión) ─────────────────────────────────────────
# Una postulación por proceso, unida por `prospecto_id` a la persona en Público, que es la única
# ficha con sus datos. Nunca toca `members`: el socio solo se crea con alta_postulante_como_socio.

def _hist(accion: str, usuario: str, detalle: str = "") -> dict:
    return {"fecha": datetime.now(timezone.utc), "accion": accion, "usuario": usuario or "equipo",
            "detalle": (detalle or "")[:500]}


def _socio_con_email(email: str) -> dict | None:
    email = (email or "").strip()
    if not email:
        return None
    return members_col.find_one({"emails.email": {"$regex": f"^{_re.escape(email)}$", "$options": "i"}},
                                {"member_id": 1, "nombres": 1, "apellidos": 1, "estado": 1})


def _si_de_baja(socio: dict) -> str:
    """Quien fue socio no postula de nuevo: se reincorpora en su ficha."""
    return " (retirado del padrón: para que vuelva, usa «Reincorporar» en su ficha)" if socio.get("estado") != "activo" else ""


def postulacion_abierta(prospecto_id: str) -> dict | None:
    return postulantes_col.find_one({"prospecto_id": prospecto_id,
                                     "etapa": {"$in": list(catalogos.ETAPAS_POSTULANTE_ABIERTAS)}})


def postulaciones_por_prospecto(prospecto_ids: list[str]) -> dict[str, dict]:
    """La postulación más reciente de cada persona (abierta o no), para mostrarla en Público y la cola."""
    if not prospecto_ids:
        return {}
    res: dict[str, dict] = {}
    for p in postulantes_col.find({"prospecto_id": {"$in": list(set(prospecto_ids))}},
                                  {"prospecto_id": 1, "etapa": 1, "created_at": 1}).sort("created_at", 1):
        res[p["prospecto_id"]] = {"id": str(p["_id"]), "etapa": p.get("etapa")}
    return res


def _sync_estado_publico(prospecto_id: str, etapa: str) -> None:
    """Público refleja la postulación: abierta → «postulante»; cerrada → «interesado»."""
    p = publico_col.find_one({"_id": ObjectId(prospecto_id)}, {"estado": 1})
    if not p or p.get("estado") == "convertido":
        return
    if etapa in catalogos.ETAPAS_POSTULANTE_ABIERTAS:
        nuevo = "postulante"
    elif etapa == "socio":
        nuevo = "convertido"
    else:
        nuevo = "interesado" if p.get("estado") == "postulante" else p.get("estado")
    if nuevo != p.get("estado"):
        publico_col.update_one({"_id": p["_id"]}, {"$set": {"estado": nuevo, "updated_at": datetime.now(timezone.utc)}})


def crear_postulacion(prospecto_id: str, origen: str = "manual", usuario: str = "",
                      tipo_socio: str = "", nota: str = "", correo_id: str = "",
                      detalle: str = "") -> tuple[str, bool]:
    """Abre la postulación de una persona de Público. Si ya tiene una abierta, la devuelve.
    Devuelve (id, creada). Rechaza a quien ya es socio: los postulantes no se mezclan con el padrón."""
    try:
        persona = publico_col.find_one({"_id": ObjectId(prospecto_id)})
    except Exception:
        persona = None
    if not persona:
        raise ValueError("La persona no está en Público")
    if persona.get("member_id") or persona.get("estado") == "convertido":
        raise ValueError("Esta persona ya es socio de IPIDET")
    socio = _socio_con_email(persona.get("email", ""))
    if socio:
        raise ValueError(f"Su correo ya pertenece al socio {socio.get('member_id')}{_si_de_baja(socio)}: no se registra como postulante")
    abierta = postulacion_abierta(prospecto_id)
    if abierta:
        if correo_id and correo_id not in (abierta.get("correo_ids") or []):
            postulantes_col.update_one({"_id": abierta["_id"]}, {
                "$push": {"historial": _hist("nuevo correo", usuario, detalle)},
                "$addToSet": {"correo_ids": correo_id},
                "$set": {"updated_at": datetime.now(timezone.utc)},
            })
        return str(abierta["_id"]), False
    ahora = datetime.now(timezone.utc)
    # Categoría al ingresar: ordinario → sede «lima», filial → «provincia» (es lo único que decide sus cuotas)
    sede = "provincia" if tipo_socio == "filial" else "lima"
    from webapp import convocatorias
    conv = convocatorias.para_nueva_postulacion()   # la que recibe postulaciones o, fuera de plazo, la siguiente
    doc = {
        "prospecto_id":      prospecto_id,
        "convocatoria_id":   conv["_id"] if conv else "",
        "entrevista_fecha":  "",
        "entrevista_hora":   "",
        "etapa":             "consulta",
        "etapa_desde":       ahora,
        "sede":              sede,
        "origen":            origen if origen in catalogos.ORIGENES_POSTULANTE else "manual",
        "responsable":       "",
        "proxima_accion":    "",
        "fecha_seguimiento": "",
        "requisitos":        {},
        "notas":             [{"texto": nota.strip(), "usuario": usuario or "equipo", "fecha": ahora}] if nota.strip() else [],
        "correo_ids":        [correo_id] if correo_id else [],
        "historial":         [_hist("postulación abierta", usuario,
                                    detalle or catalogos.ORIGENES_POSTULANTE.get(origen, origen))],
        "member_id":         None,
        "motivo_cierre":     "",
        "created_at":        ahora,
        "updated_at":        ahora,
    }
    pid = str(postulantes_col.insert_one(doc).inserted_id)
    _sync_estado_publico(prospecto_id, "consulta")
    return pid, True


def _persona_publico(p: dict | None) -> dict:
    p = p or {}
    return {k: p.get(k) or "" for k in ("nombre", "apellido", "email", "celular", "dni", "titulo",
                                       "empresa", "ciudad", "fuente", "fuente_detalle")} | \
           {"tags": p.get("tags") or [], "emails_alternos": p.get("emails_alternos") or [], "nombre_completo": f"{p.get('apellido', '')} {p.get('nombre', '')}".strip()}


def _enriquecer_postulante(d: dict, persona: dict | None, requisitos: list, hoy: str) -> dict:
    d["_id"] = str(d["_id"])
    d["persona"] = _persona_publico(persona)
    hechos = d.get("requisitos") or {}
    d["req_total"] = len(requisitos)
    d["req_hechos"] = sum(1 for r in requisitos if (hechos.get(r["id"]) or {}).get("hecho"))
    # Un renglón por requisito del catálogo (los viñetas de la lista y las columnas del Excel).
    d["req_detalle"] = []
    for r in requisitos:
        h = hechos.get(r["id"]) or {}
        nota = h.get("nota") or ""
        fecha = _re.search(r"\b(\d{1,2}/\d{1,2})\b", nota)
        d["req_detalle"].append({
            "id": r["id"], "label": r.get("label") or r["id"], "corto": r.get("corto") or r.get("label") or r["id"],
            "hecho": bool(h.get("hecho")), "nota": nota, "usuario": h.get("usuario") or "",
            # A medias: no está cumplido pero hay algo en curso (p. ej. «Enviada sin las firmas; las gestiona IPIDET»)
            "parcial": not h.get("hecho") and bool(nota),
            "fecha": fecha.group(1) if fecha else "",
        })
    notas = d.get("notas") or []
    d["ultima_nota"] = notas[-1] if notas else None
    fs = d.get("fecha_seguimiento") or ""
    abierta = d.get("etapa") in catalogos.ETAPAS_POSTULANTE_ABIERTAS
    d["abierta"] = abierta
    d["seguimiento_estado"] = ("" if not abierta or not fs else
                               "vencido" if fs < hoy else "hoy" if fs == hoy else "pendiente")
    desde = d.get("etapa_desde") or d.get("created_at")
    if isinstance(desde, datetime):
        desde = desde if desde.tzinfo else desde.replace(tzinfo=timezone.utc)
        d["dias_en_etapa"] = (datetime.now(timezone.utc) - desde).days
    else:
        d["dias_en_etapa"] = None
    return d


def _fecha_lima(v) -> str:
    """datetime (UTC, como lo guarda Mongo) → «AAAA-MM-DD» en hora de Lima."""
    if not isinstance(v, datetime):
        return ""
    v = v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return (v - _timedelta(hours=5)).strftime("%Y-%m-%d")


# Estado del último correo de la persona en la cola → ¿quién tiene la última palabra?
_CORREO_RESPONDIDO = ("enviado", "enviado_auto", "respondido_gmail")       # IPIDET ya contestó
_CORREO_POR_RESPONDER = ("pendiente", "procesando", "enviando", "error")    # espera respuesta


def _ultima_comunicacion(docs: list) -> None:
    """Pone en cada postulación la última comunicación con la persona (`ultima_comunicacion` = {fecha, de,
    por_responder}): la más reciente entre la guardada (revisión de buzones, solo con fecha) y el último correo
    de la persona en la cola, leído por su estado. A igual fecha manda la guardada, salvo que la cola diga que
    ya se respondió: la revisión vio el hilo completo, la cola solo lo que pasó por ella."""
    def suyos(d: dict) -> list:
        return [e for e in (d["persona"].get("email"), *(d["persona"].get("emails_alternos") or [])) if e]

    emails = [e for d in docs for e in suyos(d)]
    vistos: dict = {}
    if emails:
        for row in _db["correos"].aggregate([
            {"$match": {"de_email": {"$in": emails}}},
            {"$sort": {"fecha": 1}},
            {"$group": {"_id": "$de_email", "fecha": {"$last": "$fecha"}, "estado": {"$last": "$estado"},
                        "enviado": {"$max": "$enviado_at"}, "correo_id": {"$last": "$_id"}, "resumen": {"$last": "$resumen"}}},
        ]):
            vistos[row["_id"]] = row
    for d in docs:
        actual = d.get("ultima_comunicacion") or {}
        mejor = {"fecha": actual.get("fecha") or "", "de": actual.get("de") or ""}
        mejor["por_responder"] = mejor["de"] == "postulante"
        filas = [vistos[e] for e in suyos(d) if e in vistos]
        row = max(filas, key=lambda x: x["fecha"]) if filas else None
        if row and actual.get("automatica"):
            # La anotó el ciclo al leer Enviados: sabe que se le escribió, no si se le contestó. Una pregunta
            # pendiente en la cola sigue pendiente (p. ej. si después solo recibió un correo para todos).
            mejor["por_responder"] = (row.get("estado") or "") in _CORREO_POR_RESPONDER
        if row:
            recibido = _fecha_lima(row.get("fecha"))
            estado = row.get("estado") or ""
            if estado in _CORREO_RESPONDIDO:
                cola = {"fecha": max(recibido, _fecha_lima(row.get("enviado"))), "de": "ipidet", "por_responder": False}
                gana = cola["fecha"] >= mejor["fecha"]
            else:
                # Descartado, ignorado o reenviado: escribió último, pero el equipo decidió que no hace falta responder
                cola = {"fecha": recibido, "de": "postulante", "por_responder": estado in _CORREO_POR_RESPONDER}
                gana = cola["fecha"] > mejor["fecha"]
            if cola["fecha"] and gana:
                mejor = cola
        d["ultima_comunicacion"] = mejor if mejor["fecha"] else None
        d["correo_id"] = str(row["correo_id"]) if row and row.get("correo_id") else ""
        d["correo_resumen"] = ((row or {}).get("resumen") or "").strip()
        d["correo_fecha"] = _fecha_lima((row or {}).get("fecha"))
        d["dias_sin_comunicacion"] = ((_date.today() - _date.fromisoformat(mejor["fecha"])).days
                                      if mejor["fecha"] else None)


# ── Una persona, varios correos ───────────────────────────────────────────────
def ficha_publico_de(email: str, campos: dict | None = None) -> dict | None:
    """La ficha de Público de quien usa ese correo, sea el principal, uno alterno (`emails_alternos`) o el de una ficha
    repetida que el equipo ya unió (`misma_persona_que`, FK a la buena). Nunca por parecido de nombre."""
    email = (email or "").strip().lower()
    if not email:
        return None
    campos = {**campos, "misma_persona_que": 1} if campos else None
    ficha = publico_col.find_one({"email": email}, campos)
    if ficha and ObjectId.is_valid(ficha.get("misma_persona_que") or ""):
        ficha = publico_col.find_one({"_id": ObjectId(ficha["misma_persona_que"])}, campos) or ficha
    return ficha or publico_col.find_one({"emails_alternos": email}, campos)


def agregar_correo_alterno(postulante_id: str, email: str, usuario: str) -> str:
    """El equipo dice que esta persona también usa ese correo. Si ese correo tenía su propia ficha, queda unida a esta y su
    postulación repetida se cierra. No borra nada. Desde ahí, lo que escriba y su cuenta de la página web van a esta."""
    email = (email or "").strip().lower()
    if not _re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("Escribe un correo válido")
    d = postulantes_col.find_one({"_id": ObjectId(postulante_id)}) if ObjectId.is_valid(postulante_id) else None
    persona = publico_col.find_one({"_id": ObjectId(d["prospecto_id"])}) if d else None
    if not persona:
        raise ValueError("Postulación no encontrada")
    if d.get("etapa") not in catalogos.ETAPAS_POSTULANTE_ABIERTAS:
        raise ValueError("La postulación está cerrada")
    if email == (persona.get("email") or "").lower() or email in (persona.get("emails_alternos") or []):
        return "Ese correo ya es suyo"
    socio = _socio_con_email(email)
    if socio:
        raise ValueError(f"Ese correo es del socio {socio.get('member_id')}")
    otra = ficha_publico_de(email)
    if otra and otra["_id"] != persona["_id"]:
        if (otra.get("email") or "").lower() != email or otra.get("emails_alternos") or otra.get("member_id"):
            raise ValueError("Ese correo ya es de otra persona que tiene más datos: revísalo en Público")
        repetida = postulacion_abierta(str(otra["_id"]))
        if repetida:
            if ETAPAS_ORDEN.index(repetida["etapa"]) > ETAPAS_ORDEN.index(d["etapa"]):
                raise ValueError("Su otra postulación va más avanzada: únelas desde esa ficha")
            if any(pagos_de_ingreso([repetida])[str(repetida["_id"])].values()):
                raise ValueError("Su otra postulación ya tiene un pago: únelas desde esa ficha")
            actualizar_postulante(str(repetida["_id"]), {
                "etapa": "desistio", "motivo_cierre": "Repetida: es la misma persona, sigue en su otra postulación"}, usuario)
        publico_col.update_one({"_id": otra["_id"]}, {"$set": {"misma_persona_que": str(persona["_id"])}})
        completar_con_repetida(persona["_id"], otra["_id"])
    publico_col.update_one({"_id": persona["_id"]}, {"$addToSet": {"emails_alternos": email}})
    _db["correos"].update_many({"de_email": email}, {"$set": {"prospecto_id": str(persona["_id"])}})
    postulantes_col.update_one({"_id": d["_id"]}, {"$push": {"historial": _hist("otro correo", usuario, email)}})
    return "Correo agregado" + (" y ficha repetida unida" if otra else "")


def completar_con_repetida(buena_id, repetida_id) -> None:
    """Pasa a la ficha buena lo que solo tenía la repetida: campos vacíos, etiquetas y eventos de Zoom. No pisa nada."""
    buena, otra = (publico_col.find_one({"_id": ObjectId(i)}) for i in (buena_id, repetida_id))
    cambios = {k: otra[k] for k in ("nombre", "apellido", "celular", "dni", "titulo", "empresa", "ciudad", "notas")
               if otra.get(k) and not buena.get(k)}
    cambios["tags"] = list(dict.fromkeys((buena.get("tags") or []) + (otra.get("tags") or [])))
    eventos = {str(z.get("evento_id")): z for z in otra.get("zoom_eventos") or []}
    for z in buena.get("zoom_eventos") or []:
        previo = eventos.get(str(z.get("evento_id"))) or {}
        eventos[str(z.get("evento_id"))] = {**z, "asistio": True} if previo.get("asistio") else z
    if eventos:
        cambios["zoom_eventos"] = sorted(eventos.values(), key=lambda z: str(z.get("evento_fecha") or ""))
    publico_col.update_one({"_id": buena["_id"]}, {"$set": {**cambios, "updated_at": datetime.now(timezone.utc)}})


def cambiar_correo_alterno(postulante_id: str, email: str, accion: str, usuario: str) -> str:
    """`principal`: ese correo pasa a ser al que IPIDET le escribe y el anterior queda como otro suyo. `quitar`: no era
    suyo; deja de dar acceso y su ficha, si la tenía, vuelve a ser aparte."""
    email = (email or "").strip().lower()
    d = postulantes_col.find_one({"_id": ObjectId(postulante_id)}) if ObjectId.is_valid(postulante_id) else None
    persona = publico_col.find_one({"_id": ObjectId(d["prospecto_id"])}) if d else None
    if not persona or email not in (persona.get("emails_alternos") or []):
        raise ValueError("Ese correo no está entre los suyos")
    if persona.get("member_id"):
        raise ValueError("Ya es socio: sus correos se cambian en su ficha del padrón")
    repetida = publico_col.find_one({"email": email, "_id": {"$ne": persona["_id"]}}, {"_id": 1})
    if accion == "principal":
        anterior = persona["email"]
        if repetida:      # `email` es único: las dos fichas intercambian el suyo
            publico_col.update_one({"_id": repetida["_id"]}, {"$set": {"email": f"{repetida['_id']}#en-cambio"}})
        publico_col.update_one({"_id": persona["_id"]}, {"$set": {
            "email": email, "emails_alternos": [anterior if e == email else e for e in persona["emails_alternos"]]},
            "$unset": {k: "" for k in ("email_estado", "bounce_type", "bounce_at", "bounce_reason", "bounce_origen", "bounce_count")}})
        if repetida:
            publico_col.update_one({"_id": repetida["_id"]}, {"$set": {"email": anterior}})
        msg = "Ahora se le escribe a ese correo"
    elif accion == "quitar":
        publico_col.update_one({"_id": persona["_id"]}, {"$pull": {"emails_alternos": email}})
        if repetida:
            publico_col.update_one({"_id": repetida["_id"]}, {"$unset": {"misma_persona_que": ""}})
        _db["correos"].update_many({"de_email": email}, {"$set": {"prospecto_id": str(repetida["_id"]) if repetida else None}})
        msg = "Correo quitado: ya no da acceso a su postulación"
    else:
        raise ValueError("Acción no válida")
    postulantes_col.update_one({"_id": d["_id"]}, {"$push": {"historial": _hist(
        "correo principal" if accion == "principal" else "correo quitado", usuario, email)}})
    return msg


ETAPAS_ORDEN = ("consulta", "documentos", "evaluacion", "aprobado")


def posibles_repetidas(d: dict) -> list[dict]:
    """Otras postulaciones abiertas con un nombre que coincide. Solo se muestran: las une una persona del equipo."""
    def partes(p: dict) -> set:
        t = _unicodedata.normalize("NFD", f"{p.get('nombre') or ''} {p.get('apellido') or ''}".lower())
        return {x for x in _re.findall(r"[a-z]+", "".join(c for c in t if _unicodedata.category(c) != "Mn")) if len(x) > 2}
    mio = partes(d["persona"])
    if len(mio) < 2 or d.get("etapa") not in ETAPAS_ORDEN:
        return []
    otras = {o["prospecto_id"]: o for o in postulantes_col.find(
        {"etapa": {"$in": list(ETAPAS_ORDEN)}, "prospecto_id": {"$ne": d["prospecto_id"]}}, {"prospecto_id": 1, "etapa": 1})}
    res = []
    for p in publico_col.find({"_id": {"$in": [ObjectId(i) for i in otras if ObjectId.is_valid(i)]}},
                              {"nombre": 1, "apellido": 1, "email": 1}):
        suyo = partes(p)
        o = otras[str(p["_id"])]
        if len(suyo) >= 2 and (suyo <= mio or mio <= suyo) and ETAPAS_ORDEN.index(o["etapa"]) <= ETAPAS_ORDEN.index(d["etapa"]):
            res.append({"postulante_id": str(o["_id"]), "email": p.get("email") or "", "etapa": o["etapa"],
                        "nombre": f"{p.get('nombre') or ''} {p.get('apellido') or ''}".strip()})
    return res


# ── Lo que el ciclo de correos anota en una postulación ───────────────────────
def anotar_novedad_postulante(email: str, correo_id: str, fecha: datetime, novedad: str, requisitos: list) -> str:
    """Deja en la postulación abierta de quien escribió la novedad de su correo y, «a medias», lo que adjuntó (lo confirma
    el equipo). Nunca marca un requisito como cumplido, ni cambia la etapa, ni toca pagos. Devuelve el id o ""."""
    ficha = ficha_publico_de(email, {"_id": 1})
    d = postulacion_abierta(str(ficha["_id"])) if ficha else None
    novedad = " ".join((novedad or "").split())[:200]
    if not d or not (novedad or requisitos):
        return ""
    cambios: dict = {"updated_at": datetime.now(timezone.utc)}
    dia = _fecha_lima(fecha)
    for r in catalogos.get_catalogo("requisitos_admision"):
        previo = (d.get("requisitos") or {}).get(r.get("id")) or {}
        if r.get("id") in requisitos and not previo.get("hecho") and not previo.get("nota"):
            cambios[f"requisitos.{r['id']}"] = {"hecho": False, "fecha": datetime.now(timezone.utc), "usuario": "agente",
                                               "nota": f"Llegó por correo el {dia[8:10]}/{dia[5:7]}: falta revisarlo"}
    if novedad:
        previas = [n for n in d.get("novedades") or [] if n.get("correo_id") != correo_id]
        cambios["novedades"] = sorted([*previas, {"fecha": dia, "correo_id": correo_id, "texto": novedad}],
                                      key=lambda n: n["fecha"])[-20:]
    postulantes_col.update_one({"_id": d["_id"]}, {"$set": cambios})
    return str(d["_id"])


def anotar_enviados_a_postulantes(enviados: list[dict]) -> int:
    """Última comunicación de cada postulante con lo que el equipo le escribió desde Gmail (`enviados`: {para, fecha,
    asunto}), también si lo inició IPIDET o fue en copia oculta."""
    ultimo: dict = {}
    for m in enviados:
        for e in m["para"]:
            if e not in ultimo or m["fecha"] > ultimo[e]["fecha"]:
                ultimo[e] = m
    if not ultimo:
        return 0
    lista = list(ultimo)
    fichas = list(publico_col.find({"$or": [{"email": {"$in": lista}}, {"emails_alternos": {"$in": lista}}],
                                    "misma_persona_que": {"$exists": False}}, {"email": 1, "emails_alternos": 1}))
    por_ficha = {str(p["_id"]): max((ultimo[e] for e in (p.get("email"), *(p.get("emails_alternos") or [])) if e in ultimo),
                                    key=lambda m: m["fecha"]) for p in fichas}
    n = 0
    for d in postulantes_col.find({"prospecto_id": {"$in": list(por_ficha)},
                                   "etapa": {"$in": list(catalogos.ETAPAS_POSTULANTE_ABIERTAS)}},
                                  {"prospecto_id": 1, "ultima_comunicacion": 1}):
        m = por_ficha[d["prospecto_id"]]
        dia = _fecha_lima(m["fecha"])
        if dia > ((d.get("ultima_comunicacion") or {}).get("fecha") or ""):
            n += postulantes_col.update_one({"_id": d["_id"]}, {"$set": {"ultima_comunicacion": {
                "fecha": dia, "de": "ipidet", "asunto": (m.get("asunto") or "")[:200], "automatica": True}}}).modified_count
    return n


def get_postulantes(search: str = "", etapa: str = "abiertas", tipo_socio: str = "",
                    responsable: str = "", seguimiento: str = "", origen: str = "",
                    page: int = 1, per_page: int = 50, convocatoria: str = "", entrevista: str = "",
                    falta: str = "") -> tuple[list, int, dict]:
    """Lista paginada. etapa: «abiertas» (por defecto), «reuniendo» (consulta y documentos: aún no se presentan),
    «cerradas», «todas» o una clave de ETAPAS_POSTULANTE.
    falta: id de un requisito que aún no cumplen, o «alguno» (les falta al menos uno).
    Devuelve (docs, total, conteo por etapa)."""
    hoy = _date.today().isoformat()
    q: dict = {}
    ids_req = [r["id"] for r in catalogos.get_catalogo("requisitos_admision") if r.get("id")]
    if falta == "alguno" and ids_req:
        q["$or"] = [{f"requisitos.{i}.hecho": {"$ne": True}} for i in ids_req]
    elif falta in ids_req:
        q[f"requisitos.{falta}.hecho"] = {"$ne": True}
    if etapa == "abiertas" or not etapa:
        q["etapa"] = {"$in": list(catalogos.ETAPAS_POSTULANTE_ABIERTAS)}
    elif etapa == "reuniendo":
        q["etapa"] = {"$in": ["consulta", "documentos"]}
    elif etapa == "cerradas":
        q["etapa"] = {"$in": list(catalogos.ETAPAS_POSTULANTE_CIERRE)}
    elif etapa in catalogos.ETAPAS_POSTULANTE:
        q["etapa"] = etapa
    if tipo_socio == "filial":          # filtro «Categoría»: sale de la sede de la postulación
        q["sede"] = "provincia"
    elif tipo_socio == "ordinario":
        q["sede"] = {"$ne": "provincia"}
    if origen:
        q["origen"] = origen
    if convocatoria == "sin":
        q["convocatoria_id"] = {"$in": [None, ""]}
    elif ObjectId.is_valid(convocatoria or ""):
        q["convocatoria_id"] = convocatoria
    if entrevista == "sin":
        q["entrevista_fecha"] = {"$in": [None, ""]}
    elif entrevista == "con":
        q["entrevista_fecha"] = {"$nin": [None, ""]}
    if responsable == "sin":
        q["responsable"] = {"$in": [None, ""]}
    elif responsable:
        q["responsable"] = responsable
    if seguimiento == "vencido":
        q["fecha_seguimiento"] = {"$nin": [None, ""], "$lt": hoy}
    elif seguimiento == "hoy":
        q["fecha_seguimiento"] = hoy
    elif seguimiento == "semana":
        q["fecha_seguimiento"] = {"$gte": hoy, "$lte": (_date.today() + _timedelta(days=7)).isoformat()}
    elif seguimiento == "sin":
        q["fecha_seguimiento"] = {"$in": [None, ""]}
    if search:
        rx = {"$regex": _re.escape(search.strip()), "$options": "i"}
        ids = [str(p["_id"]) for p in publico_col.find(
            {"$or": [{"nombre": rx}, {"apellido": rx}, {"email": rx}, {"emails_alternos": rx}, {"empresa": rx},
                     {"celular": rx}, {"dni": rx}], "misma_persona_que": {"$exists": False}}, {"_id": 1}).limit(2000)]
        q["prospecto_id"] = {"$in": ids}

    conteo = {k: 0 for k in catalogos.ETAPAS_POSTULANTE}
    q_sin_etapa = {k: v for k, v in q.items() if k != "etapa"}
    for row in postulantes_col.aggregate([{"$match": q_sin_etapa}, {"$group": {"_id": "$etapa", "n": {"$sum": 1}}}]):
        conteo[row["_id"]] = row["n"]
    conteo["abiertas"] = sum(conteo.get(k, 0) for k in catalogos.ETAPAS_POSTULANTE_ABIERTAS)
    conteo["cerradas"] = sum(conteo.get(k, 0) for k in catalogos.ETAPAS_POSTULANTE_CIERRE)
    conteo["todas"] = sum(v for k, v in conteo.items() if k in catalogos.ETAPAS_POSTULANTE)

    total = postulantes_col.count_documents(q)
    # Primero lo que hay que atender: seguimiento más próximo (los sin fecha al final), luego lo más nuevo.
    docs = list(postulantes_col.aggregate([
        {"$match": q},
        {"$addFields": {"_sin_fecha": {"$cond": [{"$in": [{"$ifNull": ["$fecha_seguimiento", ""]}, ["", None]]}, 1, 0]}}},
        {"$sort": {"_sin_fecha": 1, "fecha_seguimiento": 1, "created_at": -1}},
        {"$skip": max(page - 1, 0) * per_page}, {"$limit": per_page},
    ]))
    personas = {str(p["_id"]): p for p in publico_col.find(
        {"_id": {"$in": [ObjectId(d["prospecto_id"]) for d in docs if ObjectId.is_valid(d.get("prospecto_id", ""))]}})}
    requisitos = catalogos.get_catalogo("requisitos_admision")
    docs = [_enriquecer_postulante(d, personas.get(d.get("prospecto_id")), requisitos, hoy) for d in docs]
    _ultima_comunicacion(docs)
    pagos = pagos_de_ingreso([d for d in docs if d.get("etapa") in ("aprobado", "socio")])
    for d in docs:
        d["ingreso"] = pagos.get(d["_id"])
        d["acciones"] = acciones_de_postulante(d)
    return docs, total, conteo


def get_postulante(postulante_id: str) -> dict | None:
    try:
        d = postulantes_col.find_one({"_id": ObjectId(postulante_id)})
    except Exception:
        return None
    if not d:
        return None
    persona = publico_col.find_one({"_id": ObjectId(d["prospecto_id"])}) if ObjectId.is_valid(d.get("prospecto_id", "")) else None
    d = _enriquecer_postulante(d, persona, catalogos.get_catalogo("requisitos_admision"), _date.today().isoformat())
    _ultima_comunicacion([d])
    d["ingreso"] = pagos_de_ingreso([d]).get(d["_id"])
    d["requisitos"] = _clean(d.get("requisitos") or {})   # va a la página como JSON
    d["persona"]["zoom_eventos"] = (persona or {}).get("zoom_eventos") or []
    d["otras"] = [_clean(o) for o in postulantes_col.find(
        {"prospecto_id": d["prospecto_id"], "_id": {"$ne": ObjectId(d["_id"])}},
        {"etapa": 1, "created_at": 1, "motivo_cierre": 1}).sort("created_at", -1)]
    return d


def get_responsables_postulantes() -> list[str]:
    return sorted(r for r in postulantes_col.distinct("responsable") if r)


def actualizar_postulante(postulante_id: str, campos: dict, usuario: str) -> None:
    """Cambia etapa, tipo de socio, responsable y seguimiento. Deja todo en el historial.
    Cerrar (desistió / no admitido) pide motivo. «socio» no se elige: es el alta."""
    d = postulantes_col.find_one({"_id": ObjectId(postulante_id)})
    if not d:
        raise ValueError("Postulación no encontrada")
    ahora = datetime.now(timezone.utc)
    cambios: dict = {}
    eventos: list = []
    etapa = campos.get("etapa")
    if etapa and etapa != d.get("etapa"):
        if etapa not in catalogos.ETAPAS_POSTULANTE or etapa == "socio":
            raise ValueError("Etapa no válida")
        if d.get("etapa") == "socio":
            raise ValueError("Ya es socio: la postulación está cerrada")
        motivo = (campos.get("motivo_cierre") or "").strip()
        if etapa in catalogos.ETAPAS_POSTULANTE_CIERRE and not motivo:
            raise ValueError("Escribe el motivo del cierre")
        if etapa not in catalogos.ETAPAS_POSTULANTE_CIERRE:
            # Reabrir: no puede haber dos postulaciones abiertas de la misma persona.
            otra = postulacion_abierta(d["prospecto_id"])
            if otra and otra["_id"] != d["_id"]:
                raise ValueError("Esta persona ya tiene otra postulación abierta")
        cambios.update({"etapa": etapa, "etapa_desde": ahora,
                        "motivo_cierre": motivo if etapa in catalogos.ETAPAS_POSTULANTE_CIERRE else ""})
        etiqueta = catalogos.ETAPAS_POSTULANTE[etapa][0]
        eventos.append(_hist("etapa", usuario, f"{etiqueta}{': ' + motivo if motivo else ''}"))
    if "tipo_socio" in campos:
        tipos = {t.get("valor"): t.get("label") or t.get("valor") for t in catalogos.get_catalogo("tipos_socio")}
        if (campos["tipo_socio"] in tipos or campos["tipo_socio"] == "") and campos["tipo_socio"] != d.get("tipo_socio"):
            cambios["tipo_socio"] = campos["tipo_socio"]
            eventos.append(_hist("tipo de socio", usuario, tipos.get(campos["tipo_socio"]) or "por definir"))
    if "sede" in campos and campos["sede"] in ("lima", "provincia") and campos["sede"] != (d.get("sede") or "lima"):
        pagado = pagos_de_ingreso([d])[str(d["_id"])]
        if d.get("pago_ingreso") or pagado["ingreso"] or pagado["anual"]:
            raise ValueError("Ya tiene un pago de ingreso con los montos de su categoría: anula primero ese comprobante")
        cambios["sede"] = campos["sede"]
        eventos.append(_hist("categoría", usuario, "Filial" if campos["sede"] == "provincia" else "Ordinario"))
    if "convocatoria_id" in campos:
        from webapp import convocatorias
        cid = (campos["convocatoria_id"] or "").strip()
        conv = convocatorias.por_id(cid) if cid else None
        if cid and not conv:
            raise ValueError("Esa convocatoria no existe")
        if cid != (d.get("convocatoria_id") or ""):
            cambios["convocatoria_id"] = cid
            eventos.append(_hist("convocatoria", usuario, conv["nombre"] if conv else "sin convocatoria"))
    for k, etiqueta in (("responsable", "responsable"), ("proxima_accion", "próxima acción"),
                        ("fecha_seguimiento", "seguimiento"), ("entrevista_fecha", "entrevista"),
                        ("entrevista_hora", "hora de entrevista")):
        if k in campos:
            v = (campos[k] or "").strip()[:300]
            if k in ("fecha_seguimiento", "entrevista_fecha") and v and not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                raise ValueError("Fecha no válida")
            if k == "entrevista_hora" and v and not _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
                raise ValueError("Hora de entrevista no válida")
            if v != (d.get(k) or ""):
                cambios[k] = v
                visible = "/".join(reversed(v.split("-"))) if k in ("fecha_seguimiento", "entrevista_fecha") and v else v
                eventos.append(_hist(etiqueta, usuario, visible or "—"))
    if "documentos_url" in campos:
        v = (campos["documentos_url"] or "").strip()[:500]
        if v and not _re.fullmatch(r"https://[^\s<>\"']+", v):
            raise ValueError("La carpeta de documentos debe ser un enlace https (por ejemplo, de Google Drive)")
        if v != (d.get("documentos_url") or ""):
            cambios["documentos_url"] = v
            eventos.append(_hist("carpeta de documentos", usuario, v or "—"))
    if not cambios:
        return
    cambios["updated_at"] = ahora
    postulantes_col.update_one({"_id": d["_id"]}, {"$set": cambios, "$push": {"historial": {"$each": eventos}}})
    if "etapa" in cambios:
        _sync_estado_publico(d["prospecto_id"], cambios["etapa"])


def marcar_requisito_postulante(postulante_id: str, req_id: str, hecho: bool, usuario: str,
                                nota: str | None = None) -> None:
    """Marca un requisito. `nota` = de dónde sale (p. ej. «CV adjunto, correo del 20/11»); None la conserva."""
    req = next((r for r in catalogos.get_catalogo("requisitos_admision") if r.get("id") == req_id), None)
    if not req:
        raise ValueError("Requisito desconocido")
    if nota is None:
        d = postulantes_col.find_one({"_id": ObjectId(postulante_id)}, {f"requisitos.{req_id}": 1}) or {}
        nota = ((d.get("requisitos") or {}).get(req_id) or {}).get("nota") or ""
    postulantes_col.update_one({"_id": ObjectId(postulante_id)}, {
        "$set": {f"requisitos.{req_id}": {"hecho": bool(hecho), "fecha": datetime.now(timezone.utc),
                                          "usuario": usuario or "equipo", "nota": (nota or "").strip()[:500]},
                 "updated_at": datetime.now(timezone.utc)},
        "$push": {"historial": _hist("requisito", usuario, f"{'✓' if hecho else '✗'} {req.get('label', req_id)}")},
    })


def agregar_nota_postulante(postulante_id: str, texto: str, usuario: str) -> None:
    texto = (texto or "").strip()
    if not texto:
        raise ValueError("La nota está vacía")
    postulantes_col.update_one({"_id": ObjectId(postulante_id)}, {
        "$push": {"notas": {"texto": texto[:3000], "usuario": usuario or "equipo", "fecha": datetime.now(timezone.utc)}},
        "$set": {"updated_at": datetime.now(timezone.utc)},
    })


# ── Pago de ingreso de un admitido ────────────────────────────────────────────
# Se registra SOLO en Comprobantes (o lo paga en la página web): cada línea dice de quién es con `postulante_id` (FK).
# Aquí se lee de ahí, siempre al día: si el comprobante se anula, el pago deja de contar. La cuota de ingreso y la
# primera cuota anual pueden pagarse juntas o por separado.
CONCEPTOS_INGRESO = {"ingreso": "Cuota de ingreso", "anual": "Primera cuota anual"}


def concepto_de_ingreso(item: dict, cache: dict | None = None) -> str:
    """«ingreso», «anual» o «» según el producto de la línea."""
    tipo = tributos.tipo_de_linea(item, cache)
    return ("ingreso" if tipo in INGRESO_POR_CATEGORIA.values() else
            "anual" if tipo in ("cuota_anual", "cuota_provincia") else "")


def pagos_de_ingreso(postulaciones: list[dict], excluir_comprobante: str = "") -> dict[str, dict]:
    """{postulante_id: {ingreso, anual, web_por_verificar}} de esas postulaciones, en pocas consultas. Cada concepto es
    None (no pagado) o {estado, comprobante_id, numero, tipo, fecha_pago, medio, monto, empresa, periodo} con estado:
    «emitido», «borrador» (falta emitirlo), «credito» (lo paga una empresa a plazo) o «sin_comprobante» (pagó en la
    página web y su comprobante se anuló o aún no se prepara)."""
    res = {str(d["_id"]): {"ingreso": None, "anual": None, "web_por_verificar": ""} for d in postulaciones}
    if not res:
        return {}
    for d in postulaciones:
        pi = d.get("pago_ingreso") or {}
        for it in pi.get("items") or []:
            if it.get("concepto") in CONCEPTOS_INGRESO:
                res[str(d["_id"])][it["concepto"]] = {
                    "estado": "sin_comprobante", "web": True, "comprobante_id": "", "numero": "", "tipo": "",
                    "fecha_pago": it.get("fecha_pago") or pi.get("fecha_pago") or "", "medio": it.get("medio") or pi.get("medio") or "",
                    "monto": float(it.get("monto") or 0), "empresa": "", "periodo": it.get("periodo") or pi.get("periodo") or ""}
    q: dict = {"items.postulante_id": {"$in": list(res)}, "estado": {"$ne": "anulado"}, "anulado_por_nc": {"$ne": True},
               "tipo": {"$ne": "nota_credito"}}
    if excluir_comprobante and ObjectId.is_valid(excluir_comprobante):
        q["_id"] = {"$ne": ObjectId(excluir_comprobante)}
    cache: dict = {}
    periodos: dict = {}
    for c in comprobantes_col.find(q, SIN_XML).sort("created_at", 1):
        cuotas = forma_pago.cuotas_de(c)
        por_cobrar = any(x["estado"] != "pagado" for x in cuotas)
        estado = "borrador" if c.get("estado") == "pre_registrado" else "credito" if por_cobrar else "emitido"
        for it in c.get("items") or []:
            pid, concepto = str(it.get("postulante_id") or ""), concepto_de_ingreso(it, cache)
            if pid not in res or not concepto or it.get("nc_id"):
                continue
            previo = res[pid][concepto] or {}
            periodo = ""
            if concepto == "anual":
                prod = str(it.get("producto_id") or "")
                if prod not in periodos:
                    p = productos_col.find_one({"_id": ObjectId(prod)}, {"periodo": 1}) if ObjectId.is_valid(prod) else None
                    periodos[prod] = (p or {}).get("periodo") or ""
                periodo = periodos[prod]
            res[pid][concepto] = {
                "estado": estado, "web": bool(previo.get("web")), "comprobante_id": str(c["_id"]),
                "numero": c.get("numero") or "", "tipo": c.get("tipo") or "",
                "fecha_pago": (c.get("fecha_pago") or c.get("fecha_emision") or "") if estado != "credito" else "",
                "medio": c.get("medio_pago") or "", "monto": float(it.get("monto") or 0),
                "empresa": c.get("empresa") or "", "periodo": periodo or previo.get("periodo") or ""}
    for o in _db["web_ordenes"].find({"tipo": "ingreso", "postulante_id": {"$in": list(res)}, "activa": True,
                                      "estado": {"$in": ["en_revision", "confirmando"]}}, {"postulante_id": 1}):
        res[o["postulante_id"]]["web_por_verificar"] = str(o["_id"])
    return res


def validar_lineas_de_ingreso(items: list, excluir_comprobante: str = "") -> str:
    """Revisa las líneas con `postulante_id` antes de guardar un comprobante. Devuelve el problema o "". A quien ya es
    socio le pone su `member_id` (así la cuota anual cruza con su pago)."""
    lineas = [it for it in items or [] if it.get("postulante_id")]
    if not lineas:
        return ""
    ids = {str(it["postulante_id"]) for it in lineas}
    if not all(ObjectId.is_valid(x) for x in ids):
        return "La postulación de una línea no es válida."
    docs = {str(d["_id"]): d for d in postulantes_col.find({"_id": {"$in": [ObjectId(x) for x in ids]}})}
    nombres = nombres_de_postulantes(list(docs.values()))
    pagos = pagos_de_ingreso(list(docs.values()), excluir_comprobante)
    cache: dict = {}
    vistos: set = set()
    for it in lineas:
        pid = str(it["postulante_id"])
        d, quien = docs.get(pid), nombres.get(pid) or "Esa persona"
        if not d:
            return "La postulación de una línea ya no existe."
        if d.get("etapa") not in ("aprobado", "socio"):
            return f"{quien}: solo una postulación aprobada paga su ingreso."
        concepto = concepto_de_ingreso(it, cache)
        if not concepto:
            return f"{quien}: la línea debe ser su cuota de ingreso o su primera cuota anual."
        filial = d.get("sede") == "provincia"
        if tributos.tipo_de_linea(it, cache) not in (("cuota_ingreso_filial", "cuota_provincia") if filial
                                                    else ("cuota_ingreso", "cuota_anual")):
            return (f"{quien} ingresa como {'filial' if filial else 'ordinario'}: elige el producto de esa categoría "
                    "o corrige primero la categoría en su postulación.")
        ya = pagos[pid][concepto]
        if (pid, concepto) in vistos or (ya and ya["comprobante_id"]):
            cual = f" en {ya['numero'] or 'un borrador'}" if ya and ya["comprobante_id"] else " en otra línea"
            return f"{quien}: su {CONCEPTOS_INGRESO[concepto].lower()} ya está{cual}."
        if pagos[pid]["web_por_verificar"]:
            return f"{quien} informó su pago en la página web: confírmalo en Pagos web y su comprobante se prepara solo."
        vistos.add((pid, concepto))
        if d.get("member_id"):
            it["member_id"] = d["member_id"]
    return ""


def nombres_de_postulantes(docs: list[dict]) -> dict[str, str]:
    pubs = {str(p["_id"]): p for p in publico_col.find(
        {"_id": {"$in": [ObjectId(d["prospecto_id"]) for d in docs if ObjectId.is_valid(d.get("prospecto_id") or "")]}},
        {"nombre": 1, "apellido": 1, "email": 1})}
    res = {}
    for d in docs:
        p = pubs.get(d.get("prospecto_id")) or {}
        res[str(d["_id"])] = f"{p.get('nombre') or ''} {p.get('apellido') or ''}".strip() or p.get("email") or ""
    return res


def comprobantes_por_vincular_ingreso(postulante: dict, periodo: str) -> list[dict]:
    """Comprobantes vigentes con una cuota de ingreso o una cuota anual de ese período que no dicen de quién son (ni
    socio ni postulante): por si se registraron sin entrar desde la postulación. Solo los lista; elige una persona."""
    filial = postulante.get("sede") == "provincia"
    prods = {str(p["_id"]): ("ingreso" if p["tipo"] in INGRESO_POR_CATEGORIA.values() else "anual") for p in productos_col.find(
        {"$or": [{"tipo": INGRESO_POR_CATEGORIA["filial" if filial else "ordinario"]},
                 {"tipo": "cuota_provincia" if filial else "cuota_anual", "periodo": periodo}]}, {"tipo": 1})}
    res = []
    for c in comprobantes_col.find({"items.producto_id": {"$in": list(prods)}, "estado": {"$ne": "anulado"},
                                    "anulado_por_nc": {"$ne": True}, "tipo": {"$ne": "nota_credito"}}, SIN_XML).sort("created_at", -1):
        libres = {prods[it["producto_id"]] for it in c.get("items") or []
                  if it.get("producto_id") in prods and not (it.get("member_id") or it.get("postulante_id")
                                                            or it.get("payment_id") or it.get("nc_id"))}
        if libres:
            res.append({"id": str(c["_id"]), "numero": c.get("numero") or "", "cliente": c.get("empresa") or c.get("destinatario_nombre") or "",
                        "fecha": c.get("fecha_emision") or c.get("fecha_pago") or "", "monto": c.get("monto_total") or 0,
                        "conceptos": sorted(libres, reverse=True)})
        if len(res) >= 15:
            break
    return res


def vincular_ingreso(postulante_id: str, comprobante_id: str, usuario: str) -> int:
    """Marca como suyas las líneas de ingreso sin dueño de ese comprobante (una por concepto que le falte)."""
    d = postulantes_col.find_one({"_id": ObjectId(postulante_id)})
    c = comprobantes_col.find_one({"_id": ObjectId(comprobante_id), "estado": {"$ne": "anulado"}}, SIN_XML)
    if not d or not c:
        raise ValueError("No encontré ese comprobante")
    pagos, cache, elegidas = pagos_de_ingreso([d])[str(d["_id"])], {}, {}
    for n, it in enumerate(c.get("items") or []):
        k = concepto_de_ingreso(it, cache)
        if k and k not in elegidas and not pagos[k] and not (it.get("member_id") or it.get("postulante_id")
                                                             or it.get("payment_id") or it.get("nc_id")):
            elegidas[k] = n
    if not elegidas:
        raise ValueError("Ese comprobante no tiene una cuota de ingreso o anual que le falte a esta persona")
    lineas = [{**c["items"][n], "postulante_id": postulante_id} for n in elegidas.values()]
    error = validar_lineas_de_ingreso(lineas)
    if error:
        raise ValueError(error)
    comprobantes_col.update_one({"_id": c["_id"]}, {"$set": {f"items.{n}.postulante_id": postulante_id for n in elegidas.values()}})
    postulantes_col.update_one({"_id": d["_id"]}, {"$push": {"historial": _hist(
        "pago de ingreso", usuario, f"comprobante {c.get('numero') or 'en borrador'} vinculado")}})
    if d.get("member_id"):
        _unir_comprobantes_de_ingreso(postulante_id, d["member_id"])
    return len(elegidas)


def _unir_comprobantes_de_ingreso(postulante_id: str, member_id: str) -> None:
    """Ya es socio: sus líneas de ingreso reciben su `member_id` y la cuota anual, el pago de su período (FK, R8). Lo
    emitido marca ese pago ahora; un borrador lo hará al emitirse; al crédito queda a cargo de la empresa."""
    cache: dict = {}
    for c in comprobantes_col.find({"items.postulante_id": postulante_id, "estado": {"$ne": "anulado"},
                                    "tipo": {"$ne": "nota_credito"}}, SIN_XML):
        items = c.get("items") or []
        cambio = False
        for it in items:
            if str(it.get("postulante_id") or "") != postulante_id or it.get("nc_id"):
                continue
            it["member_id"] = member_id
            cambio = True
            if concepto_de_ingreso(it, cache) == "anual" and not it.get("payment_id"):
                prod = productos_col.find_one({"_id": ObjectId(it["producto_id"])}, {"periodo": 1}) \
                    if ObjectId.is_valid(str(it.get("producto_id") or "")) else None
                if (prod or {}).get("periodo"):
                    it["payment_id"], it["tipo_pago"] = get_or_create_payment(member_id, prod["periodo"]), "principal"
        if not cambio:
            continue
        cid = str(c["_id"])
        comprobantes_col.update_one({"_id": c["_id"]}, {"$set": {"items": items}, "$addToSet": {"socios": member_id}})
        if c.get("estado") == "emitido" and c.get("numero"):
            sync_comprobante_to_payments(items, c["numero"], c.get("tipo", ""), c.get("fecha_emision", ""),
                                         c.get("empresa", ""), comprobante_id=cid, medio_pago=c.get("medio_pago", ""),
                                         fecha_pago=c.get("fecha_pago", ""))
            if any(x["estado"] != "pagado" for x in forma_pago.cuotas_de(c)):
                sync_comp_credito_to_payments(cid, "debe")


def falta_para_alta(pagos: dict | None) -> list[str]:
    """Lo que falta para darle de alta (decisión del usuario, 2026-12-29): su cuota de ingreso y su primera cuota anual,
    cada una con su comprobante emitido, juntas o por separado. Una factura al crédito ya emitida cuenta. Vacío = listo."""
    faltan = []
    for k, nombre in (("ingreso", "su cuota de ingreso"), ("anual", "su primera cuota anual")):
        x = (pagos or {}).get(k)
        if not x:
            faltan.append(nombre)
        elif x["estado"] == "borrador":
            faltan.append(f"emitir el comprobante de {nombre}")
    return faltan


def alta_postulante_como_socio(postulante_id: str, periodo_actual: str | None, usuario: str, sin_pago: bool = False,
                               fecha_ingreso: str = "") -> str:
    """Único paso que crea al socio: solo desde «Aprobado» y con sus dos pagos completos (`falta_para_alta`; `sin_pago` = el
    equipo decide darle de alta igual y queda anotado). Su primera cuota anual nace pagada si ya la pagó; si no, «debe». Su fecha de ingreso es la de su convocatoria, salvo que se indique otra. Devuelve el member_id."""
    d = postulantes_col.find_one({"_id": ObjectId(postulante_id)})
    if not d:
        raise ValueError("Postulación no encontrada")
    if d.get("etapa") != "aprobado":
        raise ValueError("Primero marca la postulación como «Aprobado»")
    persona = publico_col.find_one({"_id": ObjectId(d["prospecto_id"])}, {"email": 1, "ciudad": 1, "dni": 1}) or {}
    socio = _socio_con_email(persona.get("email", ""))
    if socio:
        raise ValueError(f"Su correo ya pertenece al socio {socio.get('member_id')}")
    pagos = pagos_de_ingreso([d])[str(d["_id"])]
    faltan = falta_para_alta(pagos)
    if faltan and not sin_pago:
        raise ValueError("Antes del alta falta " + " y ".join(faltan))
    # Su categoría se fija aquí, al inscribirse, con la que decidió el equipo en la postulación (sede lima → ordinario,
    # provincia → filial): de ella sale la cuota de cada año, aunque después se mude.
    categoria = "filial" if d.get("sede") == "provincia" else "ordinario"
    # Primera cuota: la que ya pagó; si no, la elegida al darle de alta o la de su convocatoria
    from webapp import convocatorias
    conv = convocatorias.por_id(d.get("convocatoria_id") or "") or {}
    primera = (pagos["anual"] or {}).get("periodo") or periodo_actual or conv.get("periodo_cuota") or None
    fecha_ingreso = convocatorias.fecha_iso(fecha_ingreso) or conv.get("fecha_ingreso") or ""
    if not fecha_ingreso:
        raise ValueError("Falta su fecha de ingreso: ponla en su ficha de postulante o en el Cronograma de su convocatoria")
    mid = convert_prospecto_to_member(d["prospecto_id"], primera, cerrar_postulacion=False,
                                      ubicacion=departamento_de(persona.get("ciudad")), categoria=categoria, cuota_desde=primera,
                                      fecha_ingreso=fecha_ingreso, dni=_dni_de_postulante(d, persona) or _otro_documento_de_postulante(d))
    # Desde aquí ya es socio: primero se cierra la postulación, así un error al unir pagos no permite otra alta
    detalle = mid + (" · sin completar: " + " y ".join(faltan) if faltan else "")
    postulantes_col.update_one({"_id": d["_id"]}, {
        "$set": {"etapa": "socio", "etapa_desde": datetime.now(timezone.utc), "member_id": mid, "proxima_accion": "",
                 "fecha_seguimiento": "", "updated_at": datetime.now(timezone.utc)},
        "$push": {"historial": _hist("alta como socio", usuario, detalle)},
    })
    pi = d.get("pago_ingreso") or {}
    anual_web = next((i for i in pi.get("items") or [] if i.get("concepto") == "anual"), None)
    if anual_web:   # pagó en la página web y el equipo (o Niubiz) lo confirmó: su primera cuota nace pagada (R3)
        update_payment(get_or_create_payment(mid, anual_web["periodo"]), estado="pagado",
                       fecha_pago=anual_web.get("fecha_pago") or pi.get("fecha_pago") or None,
                       medio=anual_web.get("medio") or pi.get("medio") or None,
                       pagado_por="Pago de ingreso (web)")
    _unir_comprobantes_de_ingreso(postulante_id, mid)
    return mid


def _otro_documento_de_postulante(d: dict) -> str:
    """Carné de extranjería o pasaporte declarado en su solicitud de la página web."""
    sol = ((d.get("web") or {}).get("solicitud") or {})
    return sol.get("numero_documento") or "" if sol.get("tipo_documento") in ("ce", "pasaporte") else ""


def _dni_de_postulante(d: dict, persona: dict) -> str:
    sol = ((d.get("web") or {}).get("solicitud") or {})
    for dni in (persona.get("dni"), sol.get("numero_documento") if sol.get("tipo_documento") == "dni" else ""):
        if _re.fullmatch(r"\d{8}", str(dni or "").strip()):
            return str(dni).strip()
    return ""


# «Qué toca hoy» en Postulantes. Se calcula sobre las postulaciones abiertas (son pocas) y cada clave
# sirve también de filtro (`accion=`). Las etapas son lógica (catalogos.ETAPAS_POSTULANTE).
ACCIONES_POSTULANTE = {
    "responder":  ("Esperan respuesta", "La persona escribió último y nadie le respondió", "red"),
    "alta":       ("Listos para dar de alta", "Aprobados con su cuota de ingreso y su primera cuota anual ya facturadas", "green"),
    "cuota_anual": ("Falta su primera cuota anual", "Ya pagaron su cuota de ingreso: cuando paguen la anual, factúrala y dales de alta", "amber"),
    "emitir":     ("Comprobante por emitir", "Su pago está en un borrador de Comprobantes", "amber"),
    "sin_dni":    ("Falta su DNI", "Aprobados: su boleta y su alta lo necesitan", "amber"),
    "sin_convocatoria": ("Aprobado sin convocatoria", "De ella salen su fecha de ingreso y su primera cuota", "amber"),
    "entrevista": ("Programar entrevista", "En evaluación y sin fecha de entrevista", "green"),
    "vencido":    ("Seguimiento vencido", "La fecha de seguimiento ya pasó", "red"),
    "sin_contacto": ("Sin respuesta hace más de 7 días", "Están postulando e IPIDET escribió último", "amber"),
}
DIAS_SIN_CONTACTO = 7


def acciones_de_postulante(d: dict) -> set:
    """Qué toca con esta postulación (claves de ACCIONES_POSTULANTE). Necesita la última comunicación."""
    if not d.get("abierta"):
        return set()
    uc = d.get("ultima_comunicacion") or {}
    a = set()
    if uc.get("por_responder"):
        a.add("responder")
    elif d.get("etapa") != "consulta" and uc.get("de") == "ipidet" and (d.get("dias_sin_comunicacion") or 0) > DIAS_SIN_CONTACTO:
        a.add("sin_contacto")
    ing = d.get("ingreso") or {}
    if d.get("etapa") == "aprobado":
        if not falta_para_alta(ing):
            a.add("alta")
        elif ing.get("ingreso") and not ing.get("anual"):
            a.add("cuota_anual")
        if not (_dni_de_postulante(d, d.get("persona") or {}) or _otro_documento_de_postulante(d)):
            a.add("sin_dni")
        if not d.get("convocatoria_id"):
            a.add("sin_convocatoria")
    if any((ing.get(k) or {}).get("estado") == "borrador" for k in CONCEPTOS_INGRESO):
        a.add("emitir")
    if d.get("etapa") == "evaluacion" and not d.get("entrevista_fecha") \
            and not ((d.get("requisitos") or {}).get("entrevista") or {}).get("hecho"):
        a.add("entrevista")
    if d.get("seguimiento_estado") == "vencido":
        a.add("vencido")
    return a


def tablero_postulantes(docs: list | None = None) -> dict:
    """Contadores de «Qué toca hoy» y, de quienes reúnen requisitos, cuántos aún no cumplen cada uno.
    `docs`: las postulaciones abiertas ya leídas (la lista sin filtros), para no volver a consultarlas."""
    if docs is None:
        docs, _, _ = get_postulantes(etapa="abiertas", per_page=1000)
    cuenta = {k: 0 for k in ACCIONES_POSTULANTE}
    faltan: dict = {}
    for d in docs:
        for k in d["acciones"]:
            cuenta[k] += 1
        if d.get("etapa") == "documentos":
            for r in d["req_detalle"]:
                if not r["hecho"]:
                    faltan.setdefault(r["id"], {"corto": r["corto"], "label": r["label"], "n": 0})["n"] += 1
    return {"acciones": cuenta, "faltan": faltan}


def convert_prospecto_to_member(prospecto_id: str, periodo_actual: str | None = None,
                                cerrar_postulacion: bool = True, ubicacion: str | None = None,
                                categoria: str = "", cuota_desde: str | None = None, dni: str = "",
                                fecha_ingreso: str = "") -> str:
    """Crea un socio desde el prospecto y lo marca como convertido. Devuelve el member_id.
    Si tiene una postulación abierta, queda cerrada como «Ya es socio»."""
    p = publico_col.find_one({"_id": ObjectId(prospecto_id)})
    if not p:
        raise ValueError("Prospecto no encontrado")
    if p.get("member_id"):
        return p["member_id"]
    socio = _socio_con_email(p.get("email", ""))
    if socio:
        raise ValueError(f"Su correo ya pertenece al socio {socio.get('member_id')}")
    # La ciudad de Público es texto libre: solo pasa a la ficha si es un departamento (una ciudad como «Trujillo» se
    # leería como extranjero y cobraría la cuota de Lima). Si no, queda sin ubicación y se anota para completarla.
    ciudad = (p.get("ciudad") or "").strip()
    if ubicacion is None:
        ubicacion = departamento_de(ciudad)
    abierta = postulacion_abierta(prospecto_id) if cerrar_postulacion else None
    if not categoria and abierta:
        categoria = "filial" if abierta.get("sede") == "provincia" else "ordinario"   # la sede que decidió el equipo
    if not fecha_ingreso and abierta:
        from webapp import convocatorias
        fecha_ingreso = (convocatorias.por_id(abierta.get("convocatoria_id") or "") or {}).get("fecha_ingreso") or ""
    mid = create_member(
        apellidos      = p.get("apellido") or "",
        nombres        = p.get("nombre") or "",
        titulo         = p.get("titulo") or "",
        email          = p.get("email") or "",
        celular        = p.get("celular") or "",
        centro_trabajo = p.get("empresa") or "",
        ubicacion      = ubicacion,
        notas          = p.get("notas") or "",
        periodo_actual = periodo_actual,
        categoria      = categoria,
        cuota_desde    = cuota_desde,
        fecha_ingreso  = fecha_ingreso,
        dni            = dni or p.get("dni") or "",
    )
    if ciudad and not ubicacion:
        add_comentario(mid, f"En Público figuraba la ciudad «{ciudad}», que no es un departamento: elige su departamento "
                            "(o el país) en «Editar»" + ("." if categoria else " y define su categoría en «Categoría»."))
    for e in p.get("emails_alternos") or []:
        if not _socio_con_email(e):      # sus otros correos también abren su cuenta de socio
            try:
                add_email(mid, e)
            except ValueError as exc:    # el alta no se detiene por un correo de más
                add_comentario(mid, f"No se agregó su otro correo: {exc}")
    update_prospecto(prospecto_id, {"estado": "convertido", "member_id": mid})
    if cerrar_postulacion:
        if abierta:
            postulantes_col.update_one({"_id": abierta["_id"]}, {
                "$set": {"etapa": "socio", "etapa_desde": datetime.now(timezone.utc), "member_id": mid,
                         "updated_at": datetime.now(timezone.utc)},
                "$push": {"historial": _hist("alta como socio", "equipo", f"{mid} · convertido desde Público")},
            })
    return mid


# ── Redes Sociales ────────────────────────────────────────────────────────────

PLATAFORMAS_CONFIG = {
    "linkedin":  {"label": "LinkedIn",  "color": "#0A66C2"},
    "youtube":   {"label": "YouTube",   "color": "#FF0000"},
    "tiktok":    {"label": "TikTok",    "color": "#010101"},
    "instagram": {"label": "Instagram", "color": "#C13584"},
}

TIPOS_CONTENIDO_REDES = [
    "video", "imagen", "carrusel", "reel", "short", "artículo", "historia", "otro",
]

ESTADOS_CRONOGRAMA = ["borrador", "programado", "publicado", "archivado", "cancelado"]


def get_redes_cuentas(solo_activas: bool = False) -> list:
    q = {"activo": True} if solo_activas else {}
    docs = list(redes_cuentas_col.find(q).sort("plataforma", 1))
    return _clean(docs)


def create_red_cuenta(plataforma: str, nombre: str, url: str, handle: str = "") -> str:
    doc = {
        "plataforma": plataforma,
        "nombre":     nombre,
        "handle":     handle,
        "url":        url,
        "activo":     True,
        "created_at": datetime.now(timezone.utc),
    }
    return str(redes_cuentas_col.insert_one(doc).inserted_id)


def update_red_cuenta(cuenta_id: str, fields: dict) -> None:
    redes_cuentas_col.update_one({"_id": ObjectId(cuenta_id)}, {"$set": fields})


def delete_red_cuenta(cuenta_id: str) -> None:
    redes_cuentas_col.delete_one({"_id": ObjectId(cuenta_id)})


def save_red_metrica(cuenta_id: str, plataforma: str, seguidores: int,
                     siguiendo: int = None, posts_total: int = None,
                     views_total: int = None, likes_total: int = None) -> None:
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = {
        "cuenta_id":   cuenta_id,
        "plataforma":  plataforma,
        "fecha":       hoy,
        "seguidores":  seguidores,
        "siguiendo":   siguiendo,
        "posts_total": posts_total,
        "views_total": views_total,
        "likes_total": likes_total,
        "created_at":  datetime.now(timezone.utc),
    }
    redes_metricas_col.replace_one({"cuenta_id": cuenta_id, "fecha": hoy}, doc, upsert=True)


def get_redes_metricas_latest() -> list:
    """Último snapshot + anterior por cada cuenta (para las tarjetas del dashboard)."""
    cuentas = get_redes_cuentas()
    result = []
    for c in cuentas:
        cid = c["_id"]
        actual = redes_metricas_col.find_one({"cuenta_id": cid}, sort=[("fecha", -1)])
        anterior = None
        if actual:
            anterior = redes_metricas_col.find_one(
                {"cuenta_id": cid, "fecha": {"$lt": actual["fecha"]}},
                sort=[("fecha", -1)],
            )
        result.append({
            **c,
            "metrica_actual":   _clean(actual)   if actual   else None,
            "metrica_anterior": _clean(anterior)  if anterior else None,
        })
    return result


def get_redes_metricas_historico() -> dict:
    """Serie temporal agrupada por cuenta — últimos 16 snapshots, para Chart.js."""
    cuentas = get_redes_cuentas(solo_activas=True)
    out: dict = {}
    for c in cuentas:
        cid = c["_id"]
        docs = list(redes_metricas_col.find({"cuenta_id": cid}).sort("fecha", -1).limit(16))
        docs.reverse()
        out[cid] = {
            "plataforma": c["plataforma"],
            "nombre":     c["nombre"],
            "fechas":     [d["fecha"] for d in docs],
            "seguidores": [d.get("seguidores") or 0 for d in docs],
        }
    return out


def get_redes_posts(plataforma: str = "", tipo: str = "", search: str = "",
                    page: int = 1, per_page: int = 50):
    q: dict = {}
    if plataforma:
        q["plataforma"] = plataforma
    if tipo:
        q["tipo"] = tipo
    if search:
        q["$or"] = [
            {"titulo":     {"$regex": _re.escape(search), "$options": "i"}},
            {"descripcion":{"$regex": _re.escape(search), "$options": "i"}},
        ]
    total = redes_posts_col.count_documents(q)
    skip = (page - 1) * per_page
    docs = list(redes_posts_col.find(q).sort("fecha_publicacion", -1).skip(skip).limit(per_page))
    return _clean(docs), total


def create_red_post(cuenta_id: str, plataforma: str, url: str, tipo: str,
                    titulo: str, fecha_publicacion: str, descripcion: str = "",
                    metrics: dict = None) -> str:
    m = metrics or {}
    now = datetime.now(timezone.utc)
    doc = {
        "cuenta_id":        cuenta_id,
        "plataforma":       plataforma,
        "url":              url,
        "tipo":             tipo,
        "titulo":           titulo,
        "descripcion":      descripcion,
        "fecha_publicacion":fecha_publicacion,
        "views":            m.get("views"),
        "likes":            m.get("likes"),
        "comentarios":      m.get("comentarios"),
        "compartidos":      m.get("compartidos"),
        "guardados":        m.get("guardados"),
        "alcance":          m.get("alcance"),
        "impresiones":      m.get("impresiones"),
        "snapshots":        [],
        "created_at":       now,
        "updated_at":       now,
    }
    return str(redes_posts_col.insert_one(doc).inserted_id)


def update_red_post(post_id: str, fields: dict) -> None:
    fields["updated_at"] = datetime.now(timezone.utc)
    redes_posts_col.update_one({"_id": ObjectId(post_id)}, {"$set": fields})


def delete_red_post(post_id: str) -> None:
    redes_posts_col.delete_one({"_id": ObjectId(post_id)})


def get_cronograma(plataforma: str = "", estado: str = "", search: str = "",
                   fecha_desde: str = "", fecha_hasta: str = "") -> list:
    q: dict = {}
    if plataforma:
        q["plataforma"] = plataforma
    if estado:
        q["estado"] = estado
    if search:
        q["$or"] = [
            {"titulo":     {"$regex": _re.escape(search), "$options": "i"}},
            {"descripcion":{"$regex": _re.escape(search), "$options": "i"}},
        ]
    if fecha_desde or fecha_hasta:
        fq: dict = {}
        if fecha_desde:
            fq["$gte"] = fecha_desde
        if fecha_hasta:
            fq["$lte"] = fecha_hasta
        q["fecha_planificada"] = fq
    docs = list(redes_cronograma_col.find(q).sort("fecha_planificada", 1))
    return _clean(docs)


def create_cronograma_item(plataforma: str, titulo: str, descripcion: str,
                            tipo_contenido: str, fecha_planificada: str,
                            hora_planificada: str = "", estado: str = "borrador",
                            responsable: str = "", notas: str = "",
                            cuenta_id: str = "") -> str:
    now = datetime.now(timezone.utc)
    doc = {
        "plataforma":        plataforma,
        "cuenta_id":         cuenta_id or None,
        "titulo":            titulo,
        "descripcion":       descripcion,
        "tipo_contenido":    tipo_contenido,
        "fecha_planificada": fecha_planificada,
        "hora_planificada":  hora_planificada or None,
        "estado":            estado,
        "responsable":       responsable,
        "notas":             notas,
        "post_id":           None,
        "created_at":        now,
        "updated_at":        now,
    }
    return str(redes_cronograma_col.insert_one(doc).inserted_id)


def update_cronograma_item(item_id: str, fields: dict) -> None:
    fields["updated_at"] = datetime.now(timezone.utc)
    redes_cronograma_col.update_one({"_id": ObjectId(item_id)}, {"$set": fields})


def delete_cronograma_item(item_id: str) -> None:
    redes_cronograma_col.delete_one({"_id": ObjectId(item_id)})


# ── Índices MongoDB ───────────────────────────────────────────────────────────

def _ensure_indexes() -> None:
    """Crea índices en startup. Idempotente. Cada uno por separado: si uno falla (por ejemplo, un
    único con datos duplicados), los demás se crean igual y el fallo queda en el log."""
    from pymongo import ASCENDING as A, DESCENDING as D
    indices = [
        (members_col, [("member_id", A)], {"unique": True}),
        (_db.members_fotos, [("member_id", A)], {"unique": True}),
        (members_col, [("emails.email", A)], {}),
        (members_col, [("asistente.email", A)], {"sparse": True}),      # quién gestiona los temas de un socio
        (members_col, [("apellidos", A)], {}),
        (members_col, [("estado", A)], {}),
        (members_col, [("dni", A)], {"sparse": True}),                 # XML de boletas, búsqueda
        (payments_col, [("member_id", A), ("periodo", A)], {"unique": True}),
        (payments_col, [("periodo", A), ("estado", A)], {}),           # Cobranzas y conteos por período
        (payments_col, [("estado", A)], {}),
        (payments_col, [("empresa_id", A)], {}),
        (payments_col, [("comprobante_id", A)], {}),
        (comprobantes_col, [("numero", A)], {}),
        (companies_col, [("ruc", A)], {"unique": True, "partialFilterExpression": {"ruc": {"$gt": ""}}}),  # el RUC es su DNI
        (comprobantes_col, [("fecha_emision", D)], {}),
        (comprobantes_col, [("empresa_id", A)], {}),
        (comprobantes_col, [("items.payment_id", A)], {}),             # ficha del socio (pago → comprobantes)
        (comprobantes_col, [("estado", A), ("tipo", A)], {}),          # borradores (pre_registrado)
        (publico_col, [("email", A)], {"unique": True}),
        (publico_col, [("estado", A)], {}),
        (publico_col, [("emails_alternos", A)], {"sparse": True}),
        (publico_col, [("created_at", D)], {}),
        (publico_col, [("tags", A)], {}),
        (publico_col, [("zoom_eventos.evento_id", A)], {}),            # segmentos por evento
        (postulantes_col, [("prospecto_id", A)], {}),
        (postulantes_col, [("etapa", A)], {}),
        (comprobantes_col, [("items.postulante_id", A)], {"sparse": True}),   # pagos de ingreso de un postulante
        (postulantes_col, [("convocatoria_id", A), ("etapa", A)], {}),
        (_db.convocatorias, [("anio", A)], {}),
        (redes_metricas_col, [("cuenta_id", A), ("fecha", A)], {"unique": True}),
        (redes_posts_col, [("plataforma", A)], {}),
        (redes_posts_col, [("fecha_publicacion", D)], {}),
        (redes_cronograma_col, [("fecha_planificada", A)], {}),
        (redes_cronograma_col, [("estado", A)], {}),
        (faqs_col, [("active", A)], {}),
        (_db.faqs_chat, [("usuario", A), ("fecha", A)], {}),
        (eventos_col, [("fecha", D)], {}),
        (eventos_col, [("inscritos.member_id", A)], {}),               # eventos de un socio
        (eventos_col, [("zoom_registrants.member_id", A)], {}),
        (comunicaciones_col, [("fecha_envio", D)], {}),
        (_db.consejo_directivo, [("member_id", A)], {}),
    ]
    # Crear 39 índices son 39 viajes a Atlas (~8 s por arranque). Si la lista no cambió desde la última
    # vez que todos se crearon bien, no se repite; si un índice falla, se reintenta en el próximo arranque.
    import hashlib
    huella = hashlib.md5(repr([(c.name, k, o) for c, k, o in indices]).encode()).hexdigest()
    marca = _db.config.find_one({"_id": "indices_db"}, {"huella": 1}) or {}
    if marca.get("huella") == huella:
        return
    todos_bien = True
    for col, claves, opciones in indices:
        try:
            col.create_index(claves, background=True, **opciones)
        except Exception as e:  # noqa: BLE001
            todos_bien = False
            print(f"[db] Aviso: no se pudo crear el índice {col.name}.{claves}: {e}")
    if todos_bien:
        _db.config.update_one({"_id": "indices_db"},
                              {"$set": {"huella": huella, "fecha": datetime.now(timezone.utc)}}, upsert=True)


try:
    _ensure_indexes()
except Exception as _idx_err:  # sin conexión al arrancar: se reintenta en el próximo inicio
    print(f"[db] Warning: no se pudieron crear índices: {_idx_err}")


# ── Alianzas ──────────────────────────────────────────────────────────────────

alianzas_col = _db.alianzas
alianzas_corridas_col = _db.alianzas_corridas


def _sin_acentos(texto: str) -> str:
    return "".join(c for c in _unicodedata.normalize("NFD", texto or "") if _unicodedata.category(c) != "Mn")


def _clave_alianza(nombre: str) -> str:
    return _re.sub(r"[^a-z0-9]+", " ", _sin_acentos(nombre).lower()).strip()


_CORRIDAS = {"alianzas": "alianzas_corridas", "ponentes": "ponentes_corridas"}


def registrar_corrida(tipo: str, extra: dict | None = None) -> str:
    """Historial de importaciones hechas desde Claude Code (investigacion.py)."""
    doc = {"estado": "en_curso", "origen": "claude_code", "inicio": datetime.now(timezone.utc), **(extra or {})}
    return str(_db[_CORRIDAS[tipo]].insert_one(doc).inserted_id)


def cerrar_corrida(tipo: str, corrida_id: str, resultado: dict) -> None:
    _db[_CORRIDAS[tipo]].update_one({"_id": ObjectId(corrida_id)}, {"$set": {
        "estado": "completada", "fin": datetime.now(timezone.utc),
        "resultado": {k: v for k, v in resultado.items() if k not in ("aceptadas", "aceptados")}}})
    catalogos.invalidar()


def get_corridas_alianzas(limite: int = 8) -> list:
    docs = list(alianzas_corridas_col.find().sort("inicio", -1).limit(limite))
    for d in docs:
        d["_id"] = str(d["_id"])
    return docs


def get_alianzas_nombres() -> list:
    return list(alianzas_col.find({}, {"_id": 0, "nombre": 1, "estado": 1}).sort("nombre", 1))


def _buscar_alianza_existente(clave: str, siglas: str, dominio: str) -> dict | None:
    condiciones: list = [{"clave": clave}]
    if len(siglas) >= 3:
        condiciones.append({"siglas": {"$regex": f"^{_re.escape(siglas)}$", "$options": "i"}})
    if dominio:
        condiciones.append({"dominio": dominio})
    return alianzas_col.find_one({"$or": condiciones})


def guardar_propuesta_alianza(doc: dict, corrida_id: str) -> str:
    """Devuelve "nueva", "actualizada" o "ignorada". Nunca pisa el estado ni las notas del equipo."""
    ahora = datetime.now(timezone.utc)
    clave = _clave_alianza(doc["nombre"])
    novedad = doc.pop("novedad", "")
    previa = _buscar_alianza_existente(clave, doc.get("siglas", ""), doc.get("dominio", ""))
    if not previa:
        try:
            alianzas_col.insert_one({**doc, "clave": clave, "origen": "busqueda", "estado": "nueva",
                                     "puntaje": doc["afinidad"] + doc["impacto"] + doc["viabilidad"],
                                     "responsable": "", "notas": "", "fecha_seguimiento": "", "novedades": [],
                                     "corrida_id": corrida_id, "created_at": ahora, "updated_at": ahora})
        except DuplicateKeyError:
            return "ignorada"
        return "nueva"
    if previa.get("estado") == "descartada" or not novedad:
        return "ignorada"
    fuentes = {f["url"]: f for f in previa.get("fuentes", []) + doc.get("fuentes", [])}
    cambios = {"fuentes": list(fuentes.values())[:15], "updated_at": ahora}
    if previa.get("estado") == "nueva":
        for campo in ("que_hace", "por_que_importante", "por_que_estrategica", "como_colaborar", "primer_paso",
                      "riesgos", "afinidad", "impacto", "viabilidad"):
            cambios[campo] = doc[campo]
        cambios["puntaje"] = doc["afinidad"] + doc["impacto"] + doc["viabilidad"]
    alianzas_col.update_one({"_id": previa["_id"]}, {
        "$set": cambios,
        "$push": {"novedades": {"$each": [{"fecha": ahora, "texto": novedad, "corrida_id": corrida_id}], "$position": 0}},
    })
    return "actualizada"


def get_alianzas(search: str = "", tipo: str = "", ambito: str = "", estado: str = "", orden: str = "puntaje") -> list:
    query: dict = {}
    if search.strip():
        rx = {"$regex": _re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"nombre": rx}, {"siglas": rx}, {"pais": rx}, {"que_hace": rx},
                        {"por_que_importante": rx}, {"por_que_estrategica": rx}]
    if tipo:
        query["tipo"] = tipo
    if ambito:
        query["ambito"] = ambito
    query["estado"] = estado if estado else {"$ne": "descartada"}
    campo = "created_at" if orden == "recientes" else "puntaje"
    docs = list(alianzas_col.find(query).sort([(campo, -1), ("nombre", 1)]))
    for d in docs:
        d["_id"] = str(d["_id"])
    _agregar_socios_vinculados(docs)
    return docs


# ── Coincidencia de instituciones con el centro de trabajo de los socios ──────
# El centro de trabajo se escribe a mano («PRICEWATERHOUSECOOPERS S.Civil…», «PWC»), así que
# se compara el núcleo del nombre, sin forma legal, y se suman las variantes de /empresas
# (nombre comercial y razón social). Para que «PwC» y «PricewaterhouseCoopers» coincidan,
# la empresa debe tener su razón social cargada en /empresas.

_FORMAS_LEGALES = {"de", "del", "la", "las", "los", "el", "y", "e", "and", "en", "sa", "sac", "saa", "srl", "sas",
                   "ltda", "eirl", "scrl", "cscrl", "escrl", "inc", "llc", "civil", "sociedad", "comercial",
                   "responsabilidad", "limitada", "anonima", "cerrada", "abierta", "asesores", "consultores",
                   "empresariales", "tributarios", "legales", "peru"}
_GENERICOS_INSTITUCION = {"universidad", "estudio", "estudios", "grupo", "banco", "instituto", "ministerio",
                          "colegio", "asociacion", "firma", "abogados", "abogado", "consultora", "consultoria",
                          "auditores", "auditoria", "contadores", "contador", "empresa", "asesoria", "practica",
                          "privada", "publica", "independiente", "particular", "ninguno", "ninguna", "otro", "otros"}


def _nucleos(texto: str) -> list:
    """Núcleo de cada parte del nombre: «Tribunal Fiscal - MEF» da {tribunal, fiscal} y {mef}."""
    salida = []
    for parte in _re.split(r"[()/,;|]| - ", texto or ""):
        n = frozenset(t for t in _clave_alianza(parte).split() if len(t) > 1 and t not in _FORMAS_LEGALES)
        if n and not n <= _GENERICOS_INSTITUCION and n not in salida:
            salida.append(n)
    return salida


def _coinciden(a: frozenset, b: frozenset) -> bool:
    menor, mayor = (a, b) if len(a) <= len(b) else (b, a)
    return menor <= mayor and len(menor) * 2 >= len(mayor)


def _variantes_empresas() -> list:
    salida = []
    for c in companies_col.find({}, {"nombre": 1, "razon_social": 1}):
        variantes = set(_nucleos(c.get("nombre") or "")) | set(_nucleos(c.get("razon_social") or ""))
        if variantes:
            salida.append(variantes)
    return salida


def _socios_con_centro() -> list:
    socios = []
    for m in members_col.find({"estado": {"$ne": "retirar"}, "centro_trabajo": {"$nin": [None, ""]}},
                              {"member_id": 1, "apellidos": 1, "nombres": 1, "centro_trabajo": 1, "linkedin": 1}):
        socios.append({"member_id": m["member_id"], "linkedin": m.get("linkedin") or "",
                       "nombre": f"{m.get('nombres', '')} {m.get('apellidos', '')}".strip(),
                       "nucleos": _nucleos(m["centro_trabajo"])})
    return socios


def _socios_de_institucion(textos: list, socios: list, empresas: list) -> list:
    buscados = set()
    for texto_ in textos:
        for n in _nucleos(texto_):
            buscados.add(n)
            for variantes in empresas:
                if any(_coinciden(n, v) for v in variantes):
                    buscados |= variantes
    return [s for s in socios if any(_coinciden(a, b) for a in s["nucleos"] for b in buscados)]


def _agregar_socios_vinculados(alianzas: list) -> None:
    """Socios cuyo centro de trabajo coincide: son el contacto natural para acercarse a la institución."""
    if not alianzas:
        return
    socios, empresas = _socios_con_centro(), _variantes_empresas()
    for a in alianzas:
        a["socios_vinculados"] = [
            {"member_id": s["member_id"], "nombre": s["nombre"], "linkedin": s["linkedin"]}
            for s in _socios_de_institucion([a.get("nombre", ""), a.get("siglas", "")], socios, empresas)
        ]


def contar_alianzas_por_estado() -> dict:
    return {d["_id"]: d["n"] for d in alianzas_col.aggregate([{"$group": {"_id": "$estado", "n": {"$sum": 1}}}])}


def crear_alianza_manual(nombre: str, tipo: str, ambito: str, pais: str, web: str,
                         por_que_importante: str, por_que_estrategica: str) -> str:
    """Devuelve "" si se creó, o un mensaje si la institución ya está registrada."""
    nombre = nombre.strip()
    clave = _clave_alianza(nombre)
    if not clave:
        return "El nombre es obligatorio."
    web = web.strip()
    if web and not _re.match(r"^https?://", web, _re.I):
        web = "https://" + web
    host = (_urlsplit(web).hostname or "").lower().removeprefix("www.") if web else ""
    if _buscar_alianza_existente(clave, "", host):
        return f"{nombre} ya está registrada."
    ahora = datetime.now(timezone.utc)
    alianzas_col.insert_one({
        "nombre": nombre, "clave": clave, "siglas": "", "tipo": tipo, "ambito": ambito, "pais": pais.strip(),
        "web": web if host else "", "dominio": host, "que_hace": "", "por_que_importante": por_que_importante.strip(),
        "por_que_estrategica": por_que_estrategica.strip(), "como_colaborar": [], "primer_paso": "", "riesgos": "",
        "fuentes": [], "origen": "manual", "estado": "en_evaluacion", "puntaje": 0, "responsable": "", "notas": "",
        "fecha_seguimiento": "", "novedades": [], "created_at": ahora, "updated_at": ahora,
    })
    catalogos.invalidar()
    return ""


def actualizar_seguimiento_alianza(alianza_id: str, estado: str, responsable: str,
                                   fecha_seguimiento: str, notas: str) -> None:
    if estado not in catalogos.ESTADOS_ALIANZA:
        raise ValueError("Estado no válido")
    alianzas_col.update_one({"_id": ObjectId(alianza_id)}, {"$set": {
        "estado": estado, "responsable": responsable.strip(), "fecha_seguimiento": fecha_seguimiento.strip(),
        "notas": notas.strip(), "updated_at": datetime.now(timezone.utc)}})
    catalogos.invalidar()


# ── Ponentes ──────────────────────────────────────────────────────────────────

ponentes_col = _db.ponentes
ponentes_corridas_col = _db.ponentes_corridas
_ESTADOS_PONENTE_CERRADOS = ("descartado", "no_disponible")
_CAMPOS_ANALISIS_PONENTE = ("cargo", "institucion", "pais", "ambito", "temas", "por_que_relevante", "trayectoria",
                            "charlas_posibles", "canal_contacto", "linkedin", "perfil_url",
                            "es_funcionario_publico", "consideraciones", "relevancia", "prestigio", "viabilidad")


def get_corridas_ponentes(limite: int = 8) -> list:
    docs = list(ponentes_corridas_col.find().sort("inicio", -1).limit(limite))
    for d in docs:
        d["_id"] = str(d["_id"])
    return docs


def _hoy_lima() -> str:
    return (datetime.now(timezone.utc) - _timedelta(hours=5)).strftime("%Y-%m-%d")


def get_eventos_proximos_lista(limite: int = 12) -> list:
    docs = eventos_col.find({"fecha": {"$gte": _hoy_lima()}, "estado": {"$ne": "cancelado"}},
                            {"titulo": 1, "fecha": 1}).sort("fecha", 1).limit(limite)
    return [{"_id": str(d["_id"]), "titulo": d.get("titulo", ""), "fecha": d.get("fecha", "")} for d in docs]


def _asistencia_eventos(match: dict) -> list:
    registrantes = {"$ifNull": ["$zoom_registrants", []]}
    return list(eventos_col.aggregate([
        {"$match": match},
        {"$project": {"titulo": 1, "fecha": 1, "expositores.ponente_id": 1,
                      "inscritos": {"$size": registrantes},
                      "asistentes": {"$size": {"$filter": {"input": registrantes,
                                                            "cond": {"$eq": ["$$this.asistio", True]}}}}}},
    ]))


def get_contexto_ponentes() -> dict:
    """Lo que Claude necesita saber para buscar. No incluye datos de socios."""
    asistencia = [e for e in _asistencia_eventos({"zoom_registrants.0": {"$exists": True}}) if e["inscritos"]]
    asistencia.sort(key=lambda e: e["asistentes"] / e["inscritos"], reverse=True)
    buscados = list(ponentes_col.find({"origen": "busqueda"}, {"nombre": 1, "estado": 1}))
    return {
        "proximos": get_eventos_proximos_lista(8),
        "asistencia": asistencia[:10],
        "instituciones": [a["nombre"] for a in alianzas_col.find({"estado": {"$ne": "descartada"}}, {"nombre": 1})],
        "registrados": [p["nombre"] for p in buscados if p.get("estado") not in _ESTADOS_PONENTE_CERRADOS],
        "descartados": [p["nombre"] for p in buscados if p.get("estado") in _ESTADOS_PONENTE_CERRADOS],
    }


def guardar_propuesta_ponente(doc: dict, corrida_id: str, evento: dict | None = None) -> str:
    """Devuelve "nuevo", "actualizado" o "ignorado". Nunca pisa etapa, responsable ni notas."""
    ahora = datetime.now(timezone.utc)
    clave = _clave_alianza(doc["nombre"])
    novedad = doc.pop("novedad", "")
    relacion = doc.pop("relacion_evento", "")
    sugerencia = ({"evento_id": evento["_id"], "evento_titulo": evento.get("titulo", ""), "motivo": relacion,
                   "fecha": ahora} if evento else None)
    puntaje = doc["relevancia"] + doc["prestigio"] + doc["viabilidad"]
    previa = ponentes_col.find_one({"clave": clave})
    if not previa:
        try:
            ponentes_col.insert_one({**doc, "clave": clave, "origen": "busqueda", "estado": "nuevo",
                                     "puntaje": puntaje, "responsable": "", "notas": "", "fecha_seguimiento": "",
                                     "novedades": [], "sugerencias": [sugerencia] if sugerencia else [],
                                     "corrida_id": corrida_id, "created_at": ahora, "updated_at": ahora})
        except DuplicateKeyError:
            return "ignorado"
        return "nuevo"
    if previa.get("estado") in _ESTADOS_PONENTE_CERRADOS:
        return "ignorado"

    cambios: dict = {}
    if previa.get("estado") == "nuevo":
        cambios = {c: doc[c] for c in _CAMPOS_ANALISIS_PONENTE}
        cambios["puntaje"] = puntaje
    else:
        # Una ficha que vino de un evento o se cargó a mano: solo se completa lo que falta.
        cambios = {c: doc[c] for c in _CAMPOS_ANALISIS_PONENTE if doc.get(c) and not previa.get(c)}
        if cambios and not previa.get("puntaje"):
            cambios["puntaje"] = puntaje
    push: dict = {}
    if sugerencia and not any(s.get("evento_id") == sugerencia["evento_id"] for s in previa.get("sugerencias", [])):
        push["sugerencias"] = sugerencia
    if novedad:
        push["novedades"] = {"$each": [{"fecha": ahora, "texto": novedad, "corrida_id": corrida_id}], "$position": 0}
    if not cambios and not push:
        return "ignorado"
    fuentes = {f["url"]: f for f in previa.get("fuentes", []) + doc.get("fuentes", [])}
    ops: dict = {"$set": {**cambios, "fuentes": list(fuentes.values())[:15], "updated_at": ahora}}
    if push:
        ops["$push"] = push
    ponentes_col.update_one({"_id": previa["_id"]}, ops)
    return "actualizado"


def _tokens(texto: str) -> set:
    return {t for t in _clave_alianza(texto).split() if len(t) > 2}


def _enriquecer_ponentes(ponentes: list) -> None:
    """Eventos en los que expuso, socios con el mismo nombre y socios de su misma institución."""
    if not ponentes:
        return
    ids = [p["_id"] for p in ponentes]
    expuso: dict = {}
    for e in _asistencia_eventos({"expositores.ponente_id": {"$in": ids}}):
        for x in e.get("expositores", []):
            if x.get("ponente_id") in ids:
                expuso.setdefault(x["ponente_id"], []).append(
                    {"evento_id": str(e["_id"]), "titulo": e.get("titulo", ""), "fecha": e.get("fecha", ""),
                     "inscritos": e["inscritos"], "asistentes": e["asistentes"]})
    socios = [{"member_id": m["member_id"], "nombre": f"{m.get('nombres', '')} {m.get('apellidos', '')}".strip(),
               "tokens": _tokens(f"{m.get('nombres', '')} {m.get('apellidos', '')}")}
              for m in members_col.find({"estado": {"$ne": "retirar"}}, {"member_id": 1, "apellidos": 1, "nombres": 1})]
    con_centro, empresas = _socios_con_centro(), _variantes_empresas()
    for p in ponentes:
        p["eventos"] = sorted(expuso.get(p["_id"], []), key=lambda e: e["fecha"], reverse=True)
        nombre = _tokens(p.get("nombre", ""))
        p["posible_socio"] = next(({"member_id": s["member_id"], "nombre": s["nombre"]} for s in socios
                                   if len(nombre) >= 2 and (nombre <= s["tokens"] or len(nombre & s["tokens"]) >= 3)), None)
        mismo = p["posible_socio"]["member_id"] if p["posible_socio"] else ""
        p["colegas"] = [{"member_id": s["member_id"], "nombre": s["nombre"]}
                        for s in _socios_de_institucion([p.get("institucion", "")], con_centro, empresas)
                        if s["member_id"] != mismo][:6]


def get_ponentes(search: str = "", estado: str = "", ambito: str = "", evento: str = "", origen: str = "",
                 orden: str = "puntaje") -> list:
    query: dict = {}
    if search.strip():
        rx = {"$regex": _re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"nombre": rx}, {"cargo": rx}, {"institucion": rx}, {"pais": rx}, {"temas": rx},
                        {"por_que_relevante": rx}, {"trayectoria": rx}]
    if ambito:
        query["ambito"] = ambito
    if evento:
        query["sugerencias.evento_id"] = evento
    if origen:
        query["origen"] = origen
    query["estado"] = estado if estado else {"$ne": "descartado"}
    campo = "created_at" if orden == "recientes" else "puntaje"
    docs = list(ponentes_col.find(query).sort([(campo, -1), ("nombre", 1)]))
    for d in docs:
        d["_id"] = str(d["_id"])
    _enriquecer_ponentes(docs)
    return docs


def contar_ponentes_por_estado() -> dict:
    return {d["_id"]: d["n"] for d in ponentes_col.aggregate([{"$group": {"_id": "$estado", "n": {"$sum": 1}}}])}


def contar_sugeridos_evento(evento_id: str) -> int:
    return ponentes_col.count_documents({"sugerencias.evento_id": evento_id, "estado": {"$ne": "descartado"}})


def registrar_ponente_desde_evento(nombre: str, cargo: str = "", institucion: str = "", linkedin: str = "",
                                   bio: str = "") -> str:
    """El expositor de un evento entra al directorio; si ya estaba, se reutiliza su ficha."""
    clave = _clave_alianza(nombre)
    if not clave:
        return ""
    previa = ponentes_col.find_one({"clave": clave}, {"_id": 1})
    if previa:
        return str(previa["_id"])
    try:
        linkedin = normalizar_linkedin(linkedin)
    except ValueError:
        linkedin = ""
    ahora = datetime.now(timezone.utc)
    try:
        return str(ponentes_col.insert_one({
            "nombre": nombre.strip(), "clave": clave, "cargo": cargo.strip(), "institucion": institucion.strip(),
            "pais": "", "ambito": "nacional", "temas": [], "por_que_relevante": "", "trayectoria": bio.strip(),
            "charlas_posibles": [], "canal_contacto": "", "linkedin": linkedin, "perfil_url": "",
            "es_funcionario_publico": False, "consideraciones": "", "relevancia": 0, "prestigio": 0, "viabilidad": 0,
            "puntaje": 0, "fuentes": [], "origen": "evento", "estado": "invitado", "responsable": "", "notas": "",
            "fecha_seguimiento": "", "novedades": [], "sugerencias": [], "created_at": ahora, "updated_at": ahora,
        }).inserted_id)
    except DuplicateKeyError:
        return str(ponentes_col.find_one({"clave": clave}, {"_id": 1})["_id"])


def crear_ponente_manual(nombre: str, cargo: str, institucion: str, pais: str, ambito: str, linkedin: str,
                         temas: str, por_que_relevante: str) -> str:
    """Devuelve "" si se creó, o el mensaje de error."""
    clave = _clave_alianza(nombre)
    if not clave:
        return "El nombre es obligatorio."
    if ponentes_col.find_one({"clave": clave}, {"_id": 1}):
        return f"{nombre.strip()} ya está en el directorio."
    try:
        linkedin = normalizar_linkedin(linkedin)
    except ValueError as exc:
        return str(exc)
    ahora = datetime.now(timezone.utc)
    ponentes_col.insert_one({
        "nombre": nombre.strip(), "clave": clave, "cargo": cargo.strip(), "institucion": institucion.strip(),
        "pais": pais.strip(), "ambito": ambito if ambito in catalogos.AMBITOS_ALIANZA else "nacional",
        "temas": [t.strip() for t in temas.split(",") if t.strip()][:8], "por_que_relevante": por_que_relevante.strip(),
        "trayectoria": "", "charlas_posibles": [], "canal_contacto": "", "linkedin": linkedin, "perfil_url": "",
        "es_funcionario_publico": False, "consideraciones": "", "relevancia": 0, "prestigio": 0, "viabilidad": 0,
        "puntaje": 0, "fuentes": [], "origen": "manual", "estado": "en_evaluacion", "responsable": "", "notas": "",
        "fecha_seguimiento": "", "novedades": [], "sugerencias": [], "created_at": ahora, "updated_at": ahora,
    })
    catalogos.invalidar()
    return ""


def actualizar_seguimiento_ponente(ponente_id: str, estado: str, responsable: str,
                                   fecha_seguimiento: str, notas: str) -> None:
    if estado not in catalogos.ESTADOS_PONENTE:
        raise ValueError("Estado no válido")
    ponentes_col.update_one({"_id": ObjectId(ponente_id)}, {"$set": {
        "estado": estado, "responsable": responsable.strip(), "fecha_seguimiento": fecha_seguimiento.strip(),
        "notas": notas.strip(), "updated_at": datetime.now(timezone.utc)}})
    catalogos.invalidar()


def agregar_ponente_a_evento(ponente_id: str, evento_id: str) -> str:
    """Lo suma como expositor por confirmar. Devuelve "" o el motivo por el que no se agregó."""
    p = ponentes_col.find_one({"_id": ObjectId(ponente_id)})
    evento = eventos_col.find_one({"_id": ObjectId(evento_id)}, {"expositores": 1, "titulo": 1})
    if not p or not evento:
        return "No se encontró el ponente o el evento."
    if any(x.get("ponente_id") == ponente_id for x in evento.get("expositores", [])):
        return f"{p['nombre']} ya está en «{evento.get('titulo', '')}»."
    add_expositor(evento_id, p["nombre"], p.get("cargo", ""), p.get("institucion", ""), p.get("linkedin", ""),
                  "", ponente_id=ponente_id)
    return ""

def confirmar_ponente_de_expositor(evento_id: str, numero: int) -> None:
    """Confirmar al expositor en el evento confirma también su ficha, salvo que ya haya expuesto."""
    evento = eventos_col.find_one({"_id": ObjectId(evento_id)}, {"expositores": 1}) or {}
    ponente_id = next((x.get("ponente_id") for x in evento.get("expositores", []) if x.get("numero") == numero), "")
    if ponente_id:
        ponentes_col.update_one({"_id": ObjectId(ponente_id), "estado": {"$in": ["nuevo", "en_evaluacion", "invitado"]}},
                                {"$set": {"estado": "confirmado", "updated_at": datetime.now(timezone.utc)}})
        catalogos.invalidar()
