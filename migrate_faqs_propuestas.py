"""Prepara la bandeja de propuestas de FAQs (idempotente; nada queda publicado ni autorizado):
1. Pasa las mejoras que esperaban en la cola de correos (`correos.faq_sugerida` pendiente) a `faqs_propuestas`.
2. Propone FAQs al día con los trámites en línea, con datos que se completan solos ({cuota_lima}, {url_cuenta}…).
   Si el equipo ya aprobó o descartó una, no vuelve a aparecer.

    python migrate_faqs_propuestas.py --probar
    python migrate_faqs_propuestas.py
"""
import sys

from webapp import agente_aprendizaje as ap, agente_saber

MOTIVO = "Al día con la página web: el equipo la revisa antes de usarla"
NUEVAS = [
    ("¿Cómo puedo asociarme a IPIDET?", "Admisión",
     "La postulación se hace en línea en {url_postular}: se ingresa con el correo, se completa un solo formulario con los "
     "datos y el CV, y se piden ahí mismo las firmas digitales de los asociados que lo proponen. No hace falta enviar "
     "documentos por correo. Si no conoce asociados que puedan proponerlo, puede pedir ayuda desde el mismo formulario. El "
     "avance de la postulación se ve en {url_cuenta}."),
    ("¿Cuánto cuesta la cuota anual y se puede pagar en partes?", "Cuotas y pagos",
     "La cuota anual {periodo} es de {cuota_lima} para Lima y de {cuota_provincia} para provincias. La cuota de Lima puede "
     "pagarse hasta en {max_cuotas} cuotas iguales, con tarjeta, depósito o transferencia. Se paga o se fracciona en {url_cuotas}, "
     "ingresando con el correo registrado en IPIDET."),
    ("¿Cómo pago mi cuota o veo cuánto debo?", "Cuotas y pagos",
     "En {url_cuotas}, ingresando con el correo registrado en IPIDET (llega un código, no hay contraseña), se ve lo pendiente "
     "de cada período y se puede pagar. Si ya hizo un depósito o transferencia, puede responder a este correo con la "
     "constancia y el período al que corresponde."),
    ("¿Cómo obtengo mi constancia de asociado?", "Trámites",
     "Los asociados activos la descargan al instante, en PDF, desde {url_cuenta}, en la pestaña Constancias."),
    ("¿Dónde encuentro mi comprobante de pago?", "Cuotas y pagos",
     "En {url_cuenta}, en la pestaña Comprobantes. Si el pago es reciente y aún no aparece, puede escribirnos a {email}."),
    ("¿Pueden emitir factura a nombre de mi empresa?", "Cuotas y pagos",
     "Sí. Si paga en la página web, elija factura y escriba el RUC antes de pagar. Si paga por transferencia, envíenos la "
     "constancia, el RUC, la razón social y el correo donde desea recibir la factura."),
]


def main(probar: bool) -> None:
    from webapp.agente_db import correos_col
    viejas = list(correos_col.find({"faq_sugerida.estado": "pendiente"}, {"faq_sugerida": 1}))
    print(f"Sugerencias en la cola: {len(viejas)}")
    valores = agente_saber.marcadores()
    for q, _, a in NUEVAS:
        _, faltan = agente_saber.rellenar(a, valores)
        print(f"- {q}" + (f"  (sin dato hoy: {', '.join(faltan)})" if faltan else ""))
    if probar:
        return
    pasadas = 0
    for d in viejas:
        s = d["faq_sugerida"]
        pid = ap.proponer("mejora" if s.get("faq_id") else "nueva", s.get("pregunta", ""), s.get("respuesta", ""),
                          s.get("categoria", ""), s.get("motivo", ""), s.get("faq_id") or "", correo_ids=[str(d["_id"])],
                          origen="correo")
        if pid:   # si no procede (p. ej. trae datos de una persona) queda como estaba
            correos_col.update_one({"_id": d["_id"]}, {"$set": {"faq_sugerida.estado": "propuesta",
                                                                "faq_sugerida.propuesta_id": pid}})
            pasadas += 1
    creadas = 0
    for q, cat, a in NUEVAS:
        if ap.propuestas_col.find_one({"clave": f"tema:{ap._clave(q)}"}, {"_id": 1}):
            continue
        creadas += bool(ap.proponer("nueva", q, a, cat, MOTIVO, origen="migracion"))
    print(f"Sugerencias pasadas: {pasadas} de {len(viejas)} · propuestas nuevas: {creadas}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main("--probar" in sys.argv)
