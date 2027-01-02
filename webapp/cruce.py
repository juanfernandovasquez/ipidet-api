"""Cruce entre los abonos del banco y los comprobantes: qué comprobante puede ser cada abono y por qué.

Un solo motor para los dos lados (pedido del usuario, 2026-12-29): Bancos busca el comprobante de un abono
(`comprobantes_para`, `buscar_en_bancos`) y Comprobantes busca el abono de un comprobante (`abonos_para`).

El estado de cuenta dice más que el monto: «EFECTIVO000» + DNI o RUC de quien deposita, «DE EMPRESA X» (nombre cortado) o
el N.º de la factura que el cliente escribió. Cada dato que coincide es una **razón a la vista**; las que identifican a
quien paga (`IDENTIDAD`) pesan más que el monto, que casi siempre se repite (la misma cuota para todos).

Nada de esto liga solo: ordena la lista y explica, y elige una persona (lo automático sigue siendo por llave exacta,
`bancos._por_llave`). Solo lee; todo sale del lote (`bancos_lote.Lote`), una lectura por colección."""
import re
import unicodedata
from datetime import date

from webapp import bancos_bcp, bancos_lote, forma_pago

TOLERANCIA = 0.005
IDENTIDAD = 40      # puntos desde los que una razón dice quién pagó (no solo cuánto)
DIAS_ANTES = 120    # un abono más antiguo que esto frente al comprobante es de otro pago
_VACIAS = {"DE", "DEL", "LA", "LAS", "LOS", "EL", "Y", "E", "S", "A", "C", "SA", "SAC", "SRL", "SCRL", "EIRL", "SAA", "SCIV", "RL"}
# Palabras que comparten muchas empresas: solas no identifican a nadie
_GENERICAS = {"COMPANIA", "EMPRESA", "SERVICIOS", "GRUPO", "GROUP", "CORPORACION", "CONSULTORES", "CONSULTING", "CONSULTORIA",
              "ASESORES", "ASESORIA", "ASOCIADOS", "ABOGADOS", "ESTUDIO", "PROVEEDORES", "ABONO", "PERU", "PERUANA", "SOCIEDAD",
              "ANONIMA", "CERRADA", "ABIERTA", "CIVIL", "LIMITADA", "RESPONSABILIDAD", "UNIVERSIDAD", "INTERNATIONAL", "INTERNACIONAL", "NEGOCIOS", "TRIBUTARIOS", "CONTADORES", "AUDITORES", "ADVISORS", "ADVISORY"}
_SIN_NOMBRE = re.compile(r"^(EFECTIVO|TRANSF|BCO|BCR|CH O|CHEQUE|TLC|ABONO)")


def normal(texto) -> str:
    """Mayúsculas, sin tildes ni signos: «Compañía S.A.C.» → «COMPANIA S A C»."""
    t = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^0-9A-Z]+", " ", t).strip()


def _pegado(texto) -> str:
    return normal(texto).replace(" ", "")


def _dia(fecha: str) -> str:
    return f"{fecha[8:10]}/{fecha[5:7]}" if fecha else ""


def _distancia(a: str, b: str) -> int | None:
    """Días de `b` a `a` (negativo: `a` es anterior)."""
    try:
        return (date.fromisoformat((a or "")[:10]) - date.fromisoformat((b or "")[:10])).days
    except ValueError:
        return None


def como_monto(texto: str) -> float | None:
    """«780», «1,560.00» o «S/ 780» → número; None si no es un monto."""
    t = re.sub(r"^S/\.?\s*", "", (texto or "").strip(), flags=re.I).replace(",", "")
    return round(float(t), 2) if re.fullmatch(r"\d{1,7}(\.\d{1,2})?", t) else None


# ── Lo que dice el banco de quien paga ───────────────────────────────────────

def quien_paga(mov) -> dict:
    """{dni, ruc, palabras, nombre} de quien hizo el abono: lo que trae la descripción y, si se cargó «Pagos recibidos» de
    Telecrédito, su nombre completo y su RUC o DNI (`bancos_ordenantes`). Acepta también solo la descripción."""
    mov = {"descripcion": mov} if isinstance(mov, str) else mov or {}
    desc, orden = (mov.get("descripcion") or "").upper(), mov.get("ordenante") or {}
    m = re.match(r"EFECTIVO0*((?:10|15|17|20)\d{9})$", desc.replace(" ", ""))
    palabras = [] if _SIN_NOMBRE.match(desc.strip()) else [
        p for p in normal(desc).split() if p not in _VACIAS and not re.search(r"\d", p)]
    return {"dni": orden.get("dni") or bancos_bcp.dni_depositante(desc), "ruc": orden.get("ruc") or (m.group(1) if m else ""),
            "palabras": palabras, "nombre": orden.get("nombre") or ""}


