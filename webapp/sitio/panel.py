"""Administración del sitio: /sitio (permiso billing) y sección «Web» de cada evento (permiso eventos).

Publicar, editar contenido y tocar los medios de pago es solo de administradores: cambiar un número de
cuenta desvía dinero, así que además avisa por Telegram.
"""
import math
import re
from datetime import date
from urllib.parse import urlencode

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from config import catalogos
from webapp import db as pdb
from webapp import tributos
from webapp.sitio import avisos, config, cuentas, eventos, imagenes, ordenes, pagos, portadas
from webapp.web_publica import dato_persona, email_valido

router = APIRouter()
POR_PAGINA = 50


def _volver(ruta: str, **q) -> RedirectResponse:
    return RedirectResponse(ruta + ("?" + urlencode(q) if q else ""), status_code=303)


def _usuario(request: Request) -> str:
    return request.session.get("user_email", "")


def _es_admin(request: Request) -> bool:
    return request.session.get("user_role") == "admin"


def _exigir(request: Request, accion: str) -> None:
    """Acción delicada de la sección (auth.ACCIONES): sitio.contenido, sitio.cuentas_pago, sitio.pagos."""
    from webapp import auth
    if not auth.puede_req(request, accion):
        raise HTTPException(403, f"No tienes permiso para: {auth.ACCION_ETIQUETA[accion].lower()}.")


def _solo_admin(request: Request) -> None:
    """Publicar la página web y cambiar sus ajustes, contenido y biblioteca."""
    _exigir(request, "sitio.contenido")


def _pintar(request: Request, plantilla: str, **kw):
    from webapp.app import templates, _ctx
    return templates.TemplateResponse(request, plantilla, _ctx(
        request, es_admin=_es_admin(request),
        por_verificar=ordenes.ordenes_col.count_documents({"estado": "en_revision"}), **kw))


async def _form(request: Request) -> dict:
    return {k: v for k, v in (await request.form()).items() if isinstance(v, str)}


def _entero(valor, defecto: int, minimo: int, maximo: int) -> int:
    try:
        return max(minimo, min(maximo, int(valor)))
    except (TypeError, ValueError):
        return defecto


# ── Resumen y publicación ─────────────────────────────────────────────────────

@router.get("/sitio")
def resumen(request: Request):
    from webapp import organizacion
    filas = []
    for ev in pdb.eventos_col.find(
        {"estado": {"$ne": "cancelado"},
         "$or": [{"link_grabacion": {"$nin": [None, ""]}}, {"grabaciones_extra.0": {"$exists": True}}]},
        {"zoom_registrants": 0, "inscritos": 0, "email_cuerpo": 0},
    ).sort("fecha", -1):
        partes = eventos.grabaciones_de(ev)
        filas.append({"_id": str(ev["_id"]), "titulo": ev.get("titulo", ""), "fecha": ev.get("fecha", ""),
                      "nivel": eventos.nivel_vigente(ev), "propio": ev.get("grabacion_nivel") in eventos.NIVELES,
                      "desde": ev.get("grabacion_desde", ""), "apertura": ev.get("grabacion_apertura") or {},
                      "embebe": bool(partes) and all(p["embed"] for p in partes)})
    fiscales = catalogos.get_datos_fiscales()
    listo = [
        (bool(pagos.disponibles("eventos")), "Un medio de pago para eventos", "/sitio/metodos"),
        (bool(pagos.disponibles("cuotas")), "Un medio de pago para cuotas", "/sitio/metodos"),
        (bool(organizacion.consejo(False, con_panel=False)["vigente"]), "Consejo cargado (mientras tanto se muestra la lista de respaldo)", "/organizacion"),
        (bool(fiscales.get("razon_social") and fiscales.get("ruc")), "RUC y razón social para la política de privacidad", "/organizacion"),
        (bool(config.cuotas()), "Precio de la cuota del período de trabajo", "/productos"),
    ]
    return _pintar(request, "sitio_resumen.html", cfg=config.cargar(), grabaciones=filas,
                   niveles=eventos.NIVELES, listo=listo,
                   n_cuentas=cuentas.cuentas_col.count_documents({"perfil_completo": True}),
                   n_inscripciones=ordenes.ordenes_col.count_documents({"tipo": "evento", "estado": "confirmada"}))


