"""El recorrido de cada pago, de punta a punta: lo que debe → pagado → su comprobante → en el banco.

Cobranzas, Fraccionamientos, la ficha del socio y «Por facturar» leen de aquí en qué paso está cada pago (o cada cuota de
un fraccionamiento) y qué sigue, con el enlace que lo resuelve. Solo lee y solo por llaves (R8, R16): nunca cambia un
estado. El único camino para registrar un pago es el constructor de Comprobantes (`por_facturar.enlace`)."""
import unicodedata
from datetime import date, timedelta

from bson import ObjectId

from config import catalogos
from webapp import db as pdb, por_facturar

INICIO = "2026-11-01"      # solo hacia adelante: lo que se pagó antes sin comprobante no se reclama (decisión del usuario)
TIPOS_DOC = ["boleta", "factura", "recibo"]
_CAMPOS_COMP = {"numero": 1, "tipo": 1, "estado": 1, "fecha_emision": 1, "fecha_pago": 1, "monto_total": 1, "items": 1,
                "orden_id": 1, "cuotas_credito": 1, "fecha_vencimiento": 1, "estado_credito": 1, "fecha_cobro": 1,
                "cobro_fuera_banco": 1, "cobro_pendiente": 1, "monto_acreditado": 1, "anulado_por_nc": 1, "sunat_estado": 1,
                "medio_pago": 1, "empresa": 1}
BANCO = {"conciliado": "En el banco", "fuera": "Cobrado fuera del banco", "por_cobrar": "Por cobrar",
         "sin_deposito": "Falta ligarlo con el banco", "sin_estado": "Falta cargar ese mes del banco"}


def _comprobantes(pagos: list[dict]) -> tuple[dict, dict]:
    """({(payment_id, tipo, numero): comprobante}, {comprobante_id: comprobante}), ya con su estado frente al banco."""
    from webapp import bancos, ingresos
    pids = [str(p["_id"]) for p in pagos]
    refs = {str(x["comprobante_id"]) for p in pagos for x in [p, *(p.get("cuotas") or []), *(p.get("pagos_parciales") or [])]
            if x.get("comprobante_id") and ObjectId.is_valid(str(x["comprobante_id"]))}
    if not pids:
        return {}, {}
    docs = list(pdb.comprobantes_col.find(
        {"$or": [{"items.payment_id": {"$in": pids}}, {"_id": {"$in": [ObjectId(r) for r in refs]}}],
         "estado": {"$ne": "anulado"}, "tipo": {"$in": TIPOS_DOC}}, _CAMPOS_COMP))
    emitidos = [d for d in docs if d.get("estado") != "pre_registrado"]
    if emitidos:
        bancos.marcar_en_banco(emitidos, "comprobante")
        meses = [(e["desde"], e["hasta"]) for e in bancos.estados_col.find({}, {"desde": 1, "hasta": 1})]
        depositos = ingresos.de_comprobantes([str(d["_id"]) for d in emitidos])
        for d in emitidos:
            d["_banco"] = bancos.estado_cobro(d, meses)
            d["_operaciones"] = [x["operacion"] for x in depositos.get(str(d["_id"]), [])]
    por_parte, por_id = {}, {}
    for d in docs:
        por_id[str(d["_id"])] = d
        for it in d.get("items") or []:
            if it.get("payment_id") in pids and it.get("tipo_pago") and not it.get("nc_id"):
                n = it.get("cuota_numero") if it["tipo_pago"] != "principal" else None
                por_parte[(it["payment_id"], it["tipo_pago"], n)] = d
    return por_parte, por_id


def _doc(d: dict | None, numero_texto: str = "") -> dict | None:
    if not d:
        return {"id": "", "numero": numero_texto, "tipo": "", "borrador": False, "url": "", "banco": "", "banco_texto": "",
                "operaciones": []} if numero_texto else None
    borrador, cid = d.get("estado") == "pre_registrado", str(d["_id"])
    banco = d.get("_banco") or ""
    return {"id": cid, "numero": d.get("numero") or "", "tipo": d.get("tipo") or "", "borrador": borrador,
            "fecha": d.get("fecha_emision") or "", "empresa": d.get("empresa") or "",
            "url": f"/comprobantes?estado=borradores&ver={cid}" if borrador else f"/comprobantes?search={d.get('numero') or ''}",
            "banco": banco, "banco_texto": BANCO.get(banco, ""),
            "banco_fecha": (d.get("en_banco") or {}).get("fecha") or "", "banco_estado_id": (d.get("en_banco") or {}).get("estado_id") or "",
            "operaciones": d.get("_operaciones") or []}