def banco_de(descripcion: str) -> str:
    """Letras del banco desde el que transfirieron: «TRANSF.BCO.BBVA» → BBVA. «BCO.INTEABONO PROVEEDO» no dice cuál es: es
    un abono interbancario de proveedores (uno vino del BIF)."""
    m = re.match(r"(?:TRANSF\.?\s*)?BCO\.\s*(?!INTEABONO)([A-Z]{3,})", (descripcion or "").upper().strip())
    return m.group(1) if m else ""


def _es_banco(nombre: str, letras: str) -> bool:
    """¿El banco del catálogo es el que abrevia el estado de cuenta? Por sus cuatro primeras letras («BCO.SCOT»), o por su
    sigla («BIF» → BanBif)."""
    if len(letras) == 3:
        return _pegado(nombre).endswith(letras)
    return any(p[:4] == letras[:4] for p in normal(nombre).split() if len(p) >= 4 and p != "BANCO")


def mismo_banco(mov, banco: str) -> bool | None:
    """¿El abono viene del banco de origen anotado? None = el estado de cuenta no lo dice, o no se anotó."""
    from config import catalogos
    mov = {"descripcion": mov} if isinstance(mov, str) else mov or {}
    letras = _pegado((mov.get("ordenante") or {}).get("banco")) or banco_de(mov.get("descripcion"))
    if not letras or not banco:
        return None
    if _es_banco(banco, letras):
        return True
    conocido = any(_es_banco(b, letras) for b in catalogos.get_catalogo("bancos"))
    if normal(banco) == "OTRO":
        return not conocido
    return False if conocido else None


def _generica(p: str) -> bool:
    return p in _GENERICAS or (len(p) >= 4 and any(g.startswith(p) for g in _GENERICAS))


def _nombre_coincide(palabras: list[str], nombres: list[str]) -> int:
    """2 = todo lo que trae el banco está en el nombre (su última palabra puede venir cortada); 1 = coincide la primera
    palabra propia; 0 = nada."""
    propias = [p for p in palabras if not _generica(p) and len(p) >= 3]
    if not propias:
        return 0
    mejor = 0
    for n in nombres:
        suyas = [p for p in normal(n).split() if p not in _VACIAS]
        if all(p in suyas or (p == palabras[-1] and any(s.startswith(p) for s in suyas)) for p in palabras):
            return 2
        if propias[0] in suyas:
            mejor = 1
    return mejor


def _nombre_completo_coincide(nombre: str, nombres: list[str]) -> int:
    """El nombre completo de quien transfirió (Telecrédito) frente a los del comprobante. 2 = todas sus palabras propias
    están; 1 = al menos dos (falta o sobra un nombre o un apellido); 0 = una sola no basta («ANA» no es nadie)."""
    propias = {p for p in normal(nombre).split() if p not in _VACIAS and len(p) >= 3 and not _generica(p)}
    mejor = 0
    for n in nombres if propias else []:
        comunes = propias & set(normal(n).split())
        if comunes == propias:
            return 2
        if len(comunes) >= 2:
            mejor = 1
    return mejor


def _claves_depositante(mov: dict) -> set[str]:
    """Con qué se reconoce a un mismo depositante en dos abonos: su RUC, su DNI, su nombre o la misma descripción si trae
    un nombre propio («TRANSF.BCO.BBVA» no es nadie)."""
    q = quien_paga(mov)
    return {k for k in (f"ruc:{q['ruc']}" if q["ruc"] else "", f"dni:{q['dni']}" if q["dni"] else "",
                        f"nombre:{_pegado(q['nombre'])}" if q["nombre"] else "",
                        f"desc:{_pegado(mov.get('descripcion'))}" if any(not _generica(p) for p in q["palabras"]) else "") if k}


