"""Qué se le puede facturar a un socio: lo que debe y lo que ya pagó sin comprobante. Lo muestra el constructor de
comprobantes al elegir al asociado, para agregarlo con un toque. Solo lee: qué cobra el comprobante lo elige la persona,
y cada opción ya trae las llaves de su pago (`payment_id`, `tipo_pago`, `cuota_numero`, `producto_id`; R8 y R16)."""
from config import catalogos
from webapp import db as pdb, fraccionamiento, tributos, variables_correo

_CAMPOS = {"periodo": 1, "estado": 1, "producto_id": 1, "cuotas": 1, "monto_objetivo": 1, "monto_total": 1,
           "pagos_parciales": 1, "descuento": 1, "acuerdo": 1, "en_acuerdo": 1, "comprobante_id": 1,
           "comprobante_emitido": 1, "num_comprobante": 1, "fecha_pago": 1, "medio_pago": 1}


def _ya_en_comprobante(pagos: list[dict], excluir: str) -> dict[tuple, dict]:
    """{(payment_id, tipo_pago, cuota): {id, numero, borrador}} de lo que ya cobra otro comprobante. Una consulta."""
    pids = [str(p["_id"]) for p in pagos]
    out: dict[tuple, dict] = {}
    if not pids:
        return out
    for c in pdb.comprobantes_col.find(
            {"items.payment_id": {"$in": pids}, "estado": {"$ne": "anulado"}, "tipo": {"$in": ["boleta", "factura", "recibo"]}},
            {"items.payment_id": 1, "items.tipo_pago": 1, "items.cuota_numero": 1, "items.nc_id": 1, "numero": 1, "estado": 1}):
        if str(c["_id"]) == excluir:
            continue
        for it in c.get("items") or []:
            if it.get("payment_id") in pids and not it.get("nc_id"):
                cuota = it.get("cuota_numero") if it.get("tipo_pago") == "cuota" else None
                out[(it["payment_id"], it.get("tipo_pago"), cuota)] = {
                    "id": str(c["_id"]), "numero": c.get("numero") or "", "borrador": c.get("estado") == "pre_registrado"}
    return out


