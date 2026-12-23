"""Cobranza repotenciada (2026-12-22): plantillas de cobranza v2 y marca de los envíos de cobranza ya hechos.

- Plantillas: usan {{detalle_deuda}} (tabla real de lo que debe) y {{como_pagar}} (enlace para pagar en línea y
  cuentas de IPIDET), así no llevan montos ni cuentas escritos (R10). Una plantilla se actualiza solo si su texto
  sigue siendo el que cargó el script anterior (nadie la cambió); si el equipo la editó, no se toca.
- Envíos ya hechos: los de una plantilla de cobranza (o que usan variables de deuda) quedan con `cobranza: True`,
  para que Comunicaciones muestre cuántos de los avisados ya pagaron.

    python migrate_cobranza.py --probar     # solo muestra lo que haría
    python migrate_cobranza.py
"""
import re
import sys
from datetime import datetime, timezone

import migrate_plantillas_cobranza as v1
from webapp import db as pdb, variables_correo

_ORIGEN = "plantillas_cobranza"
_SALUDO = "<p>Estimado(a) {{tratamiento}} {{nombre_corto}}:</p>"
_YA_PAGO = ("<p>Si ya realizó el pago, le pedimos disculpas por este mensaje y le agradeceremos enviarnos la "
            "constancia a {{org_email}} para actualizar nuestros registros.</p>")
_FRACCIONAR = ("<p>Si le resulta más cómodo pagar en partes, podemos ofrecerle un <strong>fraccionamiento</strong>: "
               "escríbanos a {{org_email}} y lo coordinamos.</p>")
_FIRMA = ("<p>Atentamente,<br><strong>Administración — IPIDET</strong><br>"
          "{{org_email}} · {{org_telefono}}</p>")

