"""Consulta de RUC (padrón de SUNAT) y DNI en APISPERU, para no escribir a mano los datos de quien factura o cobra.
La usan el constructor de comprobantes, los proveedores de Egresos y, solo con RUC, la página web.

- Solo lee y propone: no crea ni cambia empresas ni socios; quien factura revisa y guarda. La única excepción es
  `completar_ficha`: el DNI de una boleta ya emitida pasa a la ficha del asociado que no lo tenía.
- Primero mira lo propio (Empresas por RUC, padrón por DNI). Un RUC consultado se recuerda unos días para no gastar
  consultas del plan; el DNI es un dato personal: no se guarda la respuesta (solo se recuerda unos minutos en memoria,
  para que revisar y emitir la misma boleta gaste una consulta).
- `revisar_nombre`: ninguna boleta de la plataforma sale con un nombre que no sea el de su DNI (2026-12-25).
- Token propio (APISPERU_DNIRUC_TOKEN), distinto del de facturación. Va en la cabecera, nunca en la dirección.
"""
import logging
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import httpx
from bson import ObjectId

from config import settings
from webapp import db as pdb

log = logging.getLogger(__name__)
URL = "https://dniruc.apisperu.com/api/v1"
DIAS_RUC = 15
cache_col = pdb.companies_col.database["consultas_ruc"]


def _contar() -> None:
    """Consultas hechas en el mes (Salud → Servicios): el plan gratuito permite 1000. No guarda a quién se consultó."""
    try:
        pdb.config_col.update_one({"_id": "consultas_documento_uso"}, {
            "$inc": {f"meses.{(datetime.now(timezone.utc) - timedelta(hours=5)):%Y-%m}": 1}, "$setOnInsert": {"desde": datetime.now(timezone.utc)}}, upsert=True)
    except Exception as e:   # noqa: BLE001 — contar nunca impide consultar
        log.info("contador de consultas: %s", e)


def _pedir(clase: str, numero: str) -> dict:
    """Respuesta de APISPERU o {"error"}. Nunca lanza: sin este servicio se sigue escribiendo a mano."""
    if not settings.APISPERU_DNIRUC_TOKEN:
        return {"error": "La consulta de RUC y DNI aún no está activada.", "sin_token": True}
    try:
        r = httpx.get(f"{URL}/{clase}/{numero}", timeout=10,
                      headers={"Authorization": f"Bearer {settings.APISPERU_DNIRUC_TOKEN}"})
        _contar()
        d = r.json()
    except (httpx.HTTPError, ValueError):
        return {"error": "El servicio de consulta no responde. Escribe los datos a mano."}
    if r.status_code in (401, 403):
        return {"error": "APISPERU no aceptó el token de consultas. Revisa APISPERU_DNIRUC_TOKEN en Render."}
    if r.status_code == 429:
        return {"error": "Se acabaron las consultas del plan de APISPERU. Escribe los datos a mano."}
    if r.status_code != 200 or not isinstance(d, dict) or d.get("success") is False or str(d.get(clase) or "") != numero:
        return {"error": f"No se encontró ese {clase.upper()}. Revisa el número o escribe los datos a mano."}
    return d


def _texto(v) -> str:
    v = " ".join(str(v or "").split())
    return "" if v in ("-", "--") else v[:300]


def _direccion(d: dict) -> str:
    calle = _texto(d.get("direccion"))
    zona = [z for z in (_texto(d.get(k)) for k in ("distrito", "provincia", "departamento")) if z]
    if not calle or (zona and calle.upper().endswith(zona[-1].upper())) or (zona and zona[0].upper() in calle.upper()):
        return calle
    return f"{calle}, {' - '.join(zona)}" if zona else calle


def _ruc(ruc: str) -> dict:
    emp = pdb.empresa_de(ruc=ruc, campos={"nombre": 1, "razon_social": 1, "ruc": 1})
    propia = {"_id": str(emp["_id"]), "nombre": emp.get("nombre") or emp.get("razon_social") or "", "ruc": ruc} if emp else None
    guardado = cache_col.find_one({"_id": ruc, "fecha": {"$gte": datetime.now(timezone.utc) - timedelta(days=DIAS_RUC)}})
    if guardado:
        datos = guardado["datos"]
    else:
        d = _pedir("ruc", ruc)
        if d.get("error"):
            return {"ok": bool(propia), "empresa": propia, **d}
        datos = {"razon_social": _texto(d.get("razonSocial")), "nombre_comercial": _texto(d.get("nombreComercial")),
                 "direccion": _direccion(d), "estado": _texto(d.get("estado")).upper(),
                 "condicion": _texto(d.get("condicion")).upper()}
        cache_col.replace_one({"_id": ruc}, {"_id": ruc, "datos": datos, "fecha": datetime.now(timezone.utc)}, upsert=True)
    datos["razon_social"] = datos["razon_social"].upper()      # a veces llega «COMPAñIA»
    alerta = [v for v, bien in ((datos["estado"], "ACTIVO"), (datos["condicion"], "HABIDO")) if v and v != bien]
    return {"ok": True, "empresa": propia, **datos, "alerta": " y ".join(alerta)}