@router.post("/sitio/publicar")
async def publicar(request: Request, tareas: BackgroundTasks):
    _solo_admin(request)
    publica = (await _form(request)).get("publicada") == "1"
    config.guardar({"publicada": publica})
    tareas.add_task(avisos.equipo, f"🌐 La web quedó {'PUBLICADA' if publica else 'sin publicar'} · {_usuario(request)}")
    resp = _volver("/sitio", ok="La web quedó publicada." if publica else "La web quedó en vista previa.")
    resp.background = tareas
    return resp


@router.post("/sitio/ajustes")
async def ajustes(request: Request):
    _solo_admin(request)
    f = await _form(request)
    nivel = f.get("grabacion_nivel_defecto")
    config.guardar({
        "cifra_socios": _entero(f.get("cifra_socios"), 0, 0, 100000),
        "mostrar_cifra_socios": f.get("mostrar_cifra_socios") == "1",
        "grabacion_nivel_defecto": nivel if nivel in eventos.NIVELES else "socios",
        "max_codigos_dia": _entero(f.get("max_codigos_dia"), 150, 20, 2000),
    })
    return _volver("/sitio", ok="Ajustes guardados.")


# ── Contenido ─────────────────────────────────────────────────────────────────

@router.get("/sitio/contenido")
def contenido(request: Request):
    cfg = config.cargar()
    return _pintar(request, "sitio_contenido.html", grupos=config.GRUPOS,
                   valores={k: config.a_texto(cfg.get(k), fmt) for k, (_, fmt, _c) in config.CAMPOS.items()},
                   filas={k: config.filas_de(cfg.get(k), fmt) for k, (_, fmt, _c) in config.CAMPOS.items()
                          if fmt in ("lista", "tabla")},
                   columnas={k: config.columnas_de(k) for k, (_, fmt, _c) in config.CAMPOS.items() if fmt in ("lista", "tabla")},
                   titulos={k: config.titulo_de(k) for k in config.CAMPOS})


@router.post("/sitio/contenido")
async def contenido_guardar(request: Request):
    _solo_admin(request)
    form, cfg = await request.form(), config.cargar()
    f = {k: v for k, v in form.items() if isinstance(v, str)}
    cambios = {}
    try:
        for clave, (_, formato, columnas) in config.CAMPOS.items():
            if formato in ("lista", "tabla") and f"{clave}__filas" in f:
                # Editor por filas: una lista de celdas por columna (nombre «clave__0», «clave__1»…).
                celdas = [[str(x) for x in form.getlist(f"{clave}__{i}")] for i in range(max(columnas, 1))]
                if len({len(c) for c in celdas}) > 1:
                    raise ValueError(f"{config.titulo_de(clave)}: el formulario llegó incompleto; recarga la página.")
                nuevo = config.desde_filas(clave, [list(fila) for fila in zip(*celdas)])
            elif clave in f:
                nuevo = config.desde_texto(clave, f[clave])
            else:
                continue
            # Solo se guarda lo que cambió: lo demás sigue tomando su valor inicial.
            if config.a_texto(nuevo, formato) != config.a_texto(cfg.get(clave), formato):
                cambios[clave] = nuevo
    except ValueError as e:
        return _volver("/sitio/contenido", error=str(e))
    config.guardar(cambios)
    return _volver("/sitio/contenido", ok="Contenido guardado." if cambios else "No había cambios.")


# ── Medios de pago ────────────────────────────────────────────────────────────

@router.get("/sitio/metodos")
def metodos(request: Request):
    return _pintar(request, "sitio_metodos.html", metodos=pagos.todos(), tipos=pagos.TIPOS, para=pagos.PARA,
                   monedas=pagos.MONEDAS, pasarelas=pagos.PASARELAS,
                   titular=catalogos.get_datos_fiscales().get("razon_social", ""))