PLANTILLAS = [
    {
        "key": "cobranza_apertura", "orden": 1,
        "nombre": "Cobranza 1 · Cuota del nuevo período",
        "asunto": "Cuota de asociado {{periodo}} — IPIDET",
        "cuerpo": (_SALUDO
                   + "<p>Gracias por ser parte de IPIDET. Ya puede pagar su cuota de asociado del período "
                     "<strong>{{periodo}}</strong>: <strong>{{monto}}</strong>.</p>"
                   + "<p>Con su cuota sostenemos los conversatorios, la revista, las publicaciones y los espacios de "
                     "intercambio profesional que el Instituto ofrece a sus asociados.</p>"
                   + "{{como_pagar}}" + _FRACCIONAR + _FIRMA),
    },
    {
        "key": "recordatorio", "orden": 2,
        "nombre": "Cobranza 2 · Recordatorio de cuota pendiente",
        "asunto": "Recordatorio: su cuota de asociado {{periodo}} está pendiente",
        "cuerpo": (_SALUDO
                   + "<p>Le escribimos para recordarle que su cuota de asociado del período <strong>{{periodo}}</strong> "
                     "(<strong>{{monto}}</strong>) se encuentra pendiente de pago.</p>"
                   + "<p>Este es el detalle de su cuenta:</p>{{detalle_deuda}}"
                   + "{{como_pagar}}" + _FRACCIONAR + _YA_PAGO + _FIRMA),
    },
    {
        "key": "mora", "orden": 3,
        "nombre": "Cobranza 3 · Cuota vencida",
        "asunto": "Su cuota de asociado se encuentra vencida — IPIDET",
        "cuerpo": (_SALUDO
                   + "<p>Al revisar nuestros registros, su membresía tiene <strong>{{deuda_vencida}}</strong> vencido:</p>"
                   + "{{detalle_deuda}}"
                   + "<p>Le pedimos regularizarlo a más tardar el <strong>[COMPLETAR: fecha límite]</strong> para mantener "
                     "su condición de asociado(a) hábil y los beneficios de su membresía.</p>"
                   + "{{como_pagar}}" + _FRACCIONAR + _YA_PAGO + _FIRMA),
    },
    {
        "key": "cobranza_perdida_condicion", "orden": 4,
        "nombre": "Cobranza 4 · Último aviso: pérdida de la condición de asociado",
        "asunto": "Último aviso: su condición de asociado(a) de IPIDET",
        "cuerpo": (_SALUDO
                   + "<p>Nos comunicamos con usted porque su membresía mantiene <strong>{{deuda_vencida}}</strong> "
                     "vencido ({{periodos_adeudados}}), a pesar de nuestros recordatorios anteriores.</p>"
                   + "{{detalle_deuda}}"
                   + '<p style="background:#fef2f2;border-left:4px solid #dc2626;padding:12px 16px;color:#7f1d1d">'
                     "Según el Estatuto, la calidad de asociado se pierde automáticamente si la cuota anual no se cancela "
                     "a más tardar el 31 de mayo del año siguiente. De no regularizar su situación hasta el "
                     "<strong>[COMPLETAR: fecha límite]</strong>, <strong>perderá su condición de asociado(a) de IPIDET"
                     "</strong> y los beneficios de la membresía.</p>"
                   + "<p>Queremos que siga formando parte de IPIDET. Si no puede pagar todo de una vez, respóndanos a "
                     "{{org_email}} y le proponemos un <strong>fraccionamiento</strong>.</p>"
                   + "{{como_pagar}}" + _YA_PAGO
                   + "<p>Si su decisión es no continuar como asociado(a), le agradeceremos comunicárnoslo a {{org_email}}.</p>"
                   + _FIRMA),
    },
    {
        # Despedida (pedido del usuario, 2026-12-22): ya se le está retirando. Urgente, pero solo con consecuencias
        # reales (Estatuto art. 13 b y lo que comunicó la Carta Circular 001: padrón e IFA).
        "key": "cobranza_baja", "orden": 4.5,
        "nombre": "Cobranza 4B · Retiro del padrón (despedida)",
        "asunto": "AVISO FINAL: su retiro del padrón de IPIDET será efectivo el [COMPLETAR: fecha de retiro]",
        "cuerpo": (_SALUDO
                   + "<p>Lamentamos comunicarle que, al no registrarse el pago de su membresía pese a nuestros avisos "
                     "anteriores, el Consejo Directivo procederá a <strong>retirarlo(a) del padrón de asociados de IPIDET "
                     "el [COMPLETAR: fecha de retiro]</strong>, conforme al artículo décimo tercero, inciso b) del "
                     "Estatuto.</p>"
                   + '<div style="background:#fef2f2;border:2px solid #dc2626;border-radius:8px;padding:14px 18px;'
                     'color:#7f1d1d;margin:16px 0">'
                     "<p style=\"margin:0 0 8px\"><strong>A partir de esa fecha:</strong></p>"
                     "<p style=\"margin:4px 0\">✗ Perderá su condición de asociado(a) de IPIDET.</p>"
                     "<p style=\"margin:4px 0\">✗ Dejará de tener acceso a la zona de asociados y a las tarifas de "
                     "asociado en nuestros eventos.</p>"
                     "<p style=\"margin:4px 0\">✗ No podremos emitirle constancias de membresía.</p>"
                     "<p style=\"margin:4px 0\">✗ Su retiro se comunicará a las instituciones vinculadas, incluida la "
                     "International Fiscal Association (IFA).</p></div>"
                   + "<p>Su deuda vencida es de <strong>{{deuda_vencida}}</strong>:</p>{{detalle_deuda}}"
                   + '<p style="font-size:16px"><strong>Todavía está a tiempo.</strong> Si paga antes del '
                     "[COMPLETAR: fecha de retiro], o si nos escribe hoy a {{org_email}} para acordar un "
                     "fraccionamiento, detendremos su retiro.</p>"
                   + "{{como_pagar}}"
                   + "<p>Si ya realizó el pago, envíenos hoy mismo la constancia a {{org_email}} para evitar su retiro.</p>"
                   + "<p>Si su decisión es no continuar, le agradecemos sinceramente el tiempo compartido con IPIDET.</p>"
                   + "<p>Atentamente,<br><strong>{{firmante}}</strong><br>{{firmante_cargo}} — IPIDET<br>"
                     "{{org_email}} · {{org_telefono}}</p>"),
    },
    {
        "key": "cobranza_varios_periodos", "orden": 5,
        "nombre": "Cobranza 5 · Estado de cuenta (todo lo que debe)",
        "asunto": "Estado de cuenta de su membresía IPIDET — {{deuda_total}} pendiente",
        "cuerpo": (_SALUDO
                   + "<p>Le compartimos el estado de cuenta de su membresía. Según nuestros registros, tiene pendiente "
                     "<strong>{{deuda_total}}</strong>:</p>"
                   + "{{detalle_deuda}}"
                   + "<p>Para ponerse al día con mayor facilidad, podemos ofrecerle un <strong>fraccionamiento</strong> "
                     "de la deuda: escríbanos a {{org_email}} y lo coordinamos.</p>"
                   + "{{como_pagar}}" + _YA_PAGO + _FIRMA),
    },
    {
        "key": "cobranza_fraccionamiento", "orden": 6,
        "nombre": "Cobranza 6 · Propuesta de fraccionamiento",
        "asunto": "Le ayudamos a ponerse al día con IPIDET",
        "cuerpo": (_SALUDO
                   + "<p>Sabemos que no siempre es fácil pagar todo de una vez. Por eso queremos ofrecerle la posibilidad "
                     "de <strong>pagar su deuda en cuotas mensuales</strong> y seguir disfrutando de los beneficios de su "
                     "membresía.</p>"
                   + "<p>Hoy su cuenta tiene <strong>{{deuda_total}}</strong> pendiente:</p>{{detalle_deuda}}"
                   + "<p>Respóndanos a {{org_email}} indicando en cuántas cuotas le acomoda pagar y le enviaremos el "
                     "cronograma. Si prefiere pagar todo, puede hacerlo así:</p>"
                   + "{{como_pagar}}" + _FIRMA),
    },
    {
        "key": "cobranza_gracias", "orden": 7,
        "nombre": "Cobranza 7 · Gracias por su pago",
        "asunto": "Gracias por su pago — IPIDET",
        "cuerpo": (_SALUDO
                   + "<p>Confirmamos que recibimos su pago. ¡Muchas gracias por seguir siendo parte de IPIDET!</p>"
                   + "<p>Si aún no recibió su comprobante de pago, escríbanos a {{org_email}} y se lo enviaremos.</p>"
                   + _FIRMA),
    },
]