def _antes_pago(mov: dict, cache: dict) -> dict[str, str]:
    """{cliente: fecha} de lo que ya se concilió con el mismo depositante (`_claves_depositante`). Quien pagó una vez por
    alguien suele volver a hacerlo. Quien deposita por muchos clientes (Niubiz, Expressnet) no dice nada de ninguno."""
    claves = _claves_depositante(mov)
    if not claves:
        return {}
    if "cruce_previos" not in cache:
        idx: dict = {}
        for m in cache["lote"].todos("bancos_movimientos"):
            if (m.get("monto") or 0) > 0 and (m.get("conciliacion") or {}).get("estado") == "conciliado":
                for k in _claves_depositante(m):
                    idx.setdefault(k, []).append(m)
        cache["cruce_previos"] = idx
    out: dict = {}
    por_id = {}
    for f in fichas(cache):
        por_id.setdefault(f["id"], f["cliente_clave"])
    for m in {str(m["_id"]): m for k in claves for m in cache["cruce_previos"].get(k) or []}.values():
        if str(m["_id"]) == str(mov.get("_id")):
            continue
        for cid in _comprobantes_de(m, cache):
            if por_id.get(cid):
                out[por_id[cid]] = max(out.get(por_id[cid], ""), m["fecha"])
    return out if len(out) <= 3 else {}


def _comprobantes_de(mov: dict, cache: dict) -> list[str]:
    """Comprobantes detrás de lo ligado a un movimiento, por FK."""
    lote, ids = cache["lote"], []
    for v in (mov.get("conciliacion") or {}).get("vinculos") or []:
        if v["tipo"] == "comprobante":
            ids.append(str(v["id"]))
        elif v["tipo"] == "deposito":
            dep = lote.por_id("ingresos_depositos", _oid(v["id"])) or {}
            ids += [p["comprobante_id"] for p in dep.get("partes") or []]
        elif v["tipo"] == "pago":
            ids.append(str((lote.por_id("payments", _oid(v["id"])) or {}).get("comprobante_id") or ""))
    return [i for i in dict.fromkeys(ids) if i]


def _oid(x):
    from webapp.bancos import _oid as oid
    return oid(x)


# ── Cada comprobante, con lo que sirve para reconocerlo ──────────────────────

def con_lote(cache: dict | None) -> dict:
    cache = cache if cache is not None else {}
    return cache if cache.get("lote") else {"lote": bancos_lote.Lote()}


def _medios_tarjeta() -> list[str]:
    from webapp import bancos
    return [x.strip().lower() for r in bancos.get_reglas() if r.get("accion") == "neto"
            for x in (r.get("medio") or "").split(",") if x.strip()]


def _dni_de_admitidos(comprobantes: list) -> dict[str, str]:
    """{postulante_id: DNI} de quienes pagaron su ingreso y quizá aún no son socios (por FK de la línea)."""
    from webapp import bancos, db as pdb
    ids = {bancos._oid(i.get("postulante_id")) for c in comprobantes for i in c.get("items") or []} - {None}
    docs = list(pdb.postulantes_col.find({"_id": {"$in": list(ids)}}, {"prospecto_id": 1, "web.solicitud": 1})) if ids else []
    if not docs:
        return {}
    personas = {str(p["_id"]): p for p in pdb.publico_col.find(
        {"_id": {"$in": [bancos._oid(d.get("prospecto_id")) for d in docs]}}, {"dni": 1})}
    return {str(d["_id"]): pdb._dni_de_postulante(d, personas.get(str(d.get("prospecto_id"))) or {}) for d in docs}


