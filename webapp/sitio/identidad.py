"""Quién es la persona: su documento se pide una sola vez, al crear la cuenta (decisión del usuario, 2026-12-25).

- Con DNI, los nombres y apellidos los trae la consulta oficial y no se escriben a mano. El servidor los vuelve a
  consultar al guardar: nunca se confía en lo que manda el navegador.
- Las cuentas y socios anteriores a esto siguen igual, sin documento y sin bloqueos: cuando lo agregan en «Mis datos»
  pasa por la misma comprobación (`agregar_en_mis_datos`).
- Con otro documento, o si la consulta no responde, se escriben y quedan sin comprobar (`verificado: False`).
- Todo lo demás lee `web_cuentas.documento` y el nombre de la cuenta: solicitud de admisión, boleta, ficha de Público y
  alta como socio. En un socio, el DNI vive en su ficha del padrón.
- Un DNI no prueba quién escribe: tenerlo nunca da acceso de socio. Eso lo decide solo el correo verificado.
- La consulta muestra el nombre de un DNI: solo con el correo ya verificado, sin cuenta terminada y con topes.
"""
import re

from config.mongo_client import db
from webapp import consulta_documento
from webapp.sitio import cuentas
from webapp.sitio.admision import TIPOS_DOCUMENTO

POR_CUENTA, POR_IP, POR_DIA = 6, 20, 80      # consultas de DNI al día


class Invalido(ValueError):
    def __init__(self, campo: str, mensaje: str):
        super().__init__(mensaje)
        self.campos = {campo: mensaje}


def oficial(p: dict, dni: str, ip: str) -> dict:
    """Nombre oficial del DNI o {error}, con los topes del día. Pasados, la persona escribe su nombre."""
    if not consulta_documento.en_memoria(dni):
        for clave, tope in ((f"dni-cuenta:{p['id']}", POR_CUENTA), (f"dni-ip:{ip}", POR_IP), ("dni-web", POR_DIA)):
            if not cuentas.permitido(clave, tope, 86400):
                return {"error": "tope"}
    return consulta_documento.persona_de_dni(dni)


def leer_documento(datos: dict) -> tuple[str, str]:
    tipo = str(datos.get("tipo_documento") or "")
    numero = re.sub(r"[^0-9A-Za-z]", "", str(datos.get("numero_documento") or "")).upper()[:12]
    if tipo not in TIPOS_DOCUMENTO:
        raise Invalido("tipo_documento", "Elige tu tipo de documento.")
    if tipo == "dni" and (not re.fullmatch(r"[0-9]{8}", numero) or numero == "00000000"):
        raise Invalido("numero_documento", "El DNI tiene 8 dígitos.")
    if tipo != "dni" and not re.fullmatch(r"[0-9A-Z]{6,12}", numero):
        raise Invalido("numero_documento", "Revisa el número: entre 6 y 12 letras o números.")
    return tipo, numero


def _exigir_libre(p: dict, tipo: str, numero: str, mid: str | None) -> None:
    from bson import ObjectId
    from webapp import db as pdb
    for otra in cuentas.cuentas_col.find({"documento.numero": numero, "documento.tipo": tipo,
                                          "_id": {"$ne": ObjectId(p["id"])}}, {"email": 1}):
        # Un socio puede entrar con dos correos de su misma ficha; un postulante, con los que el equipo unió en la suya
        if mid:
            misma = (cuentas.socio_de(otra["email"]) or {}).get("member_id") == mid
        else:
            suya, de_otra = (pdb.ficha_publico_de(e, {"_id": 1}) for e in (p["email"], otra["email"]))
            misma = bool(suya and de_otra and suya["_id"] == de_otra["_id"])
        if not misma:
            raise Invalido("numero_documento", "Ya hay una cuenta con este documento. Ingresa con el correo que usaste o escríbenos.")


def resolver(p: dict, datos: dict, ip: str) -> dict:
    """Valida lo que envió y devuelve {tipo, numero, verificado, nombre, apellido}, sin guardar nada."""
    from webapp.web_publica import dato_persona
    tipo, numero = leer_documento(datos)
    socio = p.get("socio_detectado")
    _exigir_libre(p, tipo, numero, (socio or {}).get("member_id"))
    of = oficial(p, numero, ip) if tipo == "dni" else {"error": "otro documento"}
    if of.get("error"):
        nombre, apellido = dato_persona(datos.get("nombre"), 80), dato_persona(datos.get("apellido"), 80)
        for campo, valor, falta in (("nombre", nombre, "Escribe tus nombres."), ("apellido", apellido, "Escribe tus apellidos.")):
            if not valor:
                raise Invalido(campo, falta)
    else:
        nombre, apellido = of["nombres"].title(), of["apellidos"].title()
    if socio:
        actual = str(socio.get("dni") or "").strip()
        if tipo == "dni" and re.fullmatch(r"[0-9]{8}", actual) and actual != numero:
            raise Invalido("numero_documento", "No coincide con el DNI de tu ficha de asociado. Revísalo o escríbenos.")
        if not of.get("error") and actual != numero and consulta_documento.comparar(
                f"{socio.get('nombres') or ''} {socio.get('apellidos') or ''}", of) == "otro":
            raise Invalido("numero_documento", "Este DNI no corresponde al asociado de este correo. Revísalo o escríbenos.")
    return {"tipo": tipo, "numero": numero, "verificado": not of.get("error"), "nombre": nombre, "apellido": apellido}


def guardar(p: dict, ident: dict) -> None:
    """Deja el documento y el nombre en la cuenta y, si es socio y su ficha no tenía DNI, también en su ficha."""
    from bson import ObjectId
    from webapp.sitio import config, perfil_socio
    socio = p.get("socio_detectado")
    if socio and ident["tipo"] in ("dni", "ce") and ident["numero"].isdigit() and str(socio.get("dni") or "") != ident["numero"]:
        try:
            perfil_socio.actualizar(socio["member_id"], {"dni": ident["numero"]}, p["email"])
        except ValueError as e:
            raise Invalido("numero_documento", str(e))
    cuentas.cuentas_col.update_one({"_id": ObjectId(p["id"])}, {"$set": {
        "documento": {k: ident[k] for k in ("tipo", "numero", "verificado")},
        "nombre": ident["nombre"], "apellido": ident["apellido"], "updated_at": config.ahora()}})


def a_publico(prospecto_id: str, ident: dict) -> None:
    """Su ficha de Público dice lo mismo que su cuenta (de ahí salen su postulación, su comprobante y su alta)."""
    from bson import ObjectId
    db.publico.update_one({"_id": ObjectId(prospecto_id)}, {"$set": {
        "nombre": ident["nombre"], "apellido": ident["apellido"],
        **({"dni": ident["numero"]} if ident["tipo"] == "dni" else {})}})


def para_boleta(p: dict, datos: dict) -> dict:
    """La boleta de quien tiene DNI en su cuenta sale siempre a su nombre: no se escribe otra vez al pagar."""
    doc = p.get("documento") or {}
    if datos.get("comp_tipo") == "factura" or doc.get("tipo") != "dni":
        return datos
    return {**datos, "dni": doc["numero"], "comp_nombre": p["nombre_completo"]}


def otro_socio(numero: str, member_id: str | None) -> str:
    """N.º del socio que tiene ese DNI con otro correo (para avisar al equipo; nunca da acceso)."""
    m = db.members.find_one({"dni": numero, "member_id": {"$ne": member_id}}, {"member_id": 1})
    return m["member_id"] if m else ""