_recientes: dict[str, tuple[float, dict]] = {}
_MINUTOS_DNI = 10


def en_memoria(dni: str) -> bool:
    """¿Ya se consultó hace unos minutos? Entonces repetirlo no gasta del plan."""
    return str(dni or "") in _recientes


def persona_de_dni(dni: str) -> dict:
    """{nombres, apellidos, nombre} oficiales de ese DNI o {error}. Siempre del servicio, nunca de nuestro padrón:
    sirve para comprobar lo que tenemos escrito."""
    dni = str(dni or "").strip()
    if not re.fullmatch(r"[0-9]{8}", dni) or dni == "00000000":
        return {"error": "El DNI debe tener 8 dígitos."}
    ahora = time.monotonic()
    for k in [k for k, (t, _) in list(_recientes.items()) if ahora - t > _MINUTOS_DNI * 60]:
        _recientes.pop(k, None)
    if dni in _recientes:
        return _recientes[dni][1]
    d = _pedir("dni", dni)
    if d.get("error"):
        return d
    apellidos = _texto(f"{_texto(d.get('apellidoPaterno'))} {_texto(d.get('apellidoMaterno'))}")
    nombres = _texto(d.get("nombres"))
    if not apellidos or not nombres:
        return {"error": "Ese DNI no trae el nombre."}
    res = {"nombres": nombres, "apellidos": apellidos, "nombre": f"{apellidos} {nombres}"}
    _recientes[dni] = (ahora, res)
    return res


def _palabras(nombre: str) -> list[str]:
    t = unicodedata.normalize("NFKD", nombre or "").encode("ascii", "ignore").decode().upper()
    return sorted(p for p in re.split(r"[^A-Z0-9]+", t) if p)


def comparar(nombre: str, persona: dict) -> str:
    """Un nombre escrito frente al de su DNI (`persona_de_dni`): «igual» (mismas palabras, sin importar orden, tildes ni
    mayúsculas), «parecido» (la misma persona, incompleto o mal escrito: coincide al menos un nombre de pila y un
    apellido; solo los apellidos no basta, dos hermanos los comparten) u «otro»."""
    a = _palabras(nombre)
    if a == _palabras(persona["nombre"]):
        return "igual"
    escritas = set(a) - {"DE", "DEL", "LA", "LAS", "LOS", "Y"}
    pila, apellidos = (escritas & set(_palabras(persona[k])) for k in ("nombres", "apellidos"))
    return "parecido" if pila and apellidos and len(pila | apellidos) >= 2 else "otro"


def revisar_nombre(comp: dict, member: dict | None = None) -> dict:
    """Compara el nombre con que saldría una boleta con el de su DNI: {estado: igual|parecido|otro|sin_consulta|"",
    oficial, mensaje}. "" = no aplica (factura, o boleta sin DNI)."""
    if comp.get("tipo") != "boleta" or comp.get("empresa"):
        return {"estado": ""}
    m = member or {}
    dni = str(comp.get("destinatario_dni") or m.get("dni") or "").strip()
    nombre = comp.get("destinatario_nombre") or f"{m.get('nombres') or ''} {m.get('apellidos') or ''}".strip()
    if not dni or dni == "00000000":
        return {"estado": ""}
    p = persona_de_dni(dni)
    if p.get("error"):
        return {"estado": "sin_consulta", "mensaje": f"No se pudo comprobar el nombre con el DNI {dni}: {p['error']} "
                                                     "Compáralo con su documento antes de emitir."}
    estado = comparar(nombre, p)
    mensaje = {"igual": "", "parecido": f"El DNI {dni} es de {p['nombre']}, pero la boleta dice «{_texto(nombre)}». Saldrá con el nombre "
                                         "de su DNI.",
               "otro": f"El DNI {dni} es de {p['nombre']}, no de «{_texto(nombre)}». Revisa el número de DNI."}[estado]
    return {"estado": estado, "oficial": p["nombre"], "mensaje": mensaje}


