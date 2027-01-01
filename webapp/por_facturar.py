"""Qué se le puede facturar a un socio: lo que debe y lo que ya pagó sin comprobante. Lo muestra el constructor de
comprobantes al elegir al asociado, para agregarlo con un toque. Solo lee: qué cobra el comprobante lo elige la persona,
y cada opción ya trae las llaves de su pago (`payment_id`, `tipo_pago`, `cuota_numero`, `producto_id`; R8 y R16).
`precarga` abre el constructor ya lleno desde Cobranzas, Fraccionamientos o la ficha del socio: es el único camino para
registrar un pago (`enlace`)."""
from bson import ObjectId

from config import catalogos
from webapp import db as pdb, fraccionamiento, tributos, variables_correo

_CAMPOS = {"periodo": 1, "estado": 1, "producto_id": 1, "cuotas": 1, "monto_objetivo": 1, "monto_total": 1,
           "pagos_parciales": 1, "descuento": 1, "acuerdo": 1, "en_acuerdo": 1, "comprobante_id": 1,
           "comprobante_emitido": 1, "num_comprobante": 1, "fecha_pago": 1, "medio_pago": 1, "operacion": 1,
           "banco_origen": 1, "empresa_id": 1}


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
                cuota = it.get("cuota_numero") if it.get("tipo_pago") in ("cuota", "parcial") else None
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

        def agregar(grupo, tipo_pago, monto, titulo, nombre, detalle="", cuota=None, precio=0.0, motivo="", parte=None):
            """`parte`: la cuota o el pago parcial ya cobrado, de donde salen su fecha y su medio."""
            impide, enlace = "", ""
            otro = ocupados.get((pid, tipo_pago, cuota)) or (ocupados.get((pid, "principal", None)) if tipo_pago == "cuota" else None)
            una_parte = ocupados.get((pid, "parcial", None)) or {}
            if not otro and tipo_pago == "principal" and una_parte.get("borrador"):
                otro = una_parte          # hay un borrador por una parte: al emitirlo cambia lo que falta
            pagado = {k: (parte or p).get(k) or "" for k in ("fecha_pago", "medio_pago", "operacion", "banco_origen")}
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
                "descuento_motivo": motivo, "periodo": per, "empresa_id": p.get("empresa_id") or "",
                "pagado": pagado if grupo == "sin_comprobante" else {}, "payment_id": pid, "tipo_pago": tipo_pago, "cuota_numero": cuota,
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
                        cuota=c.get("numero"), parte=c)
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
        for c in p.get("pagos_parciales") or []:
            if c.get("monto") and not c.get("comprobante_id") and not c.get("num_comprobante"):
                agregar("sin_comprobante", "parcial", c["monto"], f"{titulo} · pago parcial {c.get('numero')}", f"{nombre} — pago a cuenta",
                        "Pagado" + (f" el {_fecha(c.get('fecha_pago'))}" if c.get("fecha_pago") else ""), cuota=c.get("numero"), parte=c)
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


# ── Un solo camino para registrar un pago: el constructor de comprobantes, ya lleno ──────────────

def clave(payment_id: str, tipo: str = "principal", numero=None) -> str:
    return f"{payment_id}-{tipo}" + (f"-{numero}" if numero not in (None, "") else "")


def enlace(*claves: str, parte: float | None = None) -> str:
    """Abre el constructor con esos pagos ya puestos. `parte`: solo se paga ese monto a cuenta del pago."""
    return "/comprobantes?nuevo=1&cobrar=" + ",".join(claves) + (f"&parte={parte:g}" if parte else "")


def precarga(texto: str, parte: str = "") -> dict:
    """{personas: [{member_id, nombre, dni, lineas}], empresa, pagado, avisos} de `?cobrar=<pago>-<tipo>[-<n>],…`.
    Cada clave se busca en lo que ese socio tiene por facturar hoy: lo que ya tiene comprobante o no existe solo se avisa."""
    pedidas = []
    for x in dict.fromkeys(texto.split(",")):
        p = x.strip().split("-")
        if len(p) in (2, 3) and ObjectId.is_valid(p[0]) and p[1] in ("principal", "cuota", "parcial") and (len(p) == 2 or p[2].isdigit()):
            pedidas.append((p[0], p[1], int(p[2]) if len(p) == 3 else None))
    pedidas = pedidas[:60]
    pagos = {str(p["_id"]): p for p in pdb.payments_col.find(
        {"_id": {"$in": [ObjectId(x[0]) for x in pedidas]}}, {"member_id": 1, "empresa_id": 1})}
    socios = {m["member_id"]: m for m in pdb.members_col.find(
        {"member_id": {"$in": [p["member_id"] for p in pagos.values()]}}, {"member_id": 1, "nombres": 1, "apellidos": 1, "dni": 1})}
    personas, avisos, empresas, pagado = [], [], set(), None
    try:
        monto_parte = round(float(parte or 0), 2)
    except ValueError:
        monto_parte = 0.0
    for mid in dict.fromkeys(pagos[x[0]]["member_id"] for x in pedidas if x[0] in pagos):
        m = socios.get(mid)
        if not m:
            continue
        nombre = f"{m.get('apellidos') or ''} {m.get('nombres') or ''}".strip() or mid
        opciones = {(o["payment_id"], o["tipo_pago"], o["cuota_numero"]): o for o in de_socio(mid)["lineas"]}
        lineas = []
        for pid, tipo, n in (x for x in pedidas if x[0] in pagos and pagos[x[0]]["member_id"] == mid):
            o = opciones.get((pid, tipo, n))
            if not o or o["impide"]:
                avisos.append(f"{nombre}: " + (o["impide"] if o else "ese pago ya no está por registrar") + ".")
                continue
            if monto_parte and len(pedidas) == 1 and tipo == "principal" and o["grupo"] == "debe":
                if monto_parte >= o["monto"]:
                    avisos.append(f"Le falta pagar S/ {o['monto']:,.2f}: se puso ese monto.")
                else:
                    o = {**o, "clave": f"{pid}|parcial|", "tipo_pago": "parcial", "monto": monto_parte, "precio": 0, "descuento_motivo": "",
                         "titulo": f"{o['titulo']} · una parte", "producto_nombre": f"{o['producto_nombre']} — pago a cuenta",
                         "detalle": f"Paga una parte; le quedarán S/ {o['monto'] - monto_parte:,.2f}"}
            lineas.append(o)
            empresas.add(o["empresa_id"])
            pagado = o["pagado"] if pagado in (None, o["pagado"]) else {}     # solo si todos dicen lo mismo
        if lineas:
            personas.append({"member_id": mid, "nombre": nombre, "dni": m.get("dni") or "", "lineas": lineas})
    empresa = None
    if len(empresas) == 1 and ObjectId.is_valid(next(iter(empresas))):
        e = pdb.companies_col.find_one({"_id": ObjectId(next(iter(empresas)))}, {"nombre": 1, "razon_social": 1, "ruc": 1})
        if e and (e.get("ruc") or "").strip():
            empresa = {"_id": str(e["_id"]), "nombre": e.get("razon_social") or e.get("nombre") or "", "ruc": e["ruc"]}
    return {"personas": personas, "empresa": empresa, "pagado": pagado or {}, "avisos": list(dict.fromkeys(avisos))}