def fichas(cache: dict) -> list[dict]:
    """Una por comprobante vigente (o por cuota, si es una factura al crédito): cliente, asociados, concepto, cuánto falta
    depositar y, si ya está cruzado, con qué."""
    if "cruce_fichas" in cache:
        return cache["cruce_fichas"]
    from webapp import bancos
    lote = cache["lote"]
    empresas = {str(e["_id"]): e for e in lote.todos("companies")}
    movs_de = {}
    for m in lote.todos("bancos_movimientos"):
        for k in m.get("claves") or []:
            movs_de[k] = m
    tarjeta = _medios_tarjeta()
    admitidos = _dni_de_admitidos(lote.todos("comprobantes"))
    out = []
    for c in lote.todos("comprobantes"):
        if (c.get("tipo") == "nota_credito" or c.get("estado") in ("anulado", "pre_registrado") or c.get("anulado_por_nc")):
            continue
        cid = str(c["_id"])
        items = c.get("items") or []
        ids = list(dict.fromkeys([i["member_id"] for i in items if i.get("member_id")] + list(c.get("socios") or [])
                                 + ([c["destinatario_id"]] if c.get("destinatario_id") else [])))
        socios = [(i, lote.socio(i)) for i in ids]
        emp = empresas.get(str(c.get("empresa_id") or "")) or {}
        cliente = c.get("empresa") or c.get("destinatario_nombre") or (bancos._nombre_socio(socios[0][1]) if socios else "")
        ruc = re.sub(r"\D", "", c.get("ruc_empresa") or "")
        dni = re.sub(r"\D", "", c.get("destinatario_dni") or "")
        pagos = [p for p in (lote.por_id("payments", _oid(i.get("payment_id"))) for i in items if i.get("payment_id")) if p]
        medio = c.get("medio_pago") or next((p["medio_pago"] for p in pagos if p.get("medio_pago")), "")
        conceptos = list(dict.fromkeys(i.get("producto_nombre") for i in items if i.get("producto_nombre"))) or \
            [x for x in [c.get("producto_nombre") or c.get("concepto")] if x]
        nombres_socios = [n for n in (bancos._nombre_socio(m) for _, m in socios) if n]
        base = {
            "tipo": "comprobante", "id": cid, "numero_doc": c.get("numero") or "", "clase": c.get("tipo") or "",
            "cliente": cliente, "ruc": ruc, "dni": dni,
            "socios": [n for n in nombres_socios if sorted(normal(n).split()) != sorted(normal(cliente).split())],
            "conceptos": conceptos, "medio": medio, "emision": c.get("fecha_emision") or "", "pago": c.get("fecha_pago") or "",
            "url": f"/comprobantes?search={c.get('numero') or ''}",
            "tarjeta": any(t in medio.lower() for t in tarjeta) if medio else False,
            "cliente_clave": f"ruc:{ruc}" if ruc else f"dni:{dni}" if dni else f"socio:{ids[0]}" if ids else _pegado(cliente),
            "_dnis": {d.lstrip("0") for d in [dni] + [re.sub(r"\D", "", m.get("dni") or "") for _, m in socios]
                      + [admitidos.get(str(i.get("postulante_id") or ""), "") for i in items] if d},
            "_nombres": [n for n in [cliente, c.get("razon_social"), c.get("destinatario_nombre"), emp.get("nombre"),
                                     emp.get("razon_social")] + nombres_socios if n],
        }
        base["banco_origen"] = c.get("banco_origen") or next((p["banco_origen"] for p in pagos if p.get("banco_origen")), "")
        base["_texto"] = " ".join(normal(x) for x in [base["numero_doc"], base["banco_origen"], *base["_nombres"], ruc, dni, *base["_dnis"], *ids,
                                                      *conceptos, medio] if x) + " " + _pegado(base["numero_doc"])
        acreditado = float(c.get("monto_acreditado") or 0)
        cuotas = forma_pago.cuotas_de(c) if c.get("tipo") == "factura" else []
        base["constancias"] = [] if cuotas else c.get("constancias") or []
        base["_texto"] += "".join(" " + normal(x["operacion"]) for x in base["constancias"])
        partes = [(d, p) for d in lote.depositos_vigentes_de(cid) for p in d.get("partes") or [] if p["comprobante_id"] == cid]
        # Ligado sin depósito: el comprobante, uno de los pagos que salda o el pedido web que lo cobró
        r = bancos.registro("comprobante", cid, cache=cache) or {}
        directo = next((movs_de[k] for k in r.get("claves") or [] if k in movs_de), None) if not partes else None
        for q in cuotas or [None]:
            total = round(float(q["monto"]) if q else float(c.get("monto_total") or 0) - acreditado, 2)
            suyas = [(d, p) for d, p in partes if not q or str(p.get("cuota")) == str(q["numero"])]
            falta = round(total - sum(float(p["monto"]) for _, p in suyas), 2) if not directo else 0.0
            en = [f"op. {d['operacion']} del {_dia(d['fecha'])}" + ("" if f"deposito:{d['_id']}" in movs_de else " (sin conciliar)")
                  for d, _ in suyas]
            if directo:
                en = [f"abono del {_dia(directo['fecha'])}"]
            pendiente = next((d for d, _ in suyas if f"deposito:{d['_id']}" not in movs_de), None)
            base["_ops"] = {d.get("operacion_n") for d, _ in partes}
            out.append({**base, "clave": f"comprobante:{cid}" + (f":c{q['numero']}" if q else ""),
                        "cuota": int(q["numero"]) if q else None, "n_cuotas": len(cuotas), "vence": (q or {}).get("fecha_venc") or "",
                        "total": total, "falta": max(falta, 0.0), "cruzado": en, "libre": falta >= TOLERANCIA,
                        "deposito_pendiente": str(pendiente["_id"]) if pendiente and falta < TOLERANCIA else ""})
    cache["cruce_fichas"] = out
    return out