def con_nombre_del_dni(comp: dict, member: dict | None = None) -> tuple[dict, dict]:
    """La boleta con el nombre oficial de su DNI (si es la misma persona) y el resultado de `revisar_nombre`. SUNAT no
    pone el nombre a partir del DNI: imprime el que le mandamos. No guarda nada."""
    rev = revisar_nombre(comp, member)
    return ({**comp, "destinatario_nombre": rev["oficial"]} if rev["estado"] == "parecido" else comp), rev


# Lo que no distingue a una empresa de otra
_FORMA_LEGAL = set("S A C R L E I SA SAC SAA SRL EIRL SCRL SOCIEDAD ANONIMA CERRADA ABIERTA CIVIL COMERCIAL RESPONSABILIDAD LIMITADA "
                   "EMPRESA INDIVIDUAL DE DEL LA LAS LOS EL Y EN ASOCIADOS CONSULTORES GRUPO GROUP PERU CIA COMPANIA".split())


def con_razon_social_del_ruc(comp: dict, empresa: dict | None) -> tuple[dict, dict | None, dict]:
    """La factura con la razón social oficial de su RUC: (comprobante, empresa, {estado, mensaje, direccion}). Estado:
    igual | corregida | otra (el RUC es de una empresa distinta: no se emite) | sin_consulta | "" (no aplica).
    `comp["razon_social"]` es lo que se manda a SUNAT y lo que imprime el PDF. No guarda nada."""
    ruc = str((empresa or {}).get("ruc") or "").strip()
    if comp.get("tipo") != "factura" or not pdb.ruc_valido(ruc):
        return comp, empresa, {"estado": ""}
    escrita = _texto(empresa.get("razon_social"))
    d = _ruc(ruc)
    oficial = d.get("razon_social")
    if not oficial:
        return ({**comp, "razon_social": escrita or _texto(comp.get("empresa"))}, empresa,
                {"estado": "sin_consulta", "mensaje": f"No se pudo comprobar la razón social del RUC {ruc}. Revísala antes de emitir."})
    aviso = f"SUNAT indica que el RUC {ruc} está {d['alerta']}." if d.get("alerta") else ""
    if escrita and not (set(_palabras(escrita)) - _FORMA_LEGAL) & set(_palabras(oficial)) and _palabras(escrita) != _palabras(oficial):
        return comp, empresa, {"estado": "otra", "mensaje": f"El RUC {ruc} es de {oficial}, no de «{escrita}». Revisa el RUC o "
                                                            "corrige la razón social en Empresas."}
    igual = _palabras(escrita) == _palabras(oficial)
    if not igual:
        aviso = f"Saldrá con la razón social de su RUC: {oficial}. {aviso}".strip()
    return ({**comp, "razon_social": oficial}, {**empresa, "razon_social": oficial},
            {"estado": "igual" if igual else "corregida", "mensaje": aviso, "direccion": d.get("direccion") or ""})


def _completar_empresa(comp: dict) -> bool:
    """Factura emitida: la empresa queda con la razón social oficial de su RUC y, si le faltaban, su RUC y su dirección.
    El nombre comercial no se toca."""
    empresa = pdb.empresa_de_comprobante(comp)
    if comp.get("estado") != "emitido" or not (empresa or {}).get("_id"):
        return False
    _, nueva, rev = con_razon_social_del_ruc(comp, empresa)
    if rev["estado"] not in ("igual", "corregida"):
        return False
    guardada = pdb.companies_col.find_one({"_id": empresa["_id"]}, {"ruc": 1, "razon_social": 1, "direccion": 1}) or {}
    cambios = {"razon_social": nueva["razon_social"]} if rev["estado"] == "corregida" else {}
    if not guardada.get("ruc") and not pdb.companies_col.find_one({"ruc": empresa["ruc"]}, {"_id": 1}):
        cambios["ruc"] = empresa["ruc"]
    if not guardada.get("direccion") and rev["direccion"]:
        cambios["direccion"] = rev["direccion"]
    if cambios:
        pdb.companies_col.update_one({"_id": empresa["_id"]}, {"$set": cambios})
    return bool(cambios)


