"""Consulta de RUC (padrón de SUNAT) y DNI en APISPERU, para no escribir a mano los datos de quien factura o cobra.
La usan el constructor de comprobantes, los proveedores de Egresos y, solo con RUC, la página web.

- Solo lee y propone: no crea ni cambia empresas ni socios; quien factura revisa y guarda.
- Primero mira lo propio (Empresas por RUC, padrón por DNI). Un RUC consultado se recuerda unos días para no gastar
  consultas del plan; el DNI es un dato personal: no se guarda la respuesta.
- Token propio (APISPERU_DNIRUC_TOKEN), distinto del de facturación. Va en la cabecera, nunca en la dirección.
"""
from datetime import datetime, timedelta, timezone

import httpx

from config import settings
from webapp import db as pdb

URL = "https://dniruc.apisperu.com/api/v1"
DIAS_RUC = 15
cache_col = pdb.companies_col.database["consultas_ruc"]


def _pedir(clase: str, numero: str) -> dict:
    """Respuesta de APISPERU o {"error"}. Nunca lanza: sin este servicio se sigue escribiendo a mano."""
    if not settings.APISPERU_DNIRUC_TOKEN:
        return {"error": "La consulta de RUC y DNI aún no está activada.", "sin_token": True}
    try:
        r = httpx.get(f"{URL}/{clase}/{numero}", timeout=10,
                      headers={"Authorization": f"Bearer {settings.APISPERU_DNIRUC_TOKEN}"})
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
    alerta = [v for v, bien in ((datos["estado"], "ACTIVO"), (datos["condicion"], "HABIDO")) if v and v != bien]
    return {"ok": True, "empresa": propia, **datos, "alerta": " y ".join(alerta)}


def _dni(dni: str) -> dict:
    socio = pdb.members_col.find_one({"dni": dni}, {"member_id": 1, "apellidos": 1, "nombres": 1})
    if socio:
        nombre = _texto(f"{socio.get('apellidos') or ''} {socio.get('nombres') or ''}")
        return {"ok": True, "nombre": nombre, "member_id": socio["member_id"]}
    d = _pedir("dni", dni)
    if d.get("error"):
        return {"ok": False, **d}
    nombre = _texto(" ".join(_texto(d.get(k)) for k in ("apellidoPaterno", "apellidoMaterno", "nombres")))
    return {"ok": bool(nombre), "nombre": nombre, **({} if nombre else {"error": "Ese DNI no trae el nombre."})}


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


def ruc_para_la_web(ruc: str) -> dict:
    """Solo lo público del RUC. Nunca un DNI (serviría para averiguar nombres) ni si la empresa ya está registrada."""
    ruc = str(ruc or "").strip()
    d = _ruc(ruc) if pdb.ruc_valido(ruc) else {}
    if not d.get("razon_social"):
        return {"encontrado": False}
    return {"encontrado": True, "razon_social": d["razon_social"][:160], "direccion": d["direccion"][:200],
            "alerta": d["alerta"]}
