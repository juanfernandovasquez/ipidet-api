"""Carga en Postulantes lo que se revisó en los correos de admisión (idempotente: se puede correr varias veces).

El archivo JSON va fuera del repositorio (tiene datos de personas). Una entrada por persona:

    {"email": "persona@correo.com", "nombre": "...", "apellido": "...", "crear": false,
     "requisitos": {"cv": {"hecho": true, "nota": "CV adjunto al correo del 20/11"}},
     "etapa": "documentos", "nota": "Resumen de en qué está", "proxima_accion": "...",
     "entrevista_fecha": "2026-12-01", "entrevista_hora": "10:00",
     "ultima_comunicacion": {"fecha": "2026-12-04", "de": "postulante", "asunto": "..."},
     "otros_correos": ["otra@correo.com"],
     "novedades": [{"fecha": "2026-12-04", "texto": "Pide factura", "correo_id": ""}]}

Reglas (el equipo manda):
- Un requisito que ya marcó una persona del equipo no se toca; solo los que no tienen marca o los que puso
  esta misma revisión.
- La etapa solo avanza (consulta → documentos → evaluación → aprobado); nunca cierra ni retrocede.
- Próxima acción y entrevista solo se completan si están vacías. La nota no se repite.
- La última comunicación solo se cambia por una más reciente (de: «postulante» o «ipidet»).
- «otros_correos» une la ficha repetida de ese correo, si la hay (`db.agregar_correo_alterno`); solo con sustento.
- «crear»: true registra a quien no estaba (Público + postulación con origen «correo»). Nunca a un socio.

    python migrate_postulantes_correos.py ruta/revision.json --probar   # solo muestra lo que haría
    python migrate_postulantes_correos.py ruta/revision.json
"""
import json
import sys
from datetime import datetime

from bson import ObjectId

from config import catalogos
from webapp import db as pdb

USUARIO = "revisión de correos"
ORDEN = {e: i for i, e in enumerate(catalogos.ETAPAS_POSTULANTE_ABIERTAS)}


def _postulacion(email: str) -> dict | None:
    p = pdb.ficha_publico_de(email, {"_id": 1})
    if not p:
        return None
    pid = str(p["_id"])
    return pdb.postulacion_abierta(pid) or pdb.postulantes_col.find_one({"prospecto_id": pid}, sort=[("created_at", -1)])


def aplicar(e: dict, probar: bool) -> list[str]:
    email = (e.get("email") or "").strip().lower()
    hechos: list[str] = []
    d = _postulacion(email)
    if not d:
        if not e.get("crear"):
            return ["sin postulación en la plataforma (no se crea: falta «crear»)"]
        if pdb._socio_con_email(email):
            return ["es socio: no se registra"]
        hechos.append("nueva postulación")
        if probar:
            return hechos + [f"requisitos: {sum(1 for r in (e.get('requisitos') or {}).values() if r.get('hecho'))}"]
        prospecto_id = pdb.create_prospecto(nombre=e.get("nombre") or email.split("@")[0], apellido=e.get("apellido") or "",
                                            email=email, fuente="correo")
        pid, _ = pdb.crear_postulacion(prospecto_id, origen="correo", usuario=USUARIO)
        d = pdb.postulantes_col.find_one({"_id": ObjectId(pid)})
    pid = str(d["_id"])
    if d.get("etapa") not in ORDEN:
        return hechos + [f"postulación cerrada ({d.get('etapa')}): no se toca"]

    validos = {r["id"] for r in catalogos.get_catalogo("requisitos_admision")}
    actuales = d.get("requisitos") or {}
    for rid, r in (e.get("requisitos") or {}).items():
        if rid not in validos:
            hechos.append(f"requisito desconocido «{rid}»")
            continue
        act = actuales.get(rid) or {}
        if act and act.get("usuario") not in (None, "", USUARIO):
            continue   # lo marcó el equipo
        hecho, nota = bool(r.get("hecho")), (r.get("nota") or "").strip()
        if bool(act.get("hecho")) == hecho and (act.get("nota") or "") == nota:
            continue
        hechos.append(f"{'✓' if hecho else '✗'} {rid}")
        if not probar:
            pdb.marcar_requisito_postulante(pid, rid, hecho, USUARIO, nota=nota)

    campos: dict = {}
    etapa = e.get("etapa")
    if etapa in ORDEN and ORDEN[etapa] > ORDEN[d["etapa"]]:
        campos["etapa"] = etapa
    for k in ("proxima_accion", "entrevista_fecha", "entrevista_hora"):
        if e.get(k) and not d.get(k):
            campos[k] = e[k]
    if campos:
        hechos.append(", ".join(f"{k}={v}" for k, v in campos.items()))
        if not probar:
            pdb.actualizar_postulante(pid, campos, USUARIO)

    uc = e.get("ultima_comunicacion") or {}
    if uc.get("fecha") and uc["fecha"] > ((d.get("ultima_comunicacion") or {}).get("fecha") or ""):
        hechos.append(f"última comunicación {uc['fecha']}")
        if not probar:
            pdb.postulantes_col.update_one({"_id": d["_id"]}, {"$set": {"ultima_comunicacion": {
                "fecha": uc["fecha"], "de": uc.get("de") if uc.get("de") in ("postulante", "ipidet") else "",
                "asunto": (uc.get("asunto") or "")[:200]}}})

    for otro in e.get("otros_correos") or []:
        if probar:
            hechos.append(f"otro correo {otro}")
        else:
            hechos.append(f"{otro}: {pdb.agregar_correo_alterno(pid, otro, USUARIO)}")
    for n in e.get("novedades") or []:
        hechos.append(f"novedad {n['fecha']}")
        if not probar:
            pdb.anotar_novedad_postulante(email, n.get("correo_id") or f"revision:{n['fecha']}",
                                          datetime.fromisoformat(n["fecha"] + "T12:00:00+00:00"), n["texto"], [])

    nota = (e.get("nota") or "").strip()
    if nota and not any(n.get("texto") == nota for n in d.get("notas") or []):
        hechos.append("nota")
        if not probar:
            pdb.agregar_nota_postulante(pid, nota, USUARIO)
    return hechos


def main(ruta: str, probar: bool) -> None:
    with open(ruta, encoding="utf-8") as f:
        entradas = json.load(f)
    for e in entradas:
        try:
            cambios = aplicar(e, probar)
        except ValueError as exc:
            cambios = [f"error: {exc}"]
        print(f"{e.get('email')}: {'; '.join(cambios) if cambios else 'sin cambios'}")
    print("(prueba: no se escribió nada)" if probar else "Listo.")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    main(args[0], "--probar" in sys.argv)
