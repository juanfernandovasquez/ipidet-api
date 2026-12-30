"""Carga en Comunicaciones la plantilla para invitar a los asociados a ingresar a la página web (idempotente; no pisa la
que el equipo haya editado ni vuelve a crear la que eliminó). No envía nada.

    python migrate_invitacion_web.py --probar     # solo dice qué haría
    python migrate_invitacion_web.py
"""
import sys
from datetime import datetime, timezone

from webapp import db as pdb

PLANTILLA = {
    "key": "invitacion_web", "orden": 20, "tipo": "socios",
    "nombre": "Página web · Invitación a ingresar por primera vez",
    "asunto": "{{nombre_corto}}, su cuenta de asociado en la nueva página web de IPIDET",
    "cuerpo": (
        "<p>Estimado(a) {{tratamiento}} {{nombre_corto}}:</p>"
        "<p>IPIDET tiene una nueva página web y su cuenta de asociado ya lo espera. No necesita contraseña: "
        "escriba su correo y le enviaremos un código para ingresar.</p>"
        '<p><a href="{{enlace_web}}" style="display:inline-block;background:#1f5130;color:#ffffff;padding:10px 18px;'
        'border-radius:8px;text-decoration:none;font-weight:600">Ingresar a mi cuenta</a></p>'
        "<p>Ingrese con este correo, que es el que tenemos registrado: <strong>{{correo_ingreso}}</strong></p>"
        "<p>Desde su cuenta puede:</p>"
        "<ul><li>Ver el estado de sus cuotas y pagarlas en línea.</li>"
        "<li>Descargar su constancia de asociado.</li>"
        "<li>Ver las grabaciones de nuestros eventos.</li>"
        "<li>Consultar el directorio de asociados y decidir si desea aparecer en él.</li></ul>"
        "<p>Al ingresar, le agradeceremos revisar «Mis datos» y completar su DNI y su celular: los necesitamos para "
        "emitir correctamente sus comprobantes.</p>"
        "<p>Si tiene algún inconveniente, escríbanos a {{org_email}}.</p>"
        "<p>Atentamente,<br><strong>Administración — IPIDET</strong><br>{{org_email}} · {{org_telefono}}</p>"),
}

if __name__ == "__main__":
    existe = pdb.plantillas_col.find_one({"key": PLANTILLA["key"]}, {"_id": 1})
    print("Ya existe: no se toca." if existe else f"+ {PLANTILLA['nombre']}")
    if not existe and "--probar" not in sys.argv:
        pdb.plantillas_col.insert_one({**PLANTILLA, "activa": True, "origen": "invitacion_web",
                                       "created_at": datetime.now(timezone.utc)})
        print("Cargada.")