def de_socio(member_id: str, excluir: str = "") -> dict:
    """{categoria, lineas, avisos}. `lineas`: lo que se puede poner en el comprobante, del año más antiguo al más nuevo;
    `grupo` = debe | sin_comprobante. La que trae `impide` se muestra, pero no se puede agregar.
    `excluir`: el comprobante que se está editando."""
    socio = pdb.members_col.find_one({"member_id": member_id},
                                     {"member_id": 1, "tipo_socio": 1, "ubicacion": 1, "estado": 1, "categoria_historial": 1})
    if not socio:
        return {"categoria": "", "lineas": [], "avisos": []}
    from webapp.sitio import ordenes
    pagos = list(pdb.payments_col.find({"member_id": member_id}, _CAMPOS).sort("periodo", 1))
    productos = {str(x["_id"]): x for x in pdb.productos_col.find(
        {"tipo": {"$in": list(tributos.TIPOS_QUE_SALDAN_CUOTA)}},
        {"nombre": 1, "tipo": 1, "periodo": 1, "precio": 1, "codigo_sunat": 1, "tipo_afectacion": 1, "activo": 1})}
    de_empresa = pdb.pagos_a_cargo_de_empresa()
    por_verificar = ordenes.pagos_por_verificar() if pagos else {}
    ocupados = _ya_en_comprobante(pagos, excluir)
    categoria = pdb.categoria_socio(socio, pagos).get("categoria") or ""
    precios = {k: float(v.get("precio") or 0) for k, v in productos.items()}
    precios[("productos_cargados",)] = True
    tipos: dict = {**productos, ("productos_cargados",): True}     # para el IGV de cada línea, sin otra consulta
    lineas, avisos = [], []

    for p in pagos:
        estado, pid, per = p.get("estado"), str(p["_id"]), str(p.get("periodo") or "")
        if estado not in (*catalogos.ESTADOS_CON_DEUDA, "pagado"):
            continue
        prod_id = str(p.get("producto_id") or "")
        if prod_id not in productos:      # un cobro antiguo sin producto: el de su categoría en ese año
            tipo = pdb.CATEGORIA_CUOTA.get(categoria)
            prod_id = next((k for k, v in productos.items() if v.get("tipo") == tipo and v.get("periodo") == per
                            and v.get("activo")), "")
        prod = productos.get(prod_id) or {}
        pago = {**p, "producto_id": prod_id}
        filial = prod.get("tipo") == "cuota_provincia"
        nota = ""
        if socio.get("tipo_socio") in pdb.CATEGORIA_CUOTA and prod.get("tipo") in catalogos.TIPOS_CUOTA \
                and pdb.CATEGORIA_CUOTA[socio["tipo_socio"]] != prod["tipo"]:
            nota = f"Es asociado {socio['tipo_socio']} y este cobro tiene la cuota de {'filial' if filial else 'ordinario'}: revísalo en Cobranzas."

        def agregar(grupo, tipo_pago, monto, titulo, nombre, detalle="", cuota=None, precio=0.0, motivo=""):
            impide, enlace = "", ""
            otro = ocupados.get((pid, tipo_pago, cuota)) or (ocupados.get((pid, "principal", None)) if cuota else None)
            if otro:
                impide = "Ya tiene un borrador por emitir" if otro["borrador"] else f"Ya tiene el comprobante {otro['numero']}"
                enlace = (f"/comprobantes?estado=borradores&ver={otro['id']}" if otro["borrador"]
                          else f"/comprobantes?search={otro['numero']}")
            elif grupo == "debe" and pid in por_verificar:
                impide = "Informó este pago en la página web: confírmalo en Pagos web y su borrador se prepara solo"
                enlace = "/sitio/pagos?vista=por_verificar"
            lineas.append({
                "clave": f"{pid}|{tipo_pago}|{cuota or ''}", "grupo": grupo, "titulo": titulo, "detalle": detalle, "nota": nota,
                "impide": impide, "enlace": enlace, "monto": round(float(monto or 0), 2), "precio": round(precio, 2),
                "descuento_motivo": motivo, "periodo": per, "payment_id": pid, "tipo_pago": tipo_pago, "cuota_numero": cuota,
                "producto_id": prod_id, "producto_nombre": nombre, "codigo_sunat": prod.get("codigo_sunat") or "",
                "tipo_afectacion": tributos.por_defecto({"producto_id": prod_id}, tipos) if prod_id else ""})

        titulo = f"Cuota {per}" + (" filial" if filial else "")
        nombre = prod.get("nombre") or titulo
        con_comprobante = bool(pdb._tiene_comprobante(p) or p.get("num_comprobante"))
        empresa = pdb.a_cargo_de_empresa(p, de_empresa)
        if empresa:
            avisos.append(f"La cuota {per} la debe {empresa['empresa'] or 'su empresa'} (factura {empresa['numero'] or 'al crédito'}).")
            continue
        if p.get("cuotas"):
            if con_comprobante and estado == "pagado":
                continue
            plan = fraccionamiento.descripcion_plan(p)
            n = len(p["cuotas"])
            for c in sorted(p["cuotas"], key=lambda x: x.get("numero") or 0):
                if c.get("comprobante_id") or c.get("num_comprobante"):
                    continue
                pagada = c.get("estado") == "pagado"
                vence = _fecha(c.get("fecha_venc"))
                agregar("sin_comprobante" if pagada else "debe", "cuota", c.get("monto"), f"{titulo} · cuota {c.get('numero')} de {n}",
                        f"{nombre} — cuota {c.get('numero')} de {n}",
                        ("Pagada" + (f" el {_fecha(c.get('fecha_pago'))}" if c.get("fecha_pago") else "")) if pagada
                        else (f"Vence el {vence}" if vence else "Fraccionamiento") + (f" · {plan}" if plan.startswith("cuotas") else ""),
                        cuota=c.get("numero"))
            continue
        if p.get("en_acuerdo"):
            avisos.append(f"La cuota {per} está dentro de su acuerdo de pago: elige la cuota del acuerdo.")
            continue
        if estado == "fraccionamiento":
            avisos.append(f"La cuota {per} está en fraccionamiento, pero sin sus cuotas armadas: complétala en Fraccionamientos.")
            continue
        if estado == "pagado":
            if not con_comprobante:
                monto = pdb.monto_a_cobrar(pago, precios)
                agregar("sin_comprobante", "principal", monto, titulo, nombre, "Pagada" + (
                    f" el {_fecha(p['fecha_pago'])}" if p.get("fecha_pago") else ""), precio=precios.get(prod_id, 0.0),
                    motivo=(p.get("descuento") or {}).get("motivo") or "")
            continue
        saldo = variables_correo.saldo_de_pago(pago, precios)
        if saldo <= 0 and precios.get(prod_id):
            continue
        if estado == "parcial":
            agregar("debe", "principal", saldo, f"{titulo} · saldo", nombre, f"Ya pagó una parte: le falta S/ {saldo:,.2f}")
        else:
            dsc = p.get("descuento") or {}
            agregar("debe", "principal", saldo, titulo, nombre,
                    f"Con descuento de S/ {float(dsc['monto']):,.2f}" if dsc.get("monto") else "",
                    precio=precios.get(prod_id, 0.0), motivo=dsc.get("motivo") or "")
    if socio.get("estado") != "activo":
        avisos.insert(0, "Está retirado del padrón: solo se le cobra lo que quedó debiendo.")
    return {"categoria": categoria, "lineas": lineas, "avisos": avisos}


def _fecha(f) -> str:
    f = str(f or "")[:10]
    return f"{f[8:10]}/{f[5:7]}/{f[:4]}" if len(f) == 10 else ""
