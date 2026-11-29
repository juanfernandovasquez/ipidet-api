"""Carga la Convocatoria 2026 de admisión (documento «Cronograma postulantes IPIDET 2026», 2026-11-29),
los requisitos de admisión si el catálogo está vacío, y asigna a ella las postulaciones abiertas sin convocatoria.

Idempotente: si ya existe una convocatoria 2026 no la toca (las fechas se editan en Postulantes → Cronograma);
no pisa requisitos ya cargados; solo asigna postulaciones que no tienen convocatoria.

    python migrate_convocatorias.py --probar    # solo cuenta
    python migrate_convocatorias.py
"""
import sys

from config import catalogos
from config.mongo_client import db

CONVOCATORIA = {
    "nombre": "Convocatoria 2026", "anio": "2026", "publicada": True, "correos_envio": ["ipidet@ipidet.org", "administracion@ipidet.org"],
    "nota_web": "Las cuotas (S/ 780 de ingreso y S/ 780 de cuota anual ordinaria) se pagan solo si eres admitido.",
    "hitos": [
        # El documento dice «Del lunes 5 al viernes 27 de noviembre»; el 5 de noviembre de 2026 es jueves.
        {"tipo": "recepcion", "nombre": "Recepción de postulaciones", "desde": "2026-11-05", "hasta": "2026-11-27", "nota": ""},
        {"tipo": "entrevistas", "nombre": "Entrevistas ante el Comité Calificador", "desde": "2026-12-01", "hasta": "2026-12-02",
         "nota": "Se comunica el horario a cada postulante."},
        {"tipo": "asamblea", "nombre": "Asamblea General Extraordinaria: decisión de admisión", "desde": "2026-12-17", "hasta": "", "nota": ""},
        {"tipo": "resultados", "nombre": "Comunicación de resultados y pago de cuotas", "desde": "2026-12-18", "hasta": "2026-12-23", "nota": ""},
        {"tipo": "ceremonia", "nombre": "Ceremonia especial de incorporación", "desde": "2026-12-30", "hasta": "", "nota": ""},
    ],
}
REQUISITOS = [
    {"id": "egresado", "label": "Egresado de uno o más centros de estudios universitarios"},
    {"id": "cv", "label": "Currículum vitae no documentado"},
    {"id": "formulario", "label": "Formulario de admisión firmado por dos asociados con 5 años o más, en papel membretado"},
    {"id": "entrevista", "label": "Demostró su interés por el derecho tributario ante el Comité Calificador"},
]


def main(probar: bool) -> None:
    from webapp import convocatorias
    ya = db.convocatorias.find_one({"anio": "2026"})
    if ya:
        cid = str(ya["_id"])
        print("Convocatoria 2026: ya existe, no se toca.")
    elif probar:
        cid = None
        print("Convocatoria 2026: se crearía (publicada).")
    else:
        cid = convocatorias.guardar(CONVOCATORIA, usuario="migrate_convocatorias")
        print("Convocatoria 2026: creada.")

    if catalogos.get_catalogo("requisitos_admision"):
        print("Requisitos de admisión: ya hay, no se tocan.")
    elif probar:
        print(f"Requisitos de admisión: se cargarían {len(REQUISITOS)}.")
    else:
        catalogos.set_catalogo("requisitos_admision", REQUISITOS)
        print(f"Requisitos de admisión: {len(REQUISITOS)} cargados.")

    q = {"etapa": {"$in": list(catalogos.ETAPAS_POSTULANTE_ABIERTAS)}, "convocatoria_id": {"$in": [None, ""]}}
    n = db.postulantes.count_documents(q)
    if probar or not cid:
        print(f"Postulaciones abiertas sin convocatoria: {n} (se asignarían a la 2026).")
        return
    from datetime import datetime, timezone
    r = db.postulantes.update_many(q, {"$set": {"convocatoria_id": cid, "updated_at": datetime.now(timezone.utc)},
                                       "$push": {"historial": {"fecha": datetime.now(timezone.utc), "accion": "convocatoria",
                                                               "usuario": "migrate_convocatorias", "detalle": "Convocatoria 2026"}}})
    db.postulantes.update_many({"entrevista_fecha": {"$exists": False}}, {"$set": {"entrevista_fecha": "", "entrevista_hora": ""}})
    print(f"Postulaciones asignadas a la Convocatoria 2026: {r.modified_count}.")


if __name__ == "__main__":
    main("--probar" in sys.argv)
