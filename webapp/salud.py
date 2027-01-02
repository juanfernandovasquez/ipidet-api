"""Salud del ecosistema (/salud): registros a los que les falta la llave que los une con otro módulo (R16).

Solo lee. No corrige ni propone a quién corresponde cada registro (nada se adivina): dice qué falta y lleva a la pantalla
donde una persona lo completa. Cada revisión se muestra solo a quien tiene la sección donde se corrige.

Por defecto mira desde el primer día del mes anterior: lo de períodos pasados no se corrige (decisión del usuario);
`?desde=` permite mirar más atrás."""
from datetime import date, timedelta
from urllib.parse import quote

from bson import ObjectId
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from config.mongo_client import db

router = APIRouter()
VACIO = (None, "")
MAX_FILAS = 50


def desde_por_defecto(hoy: date | None = None) -> str:
    primero = (hoy or date.today()).replace(day=1)
    return (primero - timedelta(days=1)).replace(day=1).isoformat()


def _fecha(doc: dict, *campos) -> str:
    """La fecha del registro o, si no tiene, el día en que se creó."""
    return next((doc[c][:10] for c in campos if isinstance(doc.get(c), str) and doc[c]), doc["_id"].generation_time.date().isoformat())


def _nombre(m: dict | None, mid: str) -> str:
    return f"{m.get('apellidos', '')} {m.get('nombres', '')}".strip() if m else mid