def completar_ficha(comp_id: str) -> bool:
    """Boleta emitida a nombre de un asociado (por su llave, `destinatario_id`) cuya ficha no tenía DNI: lo guarda en su
    ficha. Con una factura, completa la empresa (`_completar_empresa`). Nunca reemplaza un DNI ya escrito, ni pone uno que es de otro socio o de otra persona. Un fallo aquí no puede
    afectar a la boleta, que ya está emitida."""
    try:
        comp = pdb.comprobantes_col.find_one({"_id": ObjectId(comp_id)}, {
            "tipo": 1, "estado": 1, "numero": 1, "empresa": 1, "destinatario_id": 1, "destinatario_dni": 1, "destinatario_nombre": 1,
            "empresa_id": 1, "ruc_empresa": 1}) or {}
        if comp.get("tipo") == "factura":
            return _completar_empresa(comp)
        mid, dni = comp.get("destinatario_id"), str(comp.get("destinatario_dni") or "").strip()
        if (comp.get("tipo") != "boleta" or comp.get("estado") != "emitido" or comp.get("empresa") or not mid
                or dni == "00000000" or not re.fullmatch(r"[0-9]{8}", dni)):
            return False
        m = pdb.members_col.find_one({"member_id": mid, "dni": {"$in": [None, ""]}}, {"nombres": 1, "apellidos": 1})
        if not m or pdb.members_col.find_one({"dni": dni}, {"_id": 1}):
            return False
        ficha, oficial = f"{m.get('nombres') or ''} {m.get('apellidos') or ''}", persona_de_dni(dni)
        # Sin consulta, al menos la boleta tiene que decir el mismo nombre que la ficha
        if (_palabras(ficha) != _palabras(comp.get("destinatario_nombre")) if oficial.get("error")
                else comparar(ficha, oficial) == "otro"):
            return False
        r = pdb.members_col.update_one({"member_id": mid, "dni": {"$in": [None, ""]}}, {"$set": {"dni": dni}})
        if r.modified_count:
            pdb.add_comentario(mid, f"DNI completado con el de su boleta {comp.get('numero') or ''}.")
        return bool(r.modified_count)
    except Exception:
        log.exception("No se pudo completar el DNI de la ficha con el comprobante %s", comp_id)
        return False


def _dni(dni: str) -> dict:
    socio = pdb.members_col.find_one({"dni": dni}, {"member_id": 1, "apellidos": 1, "nombres": 1})
    if socio:
        nombre = _texto(f"{socio.get('apellidos') or ''} {socio.get('nombres') or ''}")
        return {"ok": True, "nombre": nombre, "member_id": socio["member_id"]}
    d = persona_de_dni(dni)
    if d.get("error"):
        return {"ok": False, **d}
    return {"ok": True, "nombre": d["nombre"]}


def consultar(numero: str) -> dict:
    """RUC de 11 dígitos (con dígito verificador) o DNI de 8."""
    numero = "".join(c for c in str(numero or "") if c.isdigit() and c.isascii())
    if len(numero) == 8:
        return _dni(numero)
    if pdb.ruc_valido(numero):
        return _ruc(numero)
    return {"ok": False, "error": "El RUC no es válido: revisa los 11 dígitos." if len(numero) == 11
            else "Escribe un RUC de 11 dígitos o un DNI de 8."}


def desde_el_panel(numero: str, email: str) -> dict:
    """La consulta del equipo, con un tope por persona para no agotar el plan."""
    from webapp.sitio import cuentas
    if not cuentas.permitido(f"consulta-doc:{email}", 60, 3600):
        return {"ok": False, "error": "Hiciste muchas consultas seguidas. Espera un rato o escribe los datos a mano."}
    return consultar(numero)


def direccion_de_ruc(ruc: str) -> str:
    """La dirección fiscal que ya tenemos de ese RUC (Empresas o la última consulta), sin gastar otra: la página web no se
    la pide a quien paga (decisión del usuario, 2026-12-29)."""
    guardado = cache_col.find_one({"_id": str(ruc or "")}) or {}
    return ((guardado.get("datos") or {}).get("direccion") or (pdb.empresa_de(ruc=ruc, campos={"direccion": 1}) or {}).get("direccion") or "")[:200]


def ruc_para_la_web(ruc: str) -> dict:
    """Solo lo público del RUC, sin su dirección (se completa aquí adentro). Nunca un DNI (serviría para averiguar nombres) ni si la empresa ya está registrada."""
    ruc = str(ruc or "").strip()
    d = _ruc(ruc) if pdb.ruc_valido(ruc) else {}
    if not d.get("razon_social"):
        return {"encontrado": False}
    return {"encontrado": True, "razon_social": d["razon_social"][:160], "alerta": d["alerta"]}