def _paso(texto: str, url: str = "", clase: str = "pendiente") -> dict:
    """`clase`: cobrar | hacer (toca ya) | espera (nada que hacer todavía) | listo."""
    return {"texto": texto, "url": url, "clase": clase}


def _sigue(parte: dict, reciente: bool) -> dict:
    """Qué falta en una parte (pago completo, cuota o pago parcial)."""
    c = parte["comprobante"]
    if c and c["borrador"]:
        return _paso("Emitir su comprobante", f"/comprobantes?emitir={c['id']}", "hacer")
    if not parte["pagada"]:
        return _paso("Registrar el pago", parte["cobrar"], "cobrar")
    if not c:
        return _paso("Hacer su comprobante", parte["cobrar"], "hacer") if reciente \
            else _paso("Sin comprobante (pago antiguo)", parte["cobrar"], "listo")
    if c["banco"] == "sin_deposito" and reciente:
        return _paso("Ligarlo con el banco", c["url"], "hacer")
    if c["banco"] == "sin_estado" and reciente:
        return _paso("Se verá en el banco al cargar ese mes", "", "espera")
    if c["banco"] == "por_cobrar":
        return _paso("Factura por cobrar", c["url"], "espera")
    return _paso("Completo", "", "listo")


def de_pagos(pagos: list[dict]) -> dict[str, dict]:
    """{payment_id: {vale, cobrado, saldo, partes[], siguiente, a_cargo, por_verificar, …}}. Las mismas consultas para un
    pago que para toda la lista."""
    from webapp import fraccionamiento, variables_correo
    from webapp.sitio import ordenes
    pagos = [p for p in pagos if p]
    if not pagos:
        return {}
    por_parte, por_id = _comprobantes(pagos)
    a_cargo, web = pdb.pagos_a_cargo_de_empresa(), ordenes.pagos_por_verificar()
    precios: dict = {}
    hoy = date.today().isoformat()
    out = {}
    for p in pagos:
        pid, estado = str(p["_id"]), p.get("estado")
        vale = pdb.monto_a_cobrar(p, precios)
        cuotas = sorted(p.get("cuotas") or [], key=lambda x: x.get("numero") or 0)

        def comp_de(x: dict, tipo: str, n=None) -> dict | None:
            d = por_parte.get((pid, tipo, n))
            if not d and tipo == "principal":      # un borrador que cobra una parte también espera su emisión
                d = next((k for k in [por_parte.get((pid, "parcial", None))] if k and k.get("estado") == "pre_registrado"), None)
            d = d or por_id.get(str(x.get("comprobante_id") or ""))
            return _doc(d, x.get("num_comprobante") or "")

        def parte(x: dict, tipo: str, titulo: str, monto: float, pagada: bool, n=None) -> dict:
            r = {"clave": por_facturar.clave(pid, tipo, n), "tipo": tipo, "numero": n, "titulo": titulo, "monto": round(float(monto or 0), 2),
                 "pagada": pagada, "fecha_pago": x.get("fecha_pago") or "", "fecha_venc": x.get("fecha_venc") or "",
                 "medio": x.get("medio_pago") or "", "comprobante": comp_de(x, tipo, n)}
            r["vencida"] = bool(not pagada and r["fecha_venc"] and r["fecha_venc"] < hoy)
            r["cobrar"] = por_facturar.enlace(r["clave"])
            r["sigue"] = _sigue(r, (r["fecha_pago"] or (r["comprobante"] or {}).get("fecha") or "") >= INICIO)
            return r

        partes = []
        principal = comp_de(p, "principal")
        # Un plan pagado con un solo comprobante por todo se muestra como un pago completo
        if cuotas and not (estado == "pagado" and principal and not any(c.get("comprobante_id") for c in cuotas)):
            partes = [parte(c, "cuota", f"Cuota {c.get('numero')} de {len(cuotas)}", c.get("monto"),
                            c.get("estado") == "pagado", c.get("numero")) for c in cuotas]
        else:
            partes = [parte(c, "parcial", f"Pago a cuenta {c.get('numero')}", c.get("monto"), True, c.get("numero"))
                      for c in p.get("pagos_parciales") or [] if c.get("monto")]
            a_cuenta = sum(x["monto"] for x in partes)
            if estado == "parcial":
                falta = round(max(0.0, vale - a_cuenta), 2)
                if falta:
                    partes.append(parte({}, "principal", "Lo que falta", falta, False))
            elif estado in ("debe", "pagado") and (not partes or principal):
                partes.append(parte(p, "principal", "Pago completo" if not partes else "Lo que faltaba",
                                    max(0.0, vale - a_cuenta), estado == "pagado"))
        empresa, por_verificar = pdb.a_cargo_de_empresa(p, a_cargo), web.get(pid)
        if estado in ("exonerado", "retirar"):
            siguiente = _paso("No se cobra", "", "listo")
        elif p.get("en_acuerdo"):
            siguiente = _paso("Se paga dentro de su acuerdo de pago", "", "espera")
        elif empresa:
            siguiente = _paso(f"Cobrar a {empresa['empresa'] or 'la empresa'}", f"/comprobantes?search={empresa['numero']}", "espera")
        elif por_verificar:
            siguiente = _paso("Verificar lo que informó en la página web", "/sitio/pagos?vista=por_verificar", "hacer")
        elif estado == "fraccionamiento" and not cuotas:
            siguiente = _paso("Armar sus cuotas", "", "hacer")
        else:
            orden = {"hacer": 0, "cobrar": 1, "espera": 2, "listo": 3}
            siguiente = min((x["sigue"] for x in partes), key=lambda s: orden[s["clase"]], default=_paso("Completo", "", "listo"))
        cobrado = vale if estado == "pagado" else round(sum(x["monto"] for x in partes if x["pagada"]), 2)
        out[pid] = {
            "vale": round(sum(x["monto"] for x in partes), 2) if cuotas and partes and partes[0]["tipo"] == "cuota" else vale,
            "cobrado": cobrado, "saldo": variables_correo.saldo_de_pago(p, precios), "partes": partes, "siguiente": siguiente,
            "a_cargo": empresa, "por_verificar": bool(por_verificar), "plan": fraccionamiento.descripcion_plan(p) if cuotas else "",
            "pagadas": sum(1 for x in partes if x["pagada"]), "vencidas": sum(1 for x in partes if x["vencida"]),
            "pasos": _pasos(partes, estado)}
    return out