def revisar(desde: str, ve=lambda seccion: True) -> list[dict]:
    """[{clave, seccion, titulo, porque, corregir, total, filas: [{texto, detalle, fecha, enlace}]}]"""
    socios = {m["member_id"]: m for m in db.members.find({"member_id": {"$nin": list(VACIO)}}, {
        "member_id": 1, "apellidos": 1, "nombres": 1, "estado": 1, "emails.email": 1, "emails.estado": 1, "emails.origen": 1, "empresa_id": 1,
        "ubicacion": 1, "tipo_socio": 1, "cuota_desde": 1, "fecha_ingreso": 1})}
    empresas = {str(e["_id"]): e for e in db.companies.find({}, {"nombre": 1, "ruc": 1, "por_revisar": 1})}
    res: list[dict] = []

    def agregar(clave, seccion, titulo, porque, corregir, filas):
        filas = sorted(filas, key=lambda f: f["fecha"], reverse=True)
        res.append({"clave": clave, "seccion": seccion, "titulo": titulo, "porque": porque, "corregir": corregir,
                    "total": len(filas), "filas": filas[:MAX_FILAS]})

    if ve("billing") or ve("empresas"):
        pagos = [{**p, "_f": _fecha(p, "fecha_pago", "fecha_emision_comprobante")} for p in db.payments.find({}, {
            "member_id": 1, "periodo": 1, "estado": 1, "fecha_pago": 1, "fecha_emision_comprobante": 1, "num_comprobante": 1,
            "comprobante_id": 1, "empresa_pagadora": 1, "empresa_id": 1})]
        pagos = [p for p in pagos if p["_f"] >= desde]
    if ve("billing"):
        def de_pago(p, detalle):
            mid = p.get("member_id") or ""
            return {"texto": f"{_nombre(socios.get(mid), mid)} · {p.get('periodo', '')}", "detalle": detalle, "fecha": p["_f"],
                    "enlace": f"/billing?search={quote(mid)}"}
        agregar("pago_empresa", "billing", "Pagos con una empresa que no está vinculada",
                "La empresa está escrita como texto o ya no existe: no sale en Empresas ni en sus correos.",
                "Abre el pago en Cobranzas y elige la empresa de la lista.",
                [de_pago(p, p.get("empresa_pagadora") or "Empresa eliminada") for p in pagos
                 if (p.get("empresa_pagadora") or p.get("empresa_id")) and str(p.get("empresa_id") or "") not in empresas])
        agregar("pago_comprobante", "billing", "Pagos con un N.º de comprobante que no está vinculado",
                "Tiene el número escrito, pero no el comprobante: Bancos y la página web no lo encuentran.",
                "Abre el pago en Cobranzas y elige el comprobante con el buscador.",
                [de_pago(p, p["num_comprobante"]) for p in pagos
                 if p.get("num_comprobante") not in VACIO and p.get("comprobante_id") in VACIO])
        agregar("pago_fecha", "billing", "Pagos sin fecha de pago",
                "Sin fecha no aparecen al conciliar con el banco ni en los ingresos del mes.",
                "Abre el pago en Cobranzas y pon la fecha en que se recibió.",
                [de_pago(p, "Pagado sin fecha") for p in pagos if p.get("estado") == "pagado" and p.get("fecha_pago") in VACIO])

        comps = [c for c in db.comprobantes.find({"estado": {"$ne": "anulado"}, "tipo": {"$ne": "nota_credito"}}, {
            "numero": 1, "tipo": 1, "estado": 1, "fecha_emision": 1, "empresa": 1, "empresa_id": 1, "destinatario_nombre": 1,
            "items.member_id": 1, "items.payment_id": 1, "items.producto_id": 1, "items.tipo_producto": 1, "items.nc_id": 1,
            "items.orden_id": 1, "items.producto_nombre": 1, "anulado_por_nc": 1}) if _fecha(c, "fecha_emision") >= desde]

        def de_comp(c, detalle):
            quien = c.get("empresa") or c.get("destinatario_nombre") or ""
            num = c.get("numero") or ""
            return {"texto": f"{num or 'Borrador'} · {quien}".strip(" ·"), "detalle": detalle, "fecha": _fecha(c, "fecha_emision"),
                    "enlace": f"/comprobantes?search={quote(num)}" if num else f"/comprobantes?estado=borradores&ver={c['_id']}"}
        from webapp import tributos
        cache: dict = {}
        agregar("comp_pago", "billing", "Cuotas facturadas sin su pago",
                "La línea cobra la cuota de un socio, pero no dice qué pago salda: Cobranzas puede seguir mostrándola como deuda.",
                "Edita el comprobante y elige el socio y el producto de esa línea.",
                [de_comp(c, i.get("producto_nombre") or "Línea sin pago") for c in comps if not c.get("anulado_por_nc")
                 for i in c.get("items") or []
                 if i.get("member_id") and i.get("payment_id") in VACIO and not i.get("nc_id") and not i.get("orden_id")
                 and tributos.salda_cuota(i, cache)])
        agregar("comp_empresa", "billing", "Facturas sin su empresa",
                "Una factura se une a su empresa por el RUC.", "Edita el comprobante y completa el RUC.",
                [de_comp(c, c.get("empresa") or "Sin empresa") for c in comps
                 if c.get("tipo") == "factura" and str(c.get("empresa_id") or "") not in empresas])
        agregar("comp_producto", "billing", "Líneas de comprobantes sin producto",
                "Sin el producto no se sabe qué se vendió.", "Edita el comprobante y elige el producto de la lista.",
                [de_comp(c, i.get("producto_nombre") or "Línea sin producto") for c in comps for i in c.get("items") or []
                 if i.get("producto_id") in VACIO])

    if ve("sitio"):
        agregar("web_comprobante", "sitio", "Pagos de la página web sin comprobante",
                "Se confirmó el pago y todavía no tiene comprobante ni borrador.", "Ábrelos en Pagos web y usa «Preparar borrador».",
                _web_sin_comprobante(desde))

    if ve("empresas"):
        agregar("empresa_revisar", "empresas", "Empresas por revisar",
                "Se registraron solas con el RUC de un comprobante.", "Ábrela, revisa sus datos y guárdala.",
                [{"texto": e.get("nombre") or e.get("ruc") or "", "detalle": e.get("ruc") or "", "fecha": e["_id"].generation_time.date().isoformat(),
                  "enlace": f"/empresas/{i}"} for i, e in empresas.items() if e.get("por_revisar")])
        vistos, filas = set(), []
        for p in pagos:
            m, eid = socios.get(p.get("member_id")), str(p.get("empresa_id") or "")
            if m and m.get("estado") == "activo" and not m.get("empresa_id") and eid in empresas and (p["member_id"], eid) not in vistos:
                vistos.add((p["member_id"], eid))
                filas.append({"texto": _nombre(m, p["member_id"]), "detalle": f"Pagó {empresas[eid].get('nombre', '')}", "fecha": p["_f"],
                              "enlace": f"/empresas/{eid}"})
        agregar("socio_empresa", "empresas", "Socios sin vincular a la empresa que pagó su cuota",
                "Mientras no estén vinculados, la empresa no los ve en su cuenta de la página web.",
                "Abre la empresa y confirma si el socio trabaja ahí.", filas)

    if ve("bancos"):
        agregar("banco", "bancos", "Movimientos del banco sin conciliar",
                "El dinero entró o salió y no está unido a ningún registro.", "Ábrelo en Bancos y lígalo o clasifícalo.",
                [{"texto": m.get("descripcion") or "", "detalle": f"S/ {m.get('monto') or 0:,.2f}", "fecha": m.get("fecha") or "",
                  "enlace": f"/bancos/{m.get('estado_id')}"} for m in db.bancos_movimientos.find(
                    {"fecha": {"$gte": desde}, "conciliacion.estado": {"$ne": "conciliado"}},
                    {"descripcion": 1, "monto": 1, "fecha": 1, "estado_id": 1})])

        from webapp import duplicados
        agregar("operaciones", "bancos", "Operaciones del banco que pueden estar duplicadas",
                "Una operación es una sola transferencia: repetida, el mismo dinero se contaría dos veces.",
                "Abre cada una y corrige el N.º de operación, la fecha o el monto.",
                [{"texto": h["titulo"], "detalle": h["detalle"], "fecha": h["fecha"], "enlace": h["enlace"]}
                 for h in duplicados.revisar()["hallazgos"] if h["fecha"] >= desde])

    if ve("egresos"):
        egresos = [e for e in db.egresos.find({"estado": {"$ne": "anulado"}}, {
            "numero": 1, "concepto": 1, "estado": 1, "fecha_pago": 1, "fecha_documento": 1, "proveedor_id": 1, "pago_id": 1, "tipo_doc": 1})
            if _fecha(e, "fecha_pago", "fecha_documento") >= desde]

        def de_egreso(e, detalle):
            return {"texto": f"EG-{e.get('numero') or 0:03d} · {e.get('concepto') or ''}", "detalle": detalle,
                    "fecha": _fecha(e, "fecha_pago", "fecha_documento"), "enlace": f"/egresos/{e['_id']}"}
        agregar("egreso_operacion", "egresos", "Egresos pagados sin N.º de operación",
                "El N.º de operación es lo que los une con el estado de cuenta.", "Abre el egreso y usa «Guardar operación».",
                [de_egreso(e, "Pagado sin operación") for e in egresos if e.get("estado") == "pagado" and e.get("pago_id") in VACIO])
        agregar("egreso_proveedor", "egresos", "Facturas y recibos de egresos sin proveedor",
                "Falta quién emitió el documento, con su RUC.", "Abre el egreso y elige o crea el proveedor.",
                [de_egreso(e, e["tipo_doc"]) for e in egresos
                 if e.get("tipo_doc") in ("Factura", "Recibo por honorarios") and e.get("proveedor_id") in VACIO])

    if ve("members"):
        correos: dict[str, set] = {}
        sin_correo = []
        activos = {k: m for k, m in socios.items() if m.get("estado") == "activo"}
        for mid, m in activos.items():
            for e in m.get("emails") or []:
                if e.get("email") and e.get("estado") != "inhabilitado" and e.get("origen") != "portal":
                    correos.setdefault(e["email"].strip().lower(), set()).add(mid)
            if not any(e.get("email") and e.get("estado") == "habilitado" for e in m.get("emails") or []):
                sin_correo.append({"texto": _nombre(m, mid), "detalle": mid, "fecha": "", "enlace": f"/members/{quote(mid)}"})
        agregar("socio_correo", "members", "Socios activos sin un correo habilitado",
                "No reciben comunicaciones ni pueden entrar a la página web como socios.", "Abre la ficha y agrega su correo.", sin_correo)
        agregar("correo_doble", "members", "Un mismo correo en dos fichas activas",
                "La página web no puede saber de quién es y no reconoce a ninguno como socio.",
                "Abre una de las fichas y corrige el correo, o une las fichas si es la misma persona.",
                [{"texto": " y ".join(_nombre(activos[i], i) for i in sorted(ids)), "detalle": correo, "fecha": "",
                  "enlace": f"/members/{quote(sorted(ids)[0])}"} for correo, ids in correos.items() if len(ids) > 1])

        # Categoría → cuota (la categoría se fija al inscribirse; la ubicación solo dice dónde vive)
        from config import catalogos
        from webapp import db as pdb

        def de_socio(mid, detalle):
            return {"texto": _nombre(activos.get(mid) or socios.get(mid), mid), "detalle": detalle, "fecha": "",
                    "enlace": f"/members/{quote(mid)}"}
        agregar("socio_categoria", "members", "Socios activos sin categoría guardada",
                "Mientras no la tengan, su cuota de cada año se toma de la de su último año cobrado.",
                "Abre la ficha y usa el botón de la categoría (o carga el consolidado de categorías).",
                [de_socio(mid, m.get("ubicacion") or "Sin ubicación") for mid, m in activos.items()
                 if (m.get("tipo_socio") or "") not in pdb.CATEGORIA_CUOTA])
        cuotas = {str(p["_id"]): p for p in db.productos.find({"tipo": {"$in": list(catalogos.TIPOS_CUOTA)}}, {"tipo": 1, "nombre": 1})}
        filas = []
        for p in db.payments.find({"estado": {"$in": list(catalogos.ESTADOS_CON_DEUDA)}},
                                  {"member_id": 1, "periodo": 1, "producto_id": 1}):
            m, prod = activos.get(p.get("member_id")), cuotas.get(str(p.get("producto_id") or ""))
            esperado = pdb.CATEGORIA_CUOTA.get((m or {}).get("tipo_socio") or "")
            if prod and esperado and prod["tipo"] != esperado:
                filas.append(de_socio(p["member_id"], f"{p.get('periodo')}: debe «{prod.get('nombre')}» y es {m['tipo_socio']}"))
        agregar("cuota_categoria", "members", "Deudas con la cuota que no corresponde a su categoría",
                "Se le cobra la cuota de provincia siendo ordinario (o al revés).",
                "Si la categoría está mal, cámbiala en la ficha (la cuota se ajusta). Si está bien y el pago ya tiene "
                "cuotas, pagos a cuenta o comprobante, revísalo en Cobranzas.",
                filas)

        # Bajas (webapp/bajas.py)
        agregar("baja_sin_datos", "members", "Retirados del padrón sin fecha ni motivo",
                "Se marcaron para retirar antes de que existiera el registro de bajas.",
                "Abre la ficha y usa «Registrar su baja», o «Reincorporar» si sigue siendo socio.",
                [de_socio(m["member_id"], "Falta registrar su baja") for m in db.members.find(
                    {"estado": {"$ne": "activo"}, "baja": {"$exists": False}}, {"member_id": 1})])
        con_historial = set(db.members.distinct("member_id", {"bajas_anteriores.0": {"$exists": True}}))
        agregar("cuota_baja_activo", "members", "Socios activos con una cuota marcada como baja",
                "Esa cuota no se le cobra, pero en el padrón sigue activo.",
                "Si ya no es socio, dale de baja en su ficha. Si lo sigue siendo, corrige el estado de esa cuota en Cobranzas.",
                [de_socio(p["member_id"], f"Cuota {p.get('periodo')}") for p in db.payments.find(
                    {"estado": "retirar", "member_id": {"$in": list(activos)}}, {"member_id": 1, "periodo": 1})
                 # Quien volvió conserva cerradas las cuotas de antes de su baja: eso es correcto
                 if p["member_id"] not in con_historial])

        # Primera cuota: antes de ella no existe cobro (reemplaza al antiguo «N/A»)
        antes, raros = [], []
        for p in db.payments.find({}, {"member_id": 1, "periodo": 1, "estado": 1}):
            m = socios.get(p.get("member_id"))
            if not m:
                continue
            per, ingreso = str(p.get("periodo") or ""), m.get("fecha_ingreso")
            anio_ing = ingreso.strftime("%Y") if hasattr(ingreso, "strftime") else str(ingreso or "")[:4]
            mes_ing = ingreso.month if hasattr(ingreso, "month") else 0
            estado = catalogos.ESTADOS_PAGO.get(p.get("estado"), (p.get("estado") or "",))[0]
            if pdb.primera_cuota_posterior(m, per):
                antes.append(de_socio(p["member_id"], f"{per}: {estado} · primera cuota {m['cuota_desde']}"))
            elif not m.get("cuota_desde") and anio_ing and per < anio_ing:   # con primera cuota puesta ya se confirmó
                raros.append(de_socio(p["member_id"], f"{per}: {estado} · ingresó en {anio_ing}"))
            elif not m.get("cuota_desde") and anio_ing == per and mes_ing >= 11:
                raros.append(de_socio(p["member_id"], f"{per}: {estado} · ingresó en {mes_ing}/{anio_ing}"))
        agregar("cobro_antes_primera_cuota", "members", "Cobros de años anteriores a su primera cuota",
                "Antes de su primera cuota no existe cobro. Estos tienen pagos o comprobante, así que no se quitaron solos.",
                "Revisa el cobro en Cobranzas: si no era socio, anúlalo; si sí lo era, corrige su «Primera cuota» en la ficha.",
                antes)
        agregar("cobro_antes_ingreso", "members", "Cobros que no cuadran con su fecha de ingreso",
                "Un cobro de un año anterior a su ingreso, o del mismo año si ingresó en la Asamblea de noviembre o diciembre "
                "(esos pagan desde el año siguiente).",
                "Confirma en la ficha su «Primera cuota» (y su fecha de ingreso): con la primera cuota puesta, el caso sale de esta lista "
                "o pasa a la de arriba.",
                raros)
    return res