# ── Cuánto se parecen un abono y un comprobante ──────────────────────────────

def operaciones_de(mov: dict) -> set[str]:
    """Los números de operación de un abono: el del BCP y, si vino de otro banco, el de ese banco (Telecrédito lo trae),
    que es el que suele ver en su constancia quien pagó."""
    ops = {bancos_bcp.normal_operacion(x) for x in (mov.get("operacion"), (mov.get("ordenante") or {}).get("operacion"))}
    return {o for o in ops if re.search(r"\d", o)}


def documento_es(mov: dict, numero: str) -> bool:
    """¿El N.º de comprobante que escribió quien pagó es ese? «0000000F0010012» es F001-00012."""
    serie, _, num = (numero or "").partition("-")
    return bool(serie and num.isdigit() and re.search(
        rf"{re.escape(serie.upper())}0*{int(num)}(?!\d)",
        _pegado(mov.get("descripcion")) + " " + _pegado((mov.get("ordenante") or {}).get("documento"))))


def por_constancia(mov: dict, f: dict) -> dict | None:
    """La constancia de ese comprobante con el N.º de operación de este abono (a lo más 45 días), si aún no se usó."""
    ops = operaciones_de(mov)
    if not ops or ops & f["_ops"]:
        return None
    for x in f["constancias"]:
        d = _distancia(mov["fecha"], x.get("fecha") or f["pago"] or f["emision"])
        if x["operacion_n"] in ops and d is not None and abs(d) <= 45:
            return x
    return None


def _muy_anterior(mov: dict, f: dict) -> bool:
    """El dinero entró mucho antes de que existiera el comprobante: es otro pago de la misma persona (p. ej. la cuota de
    2025 frente a la factura de 2026). No se sugiere; al buscar a mano sale con su aviso."""
    fechas = [x for x in (f["emision"], f["pago"]) if x]
    d = _distancia(mov["fecha"], min(fechas)) if fechas else None
    return d is not None and d < -DIAS_ANTES


