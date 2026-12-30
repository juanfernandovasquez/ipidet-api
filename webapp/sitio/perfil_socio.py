"""Datos que el socio actualiza él mismo en Mi cuenta → Mis datos (decisión del usuario, 2026-11-29).

Todo vive en UN solo lugar: su ficha del padrón (`members`). La página web la lee y la escribe directamente, así que lo
que cambie el socio lo ve el equipo en el panel al instante y lo que cambie el equipo lo ve el socio. No hay copias en
la cuenta de la web (`web_cuentas` solo guarda lo propio de la cuenta: aceptación de términos y avisos).

Editables por el socio: DNI, sexo, fecha de nacimiento, celular, LinkedIn, centro de trabajo y un correo alternativo.
El nombre, la profesión, la ubicación y la fecha de ingreso los cambia el equipo (se le muestran sin poder editarlos).
Lo que el socio no tocó se queda exactamente como está en el panel: ni se valida ni se reescribe. Cada cambio queda como comentario en la ficha, con qué cambió y desde qué correo.
"""
import re
from datetime import date

from config.mongo_client import db

SEXOS = {"F": "Femenino", "M": "Masculino"}
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")
ETIQUETAS = {"dni": "DNI", "sexo": "sexo", "fecha_nacimiento": "fecha de nacimiento", "celular": "celular",
             "linkedin": "LinkedIn", "centro_trabajo": "centro de trabajo", "correo_alternativo": "correo alternativo"}


def _texto(v, n: int) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def tratamiento_de(socio: dict) -> str:
    """Para la constancia: «senora» o «senor» según el sexo de la ficha; "" si no está."""
    return {"F": "senora", "M": "senor"}.get((socio or {}).get("sexo") or "", "")


def correo_alternativo(socio: dict) -> str:
    return next((e["email"] for e in socio.get("emails") or [] if e.get("origen") == "web" and not e.get("principal")), "")


def actualizar(member_id: str, datos: dict, email_cuenta: str) -> list[str]:
    """Valida y guarda en la ficha. Devuelve qué cambió. ValueError con un mensaje para el socio."""
    from webapp import db as pdb
    socio = db.members.find_one({"member_id": member_id})
    if not socio:
        raise ValueError("No encontramos tu ficha de asociado.")
    actual = {k: (str(socio.get(k) or "")[:10] if k == "fecha_nacimiento" else str(socio.get(k) or ""))
              for k in ("dni", "sexo", "fecha_nacimiento", "celular", "centro_trabajo", "linkedin")}
    # Solo lo que el socio cambió: un dato antiguo con otro formato (dos celulares, un DNI incompleto) no se altera
    # ni le impide guardar lo demás.
    tocado = {k for k in actual if k in datos and str(datos.get(k) or "").strip() != actual[k].strip()}
    datos = {**datos, **{k: actual[k] for k in actual if k not in tocado}}
    nuevo: dict = {}

    dni = re.sub(r"\D", "", str(datos.get("dni") or ""))
    if "dni" in tocado and dni and not (len(dni) == 8 or 9 <= len(dni) <= 12):
        raise ValueError("El DNI tiene 8 dígitos (el carné de extranjería, de 9 a 12).")
    if "dni" in tocado and dni and db.members.find_one({"dni": dni, "member_id": {"$ne": member_id}}, {"_id": 1}):
        raise ValueError("Ese documento ya figura en la ficha de otro asociado. Escríbenos para revisarlo.")
    nuevo["dni"] = dni

    sexo = str(datos.get("sexo") or "")
    if sexo and sexo not in SEXOS:
        raise ValueError("Elige el sexo de la lista.")
    nuevo["sexo"] = sexo

    nac = str(datos.get("fecha_nacimiento") or "").strip()
    if "fecha_nacimiento" in tocado and nac:
        try:
            f = date.fromisoformat(nac)
        except ValueError:
            raise ValueError("Revisa tu fecha de nacimiento.")
        edad = (date.today() - f).days / 365.25
        if not 15 <= edad <= 110:
            raise ValueError("Revisa tu fecha de nacimiento.")
        nac = f.isoformat()
    nuevo["fecha_nacimiento"] = nac

    nuevo["celular"] = re.sub(r"[^0-9+()/ -]", "", str(datos.get("celular") or ""))[:40].strip()
    nuevo["centro_trabajo"] = _texto(datos.get("centro_trabajo"), 120)
    try:
        nuevo["linkedin"] = actual["linkedin"] if "linkedin" not in tocado else pdb.normalizar_linkedin(_texto(datos.get("linkedin"), 300))
    except ValueError:
        raise ValueError("El LinkedIn debe ser el enlace de tu perfil (linkedin.com/in/…).")

    alterno = str(datos.get("correo_alternativo") or "").strip().lower()[:120]
    if alterno and not _EMAIL.fullmatch(alterno):
        raise ValueError("Revisa el correo alternativo.")
    if alterno and alterno == ((socio.get("asistente") or {}).get("email") or ""):
        raise ValueError("Ese correo es de tu asistente: no puede ser también uno de tus correos.")
    propios = {(e.get("email") or "").strip().lower() for e in socio.get("emails") or []}
    if alterno and alterno not in propios and db.members.find_one(
            {"member_id": {"$ne": member_id}, "emails.email": {"$regex": f"^{re.escape(alterno)}$", "$options": "i"}}, {"_id": 1}):
        raise ValueError("Ese correo ya está en la ficha de otro asociado. Escríbenos para revisarlo.")

    cambios = {k: nuevo[k] for k in nuevo if k in tocado and nuevo[k] != actual[k]}
    if cambios:
        pdb.update_member(member_id, cambios)
    cambiados = [ETIQUETAS[k] for k in cambios]

    previo = correo_alternativo(socio)
    if "correo_alternativo" in datos and alterno != previo:
        # Solo se reemplaza el alternativo que puso el socio; los correos que cargó el equipo no se tocan.
        db.members.update_one({"member_id": member_id}, {"$pull": {"emails": {"origen": "web", "principal": {"$ne": True}}}})
        if alterno and alterno not in propios:
            db.members.update_one({"member_id": member_id}, {"$push": {"emails": {
                "email": alterno, "estado": "habilitado", "principal": False, "origen": "web"}}})
        cambiados.append(ETIQUETAS["correo_alternativo"])

    if cambiados:
        pdb.add_comentario(member_id, f"Actualizó desde la página web ({email_cuenta}): {', '.join(cambiados)}.")
    return cambiados