@router.post("/sitio/metodos/guardar")
async def metodo_guardar(request: Request, tareas: BackgroundTasks):
    _exigir(request, "sitio.cuentas_pago")
    form = await request.form()
    datos = {k: v for k, v in form.items() if isinstance(v, str)}
    datos["para"] = form.getlist("para")
    datos["activo"] = form.get("activo") == "1"
    previo = pagos.por_id(datos.get("id", "")) or {}
    datos["qr_id"] = "" if datos.get("quitar_qr") == "1" else previo.get("qr_id", "")
    qr = form.get("qr")
    try:
        if qr is not None and getattr(qr, "filename", ""):
            # El QR de Yape o Plin: se guarda como imagen de la web (sin metadatos) y se muestra al pagar.
            from webapp.sitio import imagenes
            try:
                datos["qr_id"] = imagenes.guardar(await qr.read(imagenes.MAX_ORIGINAL + 1), "qr de pago", lado=800)
            except OSError:
                raise ValueError("El QR debe ser una imagen JPG, PNG o WEBP.")
        m = pagos.guardar(datos, datos.get("id", ""))
    except ValueError as e:
        return _volver(_destino(datos.get("volver")), error=str(e))
    fin = (m.get("numero") or m.get("cci") or "")[-4:]
    tareas.add_task(avisos.equipo, f"🏦 Cambió un medio de pago de la web: {m['nombre']} (termina en {fin or 's/n'}) · "
                                   f"{_usuario(request)}. Si no lo esperabas, revísalo ya.")
    resp = _volver(_destino(datos.get("volver")), ok="Cuenta guardada.")
    resp.background = tareas
    return resp


def _destino(volver) -> str:
    """Las cuentas se editan aquí y en IPIDET y consejo: vuelve a donde estaba."""
    return "/organizacion" if volver == "/organizacion" else "/sitio/metodos"


@router.post("/sitio/metodos/{metodo_id}/eliminar")
def metodo_eliminar(request: Request, metodo_id: str, tareas: BackgroundTasks, volver: str = Form("")):
    _exigir(request, "sitio.cuentas_pago")
    m = pagos.por_id(metodo_id)
    pagos.eliminar(metodo_id)
    tareas.add_task(avisos.equipo, f"🏦 Se quitó un medio de pago de la web: {(m or {}).get('nombre', metodo_id)} · {_usuario(request)}")
    resp = _volver(_destino(volver), ok="Cuenta eliminada.")
    resp.background = tareas
    return resp


# ── Pagos e inscripciones ─────────────────────────────────────────────────────

_VISTAS_PAGOS = {
    "recibidos":       {"estado": "confirmada", "monto": {"$gt": 0}},
    "por_verificar":   {"estado": "en_revision"},
    "sin_comprobante": {"estado": "confirmada", "monto": {"$gt": 0}, "comprobante_id": {"$in": [None, ""]}},
}


def _conteo_vistas() -> dict:
    """Cuántos hay en cada pestaña y lo recibido este mes (una consulta)."""
    mes = config.hoy()[:7]
    f = {k: [{"$match": v}, {"$count": "n"}] for k, v in _VISTAS_PAGOS.items()}
    f["mes"] = [{"$match": {"estado": "confirmada", "monto": {"$gt": 0}, "fecha_pago": {"$regex": f"^{mes}"}}},
                {"$group": {"_id": None, "n": {"$sum": 1}, "monto": {"$sum": {"$ifNull": ["$monto_pagado", "$monto"]}}}}]
    r = next(ordenes.ordenes_col.aggregate([{"$facet": f}]), {})
    out = {k: (r.get(k) or [{}])[0].get("n", 0) for k in _VISTAS_PAGOS}
    out["mes"] = {"n": (r.get("mes") or [{}])[0].get("n", 0), "monto": round((r.get("mes") or [{}])[0].get("monto", 0) or 0, 2)}
    return out