def _web_sin_comprobante(desde: str) -> list[dict]:
    """Pagos web confirmados cuyo pago (por FK) tampoco tiene comprobante."""
    ordenes = [o for o in db.web_ordenes.find({"estado": "confirmada", "monto": {"$gt": 0}, "comprobante_id": {"$in": list(VACIO)}},
                                              {"nombre": 1, "descripcion": 1, "fecha_pago": 1, "payment_id": 1, "cuota_numero": 1,
                                               "items.payment_id": 1, "items.cuota_numero": 1})
               if _fecha(o, "fecha_pago") >= desde]
    if not ordenes:
        return []
    from webapp import db as pdb
    filas = []
    for o in ordenes:
        lineas = [{"payment_id": x["payment_id"], "tipo_pago": "cuota" if x.get("cuota_numero") else "principal",
                   "cuota_numero": x.get("cuota_numero")} for x in (o.get("items") or [o])
                  if ObjectId.is_valid(str(x.get("payment_id") or ""))]
        if not (lineas and pdb.pagos_ya_facturados(lineas)):
            filas.append({"texto": o.get("nombre") or "", "detalle": o.get("descripcion") or "", "fecha": _fecha(o, "fecha_pago"),
                          "enlace": "/sitio/pagos?vista=sin_comprobante"})
    return filas