def comparar(mov: dict, f: dict, previos: dict | None = None) -> dict:
    """{puntos, identidad, exacto, al_dia (fecha de pago registrada ese día o a uno), razones} entre un abono y la ficha de un comprobante."""
    puntos, identidad, razones = 0, 0, []
    q = quien_paga(mov)
    if por_constancia(mov, f):
        identidad += 80
        razones.append(f"la operación {mov.get('operacion')} de su constancia")
    if documento_es(mov, f["numero_doc"]):
        identidad += 70
        razones.append(f"el banco trae el N.º {f['numero_doc']}")
    if q["ruc"] and q["ruc"] == f["ruc"]:
        identidad += 60
        razones.append("el RUC de quien depositó")
    dni = q["dni"] or (q["ruc"][2:10] if q["ruc"].startswith("10") else "")
    if dni and dni.lstrip("0") in f["_dnis"]:
        identidad += 60
        razones.append("el DNI de quien depositó")
    nombre = max(_nombre_coincide(q["palabras"], f["_nombres"]), _nombre_completo_coincide(q["nombre"], f["_nombres"]))
    if nombre == 2:
        identidad += 50
        razones.append("el nombre de quien pagó")
    elif nombre == 1:
        identidad += IDENTIDAD
        razones.append("parte del nombre de quien pagó")
    if (previos or {}).get(f["cliente_clave"]):
        identidad += 45
        razones.append(f"el mismo depositante ya pagó por este cliente el {_dia(previos[f['cliente_clave']])}")
    monto, falta = abs(mov["monto"]), f["falta"] if f["libre"] else f["total"]
    exacto = abs(monto - falta) < TOLERANCIA
    if exacto:
        puntos += 50
        razones.append("mismo monto" if abs(falta - f["total"]) < TOLERANCIA else "justo lo que falta depositar")
    elif identidad:
        puntos += 20 if monto < falta else 10
        razones.append(f"una parte de los S/ {falta:,.2f} que faltan" if monto < falta
                       else f"cubre los S/ {falta:,.2f} y sobra: el abono puede juntar otros comprobantes")
    d, al_dia = _distancia(mov["fecha"], f["pago"]), False
    if d is not None:
        al_dia = abs(d) <= 1
        puntos -= min(abs(d), 30)
        if al_dia:
            razones.append("misma fecha de pago" if d == 0 else "fecha de pago a un día")
    else:
        d = _distancia(mov["fecha"], f["emision"])
        puntos -= 30 if d is None else min(d // 3, 20) if d >= 0 else min(-d // 2, 25)
    banco = mismo_banco(mov, f["banco_origen"])
    if banco:
        puntos += 25
        razones.append(f"viene de {f['banco_origen']}, como dice el comprobante" if normal(f["banco_origen"]) != "OTRO"
                       else "viene de un banco que no está en la lista, como dice el comprobante")
    elif banco is False:
        puntos -= 30
        razones.append(f"ojo: el comprobante dice que pagaron desde {f['banco_origen']}")
    if _muy_anterior(mov, f):
        puntos -= 60
        razones.append("ojo: el abono es de varios meses antes del comprobante")
    if f["tarjeta"] and not identidad:
        puntos -= 40
        razones.append("figura pagado con tarjeta")
    return {"puntos": puntos + identidad, "identidad": identidad, "exacto": exacto, "al_dia": al_dia, "banco": banco, "razones": razones}


def _fila(f: dict, c: dict, mov: dict | None = None) -> dict:
    monto = f["falta"]
    if mov is not None and f["libre"]:
        monto = min(f["falta"], round(abs(mov["monto"]), 2))
    return {**{k: v for k, v in f.items() if not k.startswith("_")}, **c, "monto": monto, "valido": f["libre"], "motivo": "",
            "ya_conciliado": not f["libre"]}


def comprobantes_para(mov: dict, cache: dict) -> list[dict]:
    """Comprobantes por cruzar que pueden ser este abono (mismo monto o alguna señal de quién pagó), el mejor primero."""
    previos = _antes_pago(mov, cache)
    out = []
    for f in fichas(cache):
        if f["libre"] and not _muy_anterior(mov, f):
            c = comparar(mov, f, previos)
            if (c["exacto"] and c["puntos"] > 15) or c["identidad"] >= IDENTIDAD:
                out.append(_fila(f, c, mov))
    return sorted(out, key=lambda r: -r["puntos"])


def _cumple(q: str, texto: str, montos: list[float]) -> bool:
    """Todas las palabras de la búsqueda están (sin importar tildes ni orden); un número también vale como monto."""
    entero = como_monto(q)
    if entero is not None and any(abs(entero - m) < TOLERANCIA for m in montos):
        return True
    pegado = texto.replace(" ", "")
    for p in q.split():
        m, n = como_monto(p), normal(p)
        if m is not None and any(abs(m - x) < TOLERANCIA for x in montos):
            continue
        doc = re.fullmatch(r"([A-Z][A-Z0-9]{3}) ?0*(\d+)", n)   # «F001-2» encuentra F001-00002
        if doc and re.search(rf"{doc[1]} ?0*{doc[2]}(?!\d)", texto):
            continue
        if m is not None:   # un número que no es el monto: parte de un N.º, RUC, DNI o año, dentro de una sola palabra
            if re.search(r"[.,]", p) or not any(p in x for x in texto.split()[:-1]):
                return False
            continue
        if n and not (n.replace(" ", "") in pegado or (not re.search(r"\d", n) and all(x in texto for x in n.split()))):
            return False
    return True


def buscar_en_bancos(mov: dict, q: str, cache: dict, maximo: int = 40) -> list[dict]:
    """La lista de «Buscar comprobante» de un abono. Sin texto, lo que falta cruzar con lo más probable primero; con texto,
    también lo ya cruzado (al final, para saber con qué abono está)."""
    previos, q = _antes_pago(mov, cache), (q or "").strip()
    filas = [_fila(f, comparar(mov, f, previos), mov) for f in fichas(cache)
             if (_cumple(q, f["_texto"], [f["total"], f["falta"]]) if q else f["libre"])]
    filas.sort(key=lambda r: (not r["valido"], -(r["identidad"] >= IDENTIDAD), -r["exacto"], -r["puntos"]))
    return filas[:maximo]


# ── El otro lado: el abono de un comprobante ─────────────────────────────────

def abonos_para(comprobante_id: str, cuota, q: str = "", cache: dict | None = None, maximo: int = 25) -> dict:
    """Abonos del banco para un comprobante. Sin texto, los pendientes que pueden ser (mismo monto o señales de quién pagó;
    si no hay, los de fechas cercanas). Con texto, todos los que coincidan con el N.º de operación, la descripción, el
    monto o la fecha (dd/mm), sin importar la fecha del formulario."""
    cache = con_lote(cache)
    f = next((x for x in fichas(cache) if x["id"] == str(comprobante_id)
              and (cuota in (None, "") or str(x["cuota"]) == str(cuota))), None)
    if not f:
        return {"ok": True, "movimientos": [], "cerca": False}
    from webapp import bancos, ingresos
    q = (q or "").strip()
    filas = []
    numeros = {x["id"]: x["numero_doc"] for x in fichas(cache)}
    for m in cache["lote"].todos("bancos_movimientos"):
        if (m.get("monto") or 0) <= 0:
            continue
        conc = m.get("conciliacion") or {}
        listo = conc.get("estado") == "conciliado"
        if q:
            op = re.sub(r"\D", "", str(m.get("operacion") or ""))
            digitos = q.replace(" ", "")
            por_op = digitos.isdigit() and len(digitos) >= 3 and (digitos.lstrip("0") or "0") in op
            orden = m.get("ordenante") or {}
            texto = " ".join(normal(x) for x in (m.get("descripcion"), orden.get("nombre"), orden.get("ruc"), orden.get("dni"), m.get("operacion")))
            por_op = por_op or (digitos.isdigit() and len(digitos) >= 3 and (digitos.lstrip("0") or "0") in (orden.get("operacion") or ""))
            fecha = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?", q)
            por_fecha = bool(fecha) and m["fecha"][5:10] == f"{int(fecha[2]):02d}-{int(fecha[1]):02d}" and m["fecha"][:4].endswith(fecha[3] or "")
            if not (por_op or por_fecha or _cumple(q, texto, [round(m["monto"], 2)])):
                continue
        elif listo:
            continue
        regla = bancos._regla_de(m)
        c = comparar(m, f, _antes_pago(m, cache))
        d = _distancia(m["fecha"], f["pago"] or f["emision"])
        ligado = ", ".join(dict.fromkeys(numeros.get(i) or "?" for i in _comprobantes_de(m, cache))) if listo else ""
        filas.append({"id": str(m["_id"]), "fecha": m["fecha"], "hora": m.get("hora") or "", "operacion": m.get("operacion") or "",
                      "con_numero": bool(ingresos.operacion_valida(m.get("operacion"))), "descripcion": m.get("descripcion") or "", "ordenante": (m.get("ordenante") or {}).get("nombre") or "",
                      "monto": round(m["monto"], 2), "exacto": c["exacto"], "razones": c["razones"], "conciliado": listo,
                      "ligado": ligado or (conc.get("categoria") or "" if listo else ""), "varios": bool(regla),
                      "_puntos": c["puntos"] - (40 if regla else 0), "_identidad": 0 if _muy_anterior(m, f) else c["identidad"], "_antes": _muy_anterior(m, f),
                      "_dias": abs(d) if d is not None else 999})
    if not q:
        probables = [x for x in filas if (x["exacto"] or x["_identidad"] >= IDENTIDAD) and not x["varios"] and not x["_antes"]]
        cerca = not probables
        filas = probables or [x for x in filas if x["_dias"] <= 7]
    else:
        cerca = False
    filas.sort(key=lambda x: (x["conciliado"], -(x["_identidad"] >= IDENTIDAD), -x["exacto"], -x["_puntos"], x["_dias"]))
    return {"ok": True, "cerca": cerca, "movimientos": [{k: v for k, v in x.items() if not k.startswith("_")} for x in filas[:maximo]]}