def _texto(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def plantillas(probar: bool) -> None:
    ahora = datetime.now(timezone.utc)
    anteriores = {p["key"]: p for p in v1.PLANTILLAS}
    for p in PLANTILLAS:
        actual = pdb.plantillas_col.find_one({"key": p["key"]})
        nuevo = {**p, "origen": _ORIGEN, "version": 2, "tipo": "socios", "activa": True}
        if not actual:
            print(f"Agrega «{p['nombre']}»")
            if not probar:
                pdb.plantillas_col.insert_one({**nuevo, "created_at": ahora})
            continue
        if actual.get("version") == 2:
            print(f"Ya está en v2 «{actual.get('nombre')}»: no se toca")
            continue
        ant = anteriores.get(p["key"])
        sin_editar = (actual.get("origen") == _ORIGEN and ant is not None
                      and _texto(actual.get("cuerpo")) == _texto(ant["cuerpo"])
                      and (actual.get("asunto") or "").strip() == ant["asunto"].strip())
        if not sin_editar:
            print(f"«{actual.get('nombre')}» fue editada por el equipo: no se toca")
            continue
        print(f"Actualiza «{actual.get('nombre')}» por «{p['nombre']}»")
        if not probar:
            pdb.plantillas_col.update_one({"_id": actual["_id"]}, {"$set": {**nuevo, "updated_at": ahora}})


def marcar_envios(probar: bool) -> None:
    claves = {p["key"] for p in PLANTILLAS if "gracias" not in p["key"]} | {"recordatorio_auto"}
    n = 0
    for e in pdb.comunicaciones_col.find({"cobranza": {"$ne": True}}, {"plantilla": 1, "asunto": 1, "cuerpo": 1}):
        usa_deuda = variables_correo.usadas(e.get("asunto", ""), e.get("cuerpo", "")) & set(variables_correo.VARS_DE_DEUDA)
        if e.get("plantilla") in claves or usa_deuda:
            n += 1
            if not probar:
                pdb.comunicaciones_col.update_one({"_id": e["_id"]}, {"$set": {"cobranza": True}})
    print(f"Envíos de cobranza ya hechos marcados: {n}")


if __name__ == "__main__":
    probar = "--probar" in sys.argv
    plantillas(probar)
    marcar_envios(probar)
    if probar:
        print("(prueba: no se escribió nada)")