@router.get("/salud", response_class=HTMLResponse)
def ver(request: Request, desde: str = "", vista: str = ""):
    from webapp import auth
    from webapp.app import _ctx, templates
    if not desde and vista != "registros":
        return templates.TemplateResponse(request, "salud_servicios.html", _ctx(request))
    try:
        desde = date.fromisoformat(desde).isoformat()
    except ValueError:
        desde = desde_por_defecto()
    acc = auth.acceso(request.session.get("user_email")) or {"role": "", "permisos": {}}
    controles = revisar(desde, lambda s: acc["role"] == "admin" or s in acc["permisos"])
    etiquetas = {s[0]: s[1] for s in auth.SECCIONES}
    return templates.TemplateResponse(request, "salud.html", _ctx(
        request, desde=desde, por_defecto=desde_por_defecto(), etiquetas=etiquetas, max_filas=MAX_FILAS,
        pendientes=[c for c in controles if c["total"]], completos=[c for c in controles if not c["total"]]))


@router.get("/salud/servicios", response_class=HTMLResponse)
def ver_servicios(request: Request, otra_vez: str = ""):
    """Las tarjetas de los servicios (parcial: preguntan a internet, por eso van aparte)."""
    from webapp import servicios
    from webapp.app import _ctx, templates
    return templates.TemplateResponse(request, "_salud_servicios.html", _ctx(request, s=servicios.revisar(bool(otra_vez))))