def _pasos(partes: list[dict], estado: str) -> list[dict]:
    """Los tres pasos que se ven arriba de la ventana: Pago → Comprobante → Banco («listo», «parte» o «falta»)."""
    if estado in ("exonerado", "retirar") or not partes:
        return []

    def situacion(cumple) -> str:
        n = sum(1 for x in partes if cumple(x))
        return "listo" if n == len(partes) else "parte" if n else "falta"
    return [{"nombre": "Pago", "estado": situacion(lambda x: x["pagada"])},
            {"nombre": "Comprobante", "estado": situacion(lambda x: x["comprobante"] and not x["comprobante"]["borrador"])},
            {"nombre": "Banco", "estado": situacion(lambda x: (x["comprobante"] or {}).get("banco") in ("conciliado", "fuera"))}]


def ficha(payment_id: str) -> dict | None:
    """Todo lo que muestra la ventana de un pago, leído en el momento."""
    from webapp import fraccionamiento
    if not ObjectId.is_valid(str(payment_id or "")):
        return None
    p = pdb.payments_col.find_one({"_id": ObjectId(payment_id)})
    if not p:
        return None
    m = pdb.members_col.find_one({"member_id": p["member_id"]}) or {}
    r = de_pagos([p])[str(p["_id"])]
    prod = pdb.productos_col.find_one({"_id": ObjectId(str(p["producto_id"]))}, {"nombre": 1, "tipo": 1}) \
        if ObjectId.is_valid(str(p.get("producto_id") or "")) else {}
    reglas = fraccionamiento.reglas()
    motivo = fraccionamiento.motivo_no_fraccionable(p)
    dato = lambda x, *campos: {k: x.get(k) if x.get(k) is not None else "" for k in campos}
    comunes = ("numero", "monto", "fecha_pago", "medio_pago", "operacion", "banco_origen", "num_comprobante", "tipo_comprobante",
               "comprobante_id", "link_constancia")
    return {
        "id": str(p["_id"]), "member_id": p["member_id"], "periodo": p.get("periodo") or "",
        "nombre": f"{m.get('apellidos') or ''} {m.get('nombres') or ''}".strip() or p["member_id"],
        "socio_retirado": m.get("estado") != "activo", "email": pdb.correo_principal(m),
        "producto": (prod or {}).get("nombre") or f"Cuota {p.get('periodo') or ''}", "filial": (prod or {}).get("tipo") == "cuota_provincia",
        "estado": p.get("estado") or "debe", "etiqueta": list(catalogos.ESTADOS_PAGO.get(p.get("estado"), (p.get("estado") or "—", "gray"))[:2]),
        "precio": round(pdb.precio_lista_de_pago(p), 2), "descuento": p.get("descuento") or None,
        "acuerdo": [str(x.get("periodo")) for x in (p.get("acuerdo") or {}).get("cubre") or []],
        "en_acuerdo": bool(p.get("en_acuerdo")),
        "fraccionable": not motivo, "motivo_no_fraccionable": motivo,
        "reglas": {k: reglas[k] for k in ("min_cuotas", "max_cuotas", "frecuencia_meses")},
        "credito_sin_cobrar": pdb.factura_credito_sin_cobrar(p),
        "datos": {**dato(p, *comunes[2:], "fecha_emision_comprobante", "empresa_pagadora", "empresa_id", "estado")},
        "cuotas": [dato(c, *comunes, "fecha_venc", "estado") for c in p.get("cuotas") or []],
        "parciales": [dato(c, *comunes) for c in p.get("pagos_parciales") or []],
        "recordatorio": max((x.get("fecha") or "" for x in p.get("recordatorios") or []), default=""),
        **r}