@router.get("/sitio/pagos")
def lista_pagos(request: Request, estado: str = "", tipo: str = "", evento: str = "", search: str = "", page: int = 1,
                vista: str = ""):
    """Pagos e inscripciones de la página web. Pestañas: Recibidos (también los que Niubiz confirmó solo, con
    tarjeta), Por verificar (depósitos informados), Sin comprobante y Todos. Cada pago recibido muestra su comprobante
    (el de la orden o el del pago en Cobranzas, por FK) y si ya está conciliado en el banco (pedido del usuario,
    2026-12-23: «poder ver estos pagos… y ligarlos a sus comprobantes, bancos, etc.»)."""
    q: dict = dict(_VISTAS_PAGOS.get(vista, {}))
    if estado in ordenes.ESTADOS:
        q["estado"] = estado
    if tipo in ("evento", "cuota", "empresa", "ingreso"):
        q["tipo"] = tipo
    if config.id_valido(evento):
        q["evento_id"] = evento
    if search.strip():
        rx = {"$regex": re.escape(search.strip()[:80]), "$options": "i"}
        q["$or"] = [{"nombre": rx}, {"email": rx}, {"descripcion": rx}, {"operacion": rx}, {"member_id": rx}]
    total = ordenes.ordenes_col.count_documents(q)
    paginas = max(1, math.ceil(total / POR_PAGINA))
    page = max(1, min(page, paginas))
    filas = list(ordenes.ordenes_col.find(q).sort("created_at", -1).skip((page - 1) * POR_PAGINA).limit(POR_PAGINA))
    ids = [ObjectId(o["comprobante_id"]) for o in filas if ObjectId.is_valid(o.get("comprobante_id") or "")]
    comps = {str(c["_id"]): c for c in pdb.comprobantes_col.find(
        {"_id": {"$in": ids}, "estado": {"$ne": "anulado"}}, {"numero": 1, "estado": 1, "tipo": 1})}
    # Comprobante emitido aparte en Comprobantes para el mismo pago de Cobranzas (por FK del pago)
    pids = [ObjectId(o["payment_id"]) for o in filas if not comps.get(o.get("comprobante_id") or "")
            and ObjectId.is_valid(str(o.get("payment_id") or ""))]
    del_pago = {str(p["_id"]): p for p in pdb.payments_col.find(
        {"_id": {"$in": pids}}, {"comprobante_id": 1, "num_comprobante": 1, "cuotas": 1})}
    for o in filas:
        o["_id"] = str(o["_id"])
        o["comprobante"] = comps.get(o.get("comprobante_id") or "")
        p = del_pago.get(str(o.get("payment_id") or ""))
        if not o["comprobante"] and p and o.get("estado") == "confirmada":
            if o.get("cuota_numero"):
                c = next((c for c in p.get("cuotas") or [] if c.get("numero") == o["cuota_numero"]), {})
                num = c.get("num_comprobante")
            else:
                num = p.get("num_comprobante")
            if num:
                o["comprobante"] = {"numero": num, "estado": "emitido", "del_pago": True}
    from webapp import bancos
    try:
        bancos.marcar_en_banco([o for o in filas if o.get("estado") == "confirmada"], "orden")
    except Exception:   # noqa: BLE001 — el cruce con el banco es informativo
        pass
    return _pintar(request, "sitio_pagos.html", ordenes_web=filas, total=total, page=page, paginas=paginas,
                   estados=ordenes.ESTADOS, hoy=config.hoy(), conteo=_conteo_vistas(),
                   f={"estado": estado, "tipo": tipo, "evento": evento, "search": search, "vista": vista})