def _llano(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto.lower()) if unicodedata.category(c) != "Mn")


def sin_comprobante(search: str = "", antiguos: bool = False, periodo: str = "") -> list[dict]:
    """Lo cobrado que no tiene comprobante ni borrador, del más reciente al más antiguo. Por defecto solo desde INICIO;
    `antiguos` = lo de antes (o sin fecha)."""
    q: dict = {"$or": [{"estado": "pagado", "cuotas.0": {"$exists": False}}, {"cuotas.estado": "pagado"}, {"pagos_parciales.0": {"$exists": True}}]}
    if periodo:
        q["periodo"] = periodo
    pagos = list(pdb.payments_col.find(q))
    if not antiguos:       # sin leer los comprobantes de cientos de pagos antiguos
        pagos = [p for p in pagos if any((x.get("fecha_pago") or "") >= INICIO for x in
                                         [p, *(p.get("cuotas") or []), *(p.get("pagos_parciales") or [])])]
    r = de_pagos(pagos)
    socios = {m["member_id"]: m for m in pdb.members_col.find(
        {"member_id": {"$in": list({p["member_id"] for p in pagos})}}, {"member_id": 1, "nombres": 1, "apellidos": 1, "emails": 1})}
    empresas = {str(e["_id"]): e.get("nombre") or e.get("razon_social") or "" for e in pdb.companies_col.find({}, {"nombre": 1, "razon_social": 1})}
    busca = _llano(search.strip()) if search.strip() else ""
    filas = []
    for p in pagos:
        m = socios.get(p["member_id"], {})
        nombre = f"{m.get('apellidos') or ''} {m.get('nombres') or ''}".strip() or p["member_id"]
        empresa = empresas.get(str(p.get("empresa_id") or "")) or p.get("empresa_pagadora") or ""
        if busca and busca not in _llano(f"{nombre} {p['member_id']} {empresa} {pdb.correo_principal(m)}"):
            continue
        for x in r[str(p["_id"])]["partes"]:
            if not x["pagada"] or x["comprobante"] or (x["fecha_pago"] >= INICIO) == antiguos:
                continue
            filas.append({**x, "payment_id": str(p["_id"]), "member_id": p["member_id"], "nombre": nombre, "empresa": empresa,
                          "periodo": p.get("periodo") or ""})
    return sorted(filas, key=lambda f: (f["fecha_pago"], f["nombre"]), reverse=True)