@router.post("/sitio/pagos/{orden_id}/{accion}")
async def pago_accion(request: Request, orden_id: str, accion: str, tareas: BackgroundTasks):
    from fastapi.concurrency import run_in_threadpool
    f, usuario = await _form(request), _usuario(request)
    from webapp import auth
    if accion in ("confirmar", "observar", "anular") and not auth.puede_req(request, "sitio.pagos"):
        return _volver("/sitio/pagos", error="No tienes permiso para confirmar, observar o anular pagos web. "
                                             "Pídeselo a un administrador.")
    mensaje = ""
    try:
        if accion == "confirmar":
            if f.get("abono_verificado") != "1":
                return _volver("/sitio/pagos", error="Marca que viste el abono en el banco antes de confirmar.")
            o = await run_in_threadpool(ordenes.confirmar, orden_id, usuario, f.get("monto"),
                                        f.get("fecha_pago", ""), f.get("medio", ""))
            tareas.add_task(avisos.de_orden, o)
            mensaje = "Pago confirmado y avisado a la persona." + (
                " Quedó su borrador en Comprobantes, sin emitir." if o.get("comprobante_id") else
                " No se pudo preparar el borrador: revísalo en «Sin comprobante».")
        elif accion == "observar":
            o = await run_in_threadpool(ordenes.observar, orden_id, f.get("motivo", ""), usuario)
            tareas.add_task(avisos.de_orden, o)
            mensaje = "Se le pidió a la persona corregir su pago."
        elif accion == "anular":
            o = await run_in_threadpool(ordenes.anular, orden_id, usuario, f.get("motivo", ""))
            tareas.add_task(avisos.de_orden, o)
            mensaje = "Solicitud anulada."
        elif accion == "comprobante":
            comp_id = await run_in_threadpool(ordenes.preparar_comprobante, orden_id, usuario)
            # Lleva directo al borrador en Comprobantes, abierto para revisarlo y emitirlo
            return _volver("/comprobantes", estado="borradores", ver=str(comp_id),
                           ok="Borrador listo. Revísalo y emítelo cuando quieras: aún no se emitió nada.")
        else:
            raise HTTPException(404)
    except ordenes.Invalido as e:
        return _volver("/sitio/pagos", error=str(e))
    resp = _volver("/sitio/pagos", ok=mensaje)
    resp.background = tareas
    return resp


@router.get("/sitio/pagos/{orden_id}/constancia")
def constancia(orden_id: str):
    o = ordenes.por_id(orden_id)
    doc = ordenes.voucher(o) if o else None
    if not doc:
        raise HTTPException(404)
    # La subió un tercero: siempre como descarga y sin permiso de ejecutar nada.
    return Response(bytes(doc["datos"]), media_type=doc["tipo"], headers={
        "Content-Disposition": f'attachment; filename="constancia-{orden_id}.{doc["ext"]}"',
        "Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "private, no-store"})


# ── Cuentas ───────────────────────────────────────────────────────────────────

@router.get("/sitio/cuentas")
def lista_cuentas(request: Request, search: str = "", page: int = 1):
    q: dict = {}
    if search.strip():
        rx = {"$regex": re.escape(search.strip()[:80]), "$options": "i"}
        q["$or"] = [{"email": rx}, {"nombre": rx}, {"apellido": rx}]
    total = cuentas.cuentas_col.count_documents(q)
    paginas = max(1, math.ceil(total / POR_PAGINA))
    page = max(1, min(page, paginas))
    filas = list(cuentas.cuentas_col.find(q).sort("created_at", -1).skip((page - 1) * POR_PAGINA).limit(POR_PAGINA))
    for c in filas:
        c["_id"] = str(c["_id"])
        fichas = cuentas.activas_con(c["email"])
        c["socio"] = fichas[0]["member_id"] if len(fichas) == 1 else ""
        c["repetido"] = [m["member_id"] for m in fichas] if len(fichas) > 1 else []
    return _pintar(request, "sitio_cuentas.html", cuentas_web=filas, total=total, page=page, paginas=paginas,
                   search=search)


@router.post("/sitio/cuentas/{cuenta_id}/{accion}")
def cuenta_accion(cuenta_id: str, accion: str):
    if not config.id_valido(cuenta_id) or accion not in ("suspender", "reactivar", "cerrar-sesiones", "pedir-documento"):
        raise HTTPException(404)
    if accion == "pedir-documento":      # se equivocó de número: lo vuelve a poner en Mis datos y se comprueba de nuevo
        cuentas.cuentas_col.update_one({"_id": ObjectId(cuenta_id)}, {"$unset": {"documento": ""}})
        return _volver("/sitio/cuentas", ok="Listo: puede volver a poner su documento en Mis datos.")
    if accion != "cerrar-sesiones":
        cuentas.cuentas_col.update_one({"_id": ObjectId(cuenta_id)}, {"$set": {"bloqueada": accion == "suspender"}})
    if accion != "reactivar":
        cuentas.cerrar_todas(cuenta_id)
    return _volver("/sitio/cuentas", ok="Cuenta actualizada.")


# ── Ficha del evento ──────────────────────────────────────────────────────────

def contexto_evento(evento: dict) -> dict:
    eid = str(evento["_id"])
    filas = list(ordenes.ordenes_col.find({"tipo": "evento", "evento_id": eid, "estado": {"$ne": "anulada"}})
                 .sort("created_at", -1))
    for o in filas:
        o["_id"] = str(o["_id"])
    return {
        "niveles": eventos.NIVELES, "niveles_apertura": eventos.NIVELES_APERTURA, "cobros": eventos.COBROS,
        "defecto": config.cargar().get("grabacion_nivel_defecto", "socios"),
        "vigente": eventos.nivel_vigente(evento), "partes": eventos.grabaciones_de(evento),
        "afectaciones": tributos.AFECTACIONES, "afectacion": eventos.afectacion(evento),
        "tasa_igv": catalogos.get_facturacion()["tasa_igv"],
        "precio_texto": eventos.texto_precio(evento), "ordenes": filas, "estados": ordenes.ESTADOS,
        # Filas del editor de grabaciones: la primera es link_grabacion (+ grabacion_titulo).
        "filas_grabacion": ([{"titulo": evento.get("grabacion_titulo") or "", "url": evento.get("link_grabacion") or ""}]
                            if evento.get("link_grabacion") else [])
                           + [{"titulo": g.get("titulo") or "", "url": g.get("url") or ""}
                              for g in evento.get("grabaciones_extra") or []],
        "cobrado": sum(float(o.get("monto_pagado") or 0) for o in filas if o.get("estado") == "confirmada"),
        "publicable": eventos.publicable(evento),
        # Imagen de la página web: la subida por el equipo o la prediseñada (se arma con los datos de la ficha).
        "imagen": portadas.imagen_evento({**evento, "_id": eid}), "imagen_propia": bool(evento.get("portada_web_id")),
    }


def _fecha(valor: str, nombre: str) -> str:
    if not (valor or "").strip():
        return ""
    try:
        return date.fromisoformat(valor.strip()).isoformat()
    except ValueError:
        raise ValueError(f"{nombre}: fecha no válida.")


def _monto(valor: str, nombre: str) -> float:
    try:
        n = round(float((valor or "0").replace(",", ".")), 2)
    except ValueError:
        raise ValueError(f"{nombre}: monto no válido.")
    if not 0 <= n < 100000:
        raise ValueError(f"{nombre}: monto no válido.")
    return n


@router.post("/eventos/{evento_id}/web")
async def evento_web(request: Request, evento_id: str):
    ev = eventos.por_id(evento_id)
    if not ev:
        raise HTTPException(404)
    f, ruta = await _form(request), f"/eventos/{evento_id}"
    try:
        cobro = f.get("cobro") if f.get("cobro") in eventos.COBROS else ""
        inscribe = f.get("inscripcion_web") == "1"
        if inscribe and not cobro:
            raise ValueError("Para recibir inscripciones define si el evento es gratuito o de pago.")
        socio, publico = 0.0, 0.0
        if cobro == "pago":
            socio = _monto(f.get("precio_socio", ""), "Precio de socio")
            publico = _monto(f.get("precio_publico", ""), "Precio para no socios")
            if not (socio or publico):
                raise ValueError("Un evento de pago necesita al menos un precio mayor a cero.")
            afect = f.get("tipo_afectacion") if f.get("tipo_afectacion") in tributos.AFECTACIONES else ""
            if not (afect or catalogos.get_facturacion()["afectacion_por_tipo"].get("evento")):
                raise ValueError("Elige si la entrada lleva IGV, es exonerada o inafecta.")
        else:
            afect = ""
    except ValueError as e:
        return _volver(ruta, error=str(e))
    cambios = {"inscripcion_web": inscribe, "cobro": cobro, "tipo_afectacion": afect, "precio_socio": socio, "precio_publico": publico}
    if cobro:
        # «precio» es el texto que ya usan la ficha, los correos y el agente: se deriva de los montos.
        cambios["precio"] = eventos.texto_precio({**ev, **cambios}).replace(" ", " ")
    pdb.eventos_col.update_one({"_id": ObjectId(evento_id)}, {"$set": cambios})
    catalogos.invalidar()
    return _volver(ruta, ok="Configuración de la web guardada.")


@router.post("/eventos/{evento_id}/imagen-web")
async def evento_imagen_web(evento_id: str, archivo: UploadFile | None = File(None), quitar: str = Form("")):
    """Reemplaza la imagen prediseñada del evento en la página web (o vuelve a ella con «quitar»)."""
    ev = eventos.por_id(evento_id)
    if not ev:
        raise HTTPException(404)
    ruta = f"/eventos/{evento_id}"
    if quitar == "1":
        pdb.eventos_col.update_one({"_id": ObjectId(evento_id)}, {"$unset": {"portada_web_id": ""}})
        return _volver(ruta, ok="La web vuelve a usar la imagen prediseñada.")
    if not archivo or not archivo.filename:
        return _volver(ruta, error="Elige una imagen (JPG, PNG o WebP).")
    try:
        img_id = imagenes.guardar(await archivo.read(imagenes.MAX_ORIGINAL + 1), "evento-web", lado=1600)
    except ValueError as e:
        return _volver(ruta, error=str(e))
    pdb.eventos_col.update_one({"_id": ObjectId(evento_id)}, {"$set": {"portada_web_id": img_id}})
    return _volver(ruta, ok="Imagen de la página web actualizada.")


MAX_PARTES = 12


def partes_de_formulario(titulos: list[str], urls: list[str]) -> list[dict]:
    """Filas «título + enlace» del editor → [{titulo, url}]. Las filas vacías se ignoran; ValueError si un enlace no sirve."""
    partes = []
    for n, (titulo, url) in enumerate(zip(titulos, urls), 1):
        titulo, url = (titulo or "").strip()[:80], (url or "").strip()
        if not url and not titulo:
            continue
        if not url:
            raise ValueError(f"Fila {n} («{titulo}»): falta el enlace.")
        if not config.url_segura(url).startswith("https://"):
            raise ValueError(f"Fila {n}: el enlace debe empezar con https://")
        partes.append({"titulo": titulo, "url": url})
    if len(partes) > MAX_PARTES:
        raise ValueError(f"Como máximo {MAX_PARTES} partes por evento.")
    return partes


@router.post("/eventos/{evento_id}/grabacion")
async def evento_grabacion(request: Request, evento_id: str):
    """Grabación del evento: sus partes (título + enlace) y quién puede verla. La usan la web y el agente."""
    ev = eventos.por_id(evento_id)
    if not ev:
        raise HTTPException(404)
    form, ruta = await request.form(), f"/eventos/{evento_id}"
    f = {k: v for k, v in form.items() if isinstance(v, str)}
    try:
        partes = partes_de_formulario([str(x) for x in form.getlist("grab_titulo")],
                                      [str(x) for x in form.getlist("grab_url")])
        nivel = f.get("grabacion_nivel") if f.get("grabacion_nivel") in eventos.NIVELES else ""
        ap_fecha = _fecha(f.get("apertura_fecha", ""), "Apertura")
        ap_nivel = f.get("apertura_nivel") if f.get("apertura_nivel") in eventos.NIVELES_APERTURA else ""
        if bool(ap_fecha) != bool(ap_nivel):
            raise ValueError("La apertura programada necesita fecha y a quién se abre.")
        desde = _fecha(f.get("grabacion_desde", ""), "Disponible desde")
        if ap_fecha and desde and ap_fecha < desde:
            raise ValueError("La apertura no puede ser antes de que la grabación esté disponible.")
    except ValueError as e:
        return _volver(ruta, error=str(e))
    primera = partes[0] if partes else {"titulo": "", "url": ""}
    extra = [{"titulo": p["titulo"] or f"Parte {n}", "url": p["url"]} for n, p in enumerate(partes[1:], 2)]
    pdb.eventos_col.update_one({"_id": ObjectId(evento_id)}, {"$set": {
        "link_grabacion": primera["url"], "grabacion_titulo": primera["titulo"], "grabaciones_extra": extra,
        "grabacion_nivel": nivel, "grabacion_desde": desde,
        "grabacion_apertura": {"fecha": ap_fecha, "nivel": ap_nivel} if ap_fecha else {},
    }})
    catalogos.invalidar()
    sin_youtube = [p["titulo"] or p["url"] for p in partes if not eventos.youtube(p["url"])]
    aviso = (f" Ojo: {', '.join(sin_youtube)} no es de YouTube; en la web se verá como enlace y no como video."
             if sin_youtube else "")
    return _volver(ruta, ok=("Grabación guardada." if partes else "Grabación quitada.") + aviso)


@router.post("/eventos/{evento_id}/inscripcion-web")
async def evento_inscribir(request: Request, evento_id: str, tareas: BackgroundTasks):
    """Inscripción que hace el equipo. Si es de pago queda por pagar: se confirma en Sitio web → Pagos."""
    ev = eventos.por_id(evento_id)
    if not ev:
        raise HTTPException(404)
    f, ruta = await _form(request), f"/eventos/{evento_id}"
    mid = f.get("member_id", "").strip().upper()
    email = f.get("email", "").strip().lower()
    nombre = dato_persona(f.get("nombre"), 120)
    socio = None
    if mid:
        m = pdb.members_col.find_one({"member_id": mid})
        if not m:
            return _volver(ruta, error="Ese número de socio no existe.")
        nombre = nombre or f"{m.get('nombres', '')} {m.get('apellidos', '')}".strip().title()
        email = email or pdb.correo_principal(m).strip().lower()
        # El precio de socio es solo para socios activos, igual que en la web.
        socio = mid if m.get("estado") == "activo" else None
    if not email_valido(email) or not nombre:
        return _volver(ruta, error="Faltan el nombre o un correo válido.")
    try:
        o, creada = ordenes.inscribir(evento_id, {"id": "", "email": email, "nombre_completo": nombre,
                                                  "member_id": socio}, _usuario(request), del_equipo=True)
    except ordenes.Invalido as e:
        return _volver(ruta, error=str(e))
    if not creada:
        return _volver(ruta, error="Esa persona ya tiene una inscripción en este evento.")
    if f.get("avisar") == "1":
        tareas.add_task(avisos.de_orden, o)
    resp = _volver(ruta, ok="Inscripción registrada." if o["estado"] == "confirmada"
                   else "Inscripción registrada por pagar: confírmala en Sitio web → Pagos al recibir el abono.")
    resp.background = tareas
    return resp


@router.post("/eventos/{evento_id}/asistencia-web/{orden_id}")
async def evento_asistencia(request: Request, evento_id: str, orden_id: str):
    o = ordenes.por_id(orden_id)
    if not o or o.get("evento_id") != evento_id:
        raise HTTPException(404)
    valor = (await _form(request)).get("asistio", "")
    try:
        ordenes.marcar_asistencia(orden_id, None if valor == "" else valor == "1")
    except ordenes.Invalido as e:
        return _volver(f"/eventos/{evento_id}", error=str(e))
    return _volver(f"/eventos/{evento_id}", ok="Asistencia guardada.")