def tablero(secciones=lambda s: True) -> dict:
    """«Qué toca hoy» de Cobranzas y Fraccionamientos: lo que se debe y cada pendiente con el enlace a lo que cuenta.
    `secciones(s)`: si quien mira puede ver esa sección. Las lecturas van en paralelo."""
    from concurrent.futures import ThreadPoolExecutor
    from webapp import bancos, cobranza, fraccionamiento
    from webapp.sitio import ordenes
    hoy = date.today()
    en7 = (hoy + timedelta(days=7)).isoformat()
    en_borrador = {"estado": "pre_registrado"}
    lecturas = {
        "cartera": lambda: cobranza.cartera(),
        "web": lambda: ordenes.ordenes_col.count_documents({"estado": "en_revision"}),
        "sin_comp": lambda: len(sin_comprobante()),
        "borradores": lambda: pdb.comprobantes_col.count_documents(en_borrador),
        "banco": lambda: len(bancos.control_comprobantes(hoy.isoformat()[:4], INICIO)["grupos"]["sin_deposito"]),
        "avisos": lambda: len(fraccionamiento.propuestas_recordatorio()),
    }
    with ThreadPoolExecutor(max_workers=6) as grupo:
        r = {k: f.result() for k, f in {k: grupo.submit(f) for k, f in lecturas.items()}.items()}
    lineas = [x for c in r["cartera"].values() for x in c["lineas"]]
    vencidas = [q for x in lineas for q in x["vencidas"]]
    proximas = [q for x in lineas for q in x["proximas"] if q["fecha_venc"] and q["fecha_venc"] <= en7]
    s = lambda n, uno, varios: uno if n == 1 else varios
    tareas = [
        ("web", r["web"], s(r["web"], "pago informado en la página web por verificar", "pagos informados en la página web por verificar"),
         "/sitio/pagos?vista=por_verificar", "sitio"),
        ("sin_comprobante", r["sin_comp"], s(r["sin_comp"], "pago cobrado sin comprobante", "pagos cobrados sin comprobante"),
         "/billing/facturacion", "billing"),
        ("borradores", r["borradores"], s(r["borradores"], "comprobante preparado por emitir", "comprobantes preparados por emitir"),
         "/comprobantes?estado=borradores", ("billing", "fraccionamientos", "bancos")),
        ("vencidas", len(vencidas), s(len(vencidas), "cuota de fraccionamiento vencida", "cuotas de fraccionamiento vencidas"),
         "/fraccionamientos?alerta=vencida", "fraccionamientos"),
        ("proximas", len(proximas), s(len(proximas), "cuota vence en los próximos 7 días", "cuotas vencen en los próximos 7 días"),
         "/fraccionamientos?alerta=proxima_7d", "fraccionamientos"),
        ("avisos", r["avisos"], s(r["avisos"], "recordatorio de cuota por revisar", "recordatorios de cuotas por revisar"),
         "/fraccionamientos?recordatorios=1", "fraccionamientos"),
        ("banco", r["banco"], s(r["banco"], "comprobante cobrado que no aparece en el banco", "comprobantes cobrados que no aparecen en el banco"),
         f"/bancos/comprobantes?desde={INICIO}", "bancos"),
    ]
    con_deuda = [c for c in r["cartera"].values() if c["lineas"]]
    return {
        "por_cobrar": round(sum(c["total"] for c in con_deuda), 2), "vencido": round(sum(c["exigible"] for c in con_deuda), 2),
        "por_vencer": round(sum(c["por_vencer"] for c in con_deuda), 2), "socios": len(con_deuda),
        "tareas": [{"clave": k, "n": n, "texto": t, "url": u} for k, n, t, u, sec in tareas if n and secciones(sec)]}
