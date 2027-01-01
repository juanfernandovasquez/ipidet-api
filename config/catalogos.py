"""
Fuente única de catálogos y configuración editable de la plataforma.

Todo lo que el negocio puede cambiar (períodos, bancos, medios de pago, tipos de
socio, datos de contacto, firmante...) vive en MongoDB y se lee desde aquí. Ni el
código ni los templates deben repetir esos valores — ver regla R10 en CLAUDE.md.

Este módulo solo depende de config.mongo_client para que lo compartan la web, el
agente de email y el scheduler sin dependencias circulares ni efectos al importar.

Colección `config`:
  {_id: "<catálogo>", valores: [...]}
  {_id: "organizacion", <CAMPOS_ORGANIZACION>, <CAMPOS_FISCALES>}   # sección /organizacion
  {_id: "organizacion_logo" | "organizacion_firma", datos: bytes, tipo, actualizado}
  {_id: "periodo_actual", valor: "2026"}   # opcional; sin él se deriva de los datos
"""
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from config.mongo_client import db
from config.settings import (BREVO_FROM_EMAIL, WC_STORE_URL, IPIDET_RUC, IPIDET_RAZON_SOCIAL,
                             IPIDET_NOMBRE_COMERCIAL, IPIDET_DIRECCION, IPIDET_UBIGUEO)

_config = db.config

# Máquina de estados de payments.estado (sección 7.2 de CLAUDE.md). Es lógica del
# sistema, no un dato editable: por eso vive en código, pero solo aquí.
ESTADOS_PAGO: dict[str, tuple[str, str]] = {
    "pagado":          ("Pagado",          "green"),
    "debe":            ("Debe",            "red"),
    "fraccionamiento": ("Fraccionamiento", "amber"),
    "parcial":         ("Parcial",         "blue"),
    "exonerado":       ("Exonerado",       "gray"),
    "retirar":         ("Baja (no se cobra)", "slate"),
}
# Estado del socio en el padrón: valor guardado → cómo se muestra. Solo lo cambia webapp/bajas.py.
ESTADOS_SOCIO = {"activo": "Activo", "retirar": "Retirado del padrón"}
# «N/A» (no_aplica) se retiró el 2026-12-24: solo servía para «aún no era socio», que ahora es `members.cuota_desde`
# (Primera cuota): antes de ese año no existe cobro. No se puede volver a escribir (update_payment lo rechaza).
ESTADO_NO_APLICA_RETIRADO = "no_aplica"

# Estados que ya no existen (decisión del usuario, 2026-12-10) → a cuál pasaron (migrate_estados_pago.py).
# «Por cobrar» (factura al crédito a una empresa) es ahora «debe» + `db.pagos_a_cargo_de_empresa()`, que se
# calcula de la factura; «En revisión» de un pago web se ve por su orden en Pagos web.
ESTADOS_PAGO_RETIRADOS = {"pendiente": "debe", "por_cobrar": "debe", "revisar": "debe", "en_revision": "debe"}

# Estados en los que el socio todavía debe algo del período (filtros de cobranzas y avisos de deuda).
ESTADOS_CON_DEUDA = ("debe", "parcial", "fraccionamiento")

# Tipos de producto → qué cuota representan. También es lógica, no dato.
TIPOS_CUOTA = ("cuota_anual", "cuota_provincia")

# Definición de los catálogos que se editan en /configuracion.
#   texto      → lista de strings
#   valor_label → lista de {valor, label}; `valor` se guarda en los documentos
#   id_label    → lista de {id, label}; `id` es la clave del progreso guardado. Con "corto": True cada
#                 valor lleva además un nombre corto opcional ({id, label, corto}) para títulos de columna.
CATALOGOS: dict[str, dict] = {
    "medios_pago":          {"titulo": "Medios de pago",           "formato": "texto",
                             "ayuda": "Opciones al registrar un pago. También se listan en los recordatorios de cuota."},
    "bancos":               {"titulo": "Bancos",                   "formato": "texto",
                             "ayuda": "Banco de origen al registrar un pago."},
    "motivos_descuento":    {"titulo": "Motivos de descuento",     "formato": "texto",
                             "ayuda": "Por qué se cobró menos que el precio del producto (Cobranzas y Preparar comprobante).",
                             "inicial": ["Pronto pago", "Convenio con la empresa", "Pago corporativo de varios socios",
                                         "Acuerdo del consejo directivo", "Caso especial"]},
    "motivos_baja":         {"titulo": "Motivos de baja",          "formato": "texto",
                             "ayuda": "Por qué un socio deja el padrón (Socios → Bajas).",
                             "inicial": ["Renuncia voluntaria", "Falta de pago (Estatuto, art. 13 b)", "Fallecimiento",
                                         "Decisión del Consejo Directivo", "Otro"]},
    "tipos_socio":          {"titulo": "Tipos de socio",           "formato": "valor_label",
                             "ayuda": "El tipo «filial» decide el botón de cuota de provincia en el portal de socios."},
    "tipos_empresa":        {"titulo": "Tipos de empresa",         "formato": "valor_label",
                             "ayuda": "Clasificación de las empresas pagadoras."},
    "checklist_evento_pre": {"titulo": "Checklist antes del evento",   "formato": "id_label",
                             "ayuda": "Tareas que se marcan en el detalle de cada evento."},
    "checklist_evento_post": {"titulo": "Checklist después del evento", "formato": "id_label",
                              "ayuda": "Tareas que se marcan en el detalle de cada evento."},
    "tipos_institucion":    {"titulo": "Tipos de institución",     "formato": "valor_label",
                             "ayuda": "Clasificación de las instituciones en Alianzas. La búsqueda semanal solo usa estos tipos."},
    "categorias_movimiento_banco": {"titulo": "Categorías de movimientos del banco", "formato": "texto",
                             "ayuda": "Para clasificar en Bancos lo que no es un registro de la plataforma (comisiones, ITF, "
                                      "transferencias entre cuentas…) o la diferencia de un abono neto (comisión de tarjetas).",
                             "inicial": ["Comisiones e impuestos bancarios", "Comisión de tarjetas (Niubiz)",
                                         "Transferencia entre cuentas de IPIDET", "Intereses", "Devolución",
                                         "Ingreso no registrado en la plataforma", "Gasto no registrado en la plataforma",
                                         "Otro"]},
    "profesiones_admision": {"titulo": "Profesiones (admisión)",   "formato": "texto",
                             "ayuda": "Desplegable «Profesión» de la solicitud de admisión en la página web. Siempre se ofrece además «Otra».",
                             "inicial": ["Contador Público", "Abogado", "Economista", "Administrador", "Ingeniero"]},
    "universidades":        {"titulo": "Universidades",            "formato": "texto",
                             "ayuda": "Desplegable «Universidad» de la solicitud de admisión en la página web. Siempre se ofrece además «Otra».",
                             "inicial": ["Pontificia Universidad Católica del Perú", "Universidad Nacional Mayor de San Marcos",
                                         "Universidad de Lima", "Universidad del Pacífico", "Universidad de San Martín de Porres",
                                         "Universidad Peruana de Ciencias Aplicadas", "Universidad ESAN",
                                         "Universidad Nacional Federico Villarreal", "Universidad Ricardo Palma",
                                         "Universidad Inca Garcilaso de la Vega", "Universidad San Ignacio de Loyola",
                                         "Universidad Privada del Norte", "Universidad Nacional de Ingeniería",
                                         "Universidad de Piura", "Universidad Católica de Santa María",
                                         "Universidad Nacional de Trujillo", "Universidad Nacional Pedro Ruiz Gallo",
                                         "Universidad Católica Sedes Sapientiae", "Universidad Continental",
                                         "Universidad César Vallejo", "Universidad Científica del Sur"]},
    "motivos_cobro_fuera_banco": {"titulo": "Cobros fuera del banco", "formato": "texto",
                             "ayuda": "Por qué un comprobante cobrado no tiene depósito en el banco (Bancos → Comprobantes y banco).",
                             "inicial": ["Efectivo (caja)", "Depósito en otra cuenta", "Compensación o canje",
                                         "Lo pagó la empresa en otra factura", "Otro"]},
    "requisitos_admision":  {"titulo": "Requisitos de admisión",   "formato": "id_label", "corto": True,
                             "ayuda": "Lo que se marca en la ficha de cada postulante (documentos, entrevista, pago de ingreso…). "
                                      "El nombre corto es el título de su columna en la lista de Postulantes."},
    "cargos_consejo":       {"titulo": "Cargos del consejo directivo", "formato": "texto",
                             "ayuda": "Cargos del consejo, en el orden en que se muestran en IPIDET y consejo y en la web. "
                                      "Repite un cargo para tener varias plazas (por ejemplo, tres «Vocal»).",
                             "repetibles": True,
                             # Los de ipidet.org/consejo-directivo (2026-11-28)
                             "inicial": ["Presidente", "Vicepresidente", "Secretaria", "Tesorero",
                                         "Vocal", "Vocal", "Vocal"]},
    "categorias_egreso":    {"titulo": "Categorías de egreso",     "formato": "texto",
                             "ayuda": "Para clasificar los gastos en Finanzas → Egresos y en sus reportes.",
                             "inicial": ["Servicios profesionales", "Prácticas", "Oficina y almacén", "Plataformas y suscripciones",
                                         "Telefonía", "Trámites registrales y notariales", "Movilidad y mensajería",
                                         "Equipos y materiales", "Reuniones y representación", "Cuotas a instituciones",
                                         "Comisiones bancarias y de Niubiz", "Eventos", "Otros"]},
    "etiquetas_egreso":     {"titulo": "Etiquetas de egreso",      "formato": "texto",
                             "ayuda": "Marcas que se ponen y quitan en Finanzas → Egresos, una por una o a varios a la vez.",
                             "inicial": ["Cargado en la plataforma"]},
    "tipos_comprobante_egreso": {"titulo": "Tipos de comprobante de egreso", "formato": "texto",
                             "ayuda": "Qué documento sustenta cada egreso.",
                             "inicial": ["Factura", "Recibo por honorarios", "Boleta", "Factura del exterior", "Tasa",
                                         "Comprobante de egreso", "Foto del gasto por aplicativo", "Contrato de prácticas",
                                         "Sin comprobante"]},
    "tipos_biblioteca":     {"titulo": "Tipos de publicación (biblioteca)", "formato": "texto",
                             "ayuda": "Secciones de la Biblioteca de la página web. Se eligen en Sitio web → Biblioteca.",
                             "inicial": ["Revistas", "Libros", "Artículos", "Documentos institucionales", "Foros"]},
    "tipos_evento":         {"titulo": "Tipos de evento",          "formato": "texto",
                             "ayuda": "Se elige en la ficha de cada evento. La página web arma con ellos el filtro de "
                                      "eventos (solo muestra los tipos que tienen eventos).",
                             "inicial": ["Conversatorio", "Presentación", "Foro", "Asamblea"]},
    "tratamientos":         {"titulo": "Tratamiento por título",   "formato": "valor_label",
                             "ayuda": "Abreviatura que va antes del apellido en los correos ({{tratamiento}}). Valor = título tal como está en el padrón; etiqueta = abreviatura.",
                             "inicial": [{"valor": "Contador", "label": "C.P.C."}, {"valor": "Contadora", "label": "C.P.C."},
                                         {"valor": "Abogado", "label": "Dr."}, {"valor": "Abogada", "label": "Dra."},
                                         {"valor": "Economista", "label": "Econ."}]},
}

# Etapas del seguimiento de una alianza: es lógica del sistema, no un dato editable.
ESTADOS_ALIANZA: dict[str, tuple[str, str]] = {
    "nueva":          ("Por revisar",    "blue"),
    "en_evaluacion":  ("En evaluación",  "amber"),
    "contactada":     ("Contactada",     "purple"),
    "en_negociacion": ("En negociación", "orange"),
    "aliada":         ("Aliada",         "green"),
    "descartada":     ("Descartada",     "gray"),
}
AMBITOS_ALIANZA = {"nacional": "Nacional", "regional": "América Latina", "internacional": "Internacional"}

# Etapas de un posible ponente.
ESTADOS_PONENTE: dict[str, tuple[str, str]] = {
    "nuevo":         ("Por revisar",   "blue"),
    "en_evaluacion": ("En evaluación", "amber"),
    "invitado":      ("Invitado",      "purple"),
    "confirmado":    ("Confirmado",    "green"),
    "expuso":        ("Ya expuso",     "slate"),
    "no_disponible": ("No disponible", "orange"),
    "descartado":    ("Descartado",    "gray"),
}
ORIGENES_PONENTE = {"busqueda": "Búsqueda con IA", "evento": "Expositor de un evento", "manual": "Agregado a mano"}

# Etapas de una persona en Público (CRM). «convertido» solo se alcanza al pasarla al padrón.
ESTADOS_PUBLICO: dict[str, tuple[str, str]] = {
    "nuevo":      ("Nuevo",      "slate"),
    "interesado": ("Interesado", "blue"),
    "postulante": ("Postulante", "amber"),
    "convertido": ("Convertido", "green"),
    "inactivo":   ("Inactivo",   "gray"),
}
FUENTES_PUBLICO = {"manual": "Manual", "excel": "Excel", "zoom": "Zoom", "correo": "Correo",
                   "portal": "Portal", "evento": "Evento", "referido": "Referido"}
# Etapa que se sugiere al agregar a Público a quien escribió, según de qué trata su correo.
ESTADO_PUBLICO_POR_CATEGORIA = {"admision": "postulante", "evento": "interesado", "consulta_general": "interesado"}
# Correos cuyo remitente (si no es socio) entra solo a Público. «admision» además abre su postulación.
CATEGORIAS_PUBLICO_AUTO = ("admision", "evento", "consulta_general")

# Proceso de admisión (sección Postulantes). Las etapas son lógica del sistema; los requisitos que
# se marcan en cada ficha son un catálogo editable («requisitos_admision»).
#   clave: (etiqueta, color de badge, qué significa)
ETAPAS_POSTULANTE: dict[str, tuple[str, str, str]] = {
    "consulta":   ("Consultó",             "blue",   "Pidió información para asociarse"),
    "documentos": ("Reuniendo requisitos", "amber",  "Está enviando documentos o completando requisitos"),
    "evaluacion": ("En evaluación",        "purple", "Expediente completo: lo revisa IPIDET"),
    "aprobado":   ("Aprobado",             "green",  "Admitido: falta darlo de alta como socio"),
    "socio":      ("Ya es socio",          "green",  "Se dio de alta en el padrón"),
    "desistio":   ("Desistió",             "gray",   "Dejó el proceso o no volvió a responder"),
    "rechazado":  ("No admitido",          "red",    "IPIDET no aprobó la postulación"),
}
ETAPAS_POSTULANTE_ABIERTAS = ("consulta", "documentos", "evaluacion", "aprobado")
# «socio» solo se alcanza con «Dar de alta como socio»; nunca se elige a mano.
ETAPAS_POSTULANTE_CIERRE = ("desistio", "rechazado")
ORIGENES_POSTULANTE = {"correo": "Correo", "publico": "Desde Público", "manual": "Agregado a mano",
                       "web": "Página web",
                       "excel": "Importación Excel", "migracion": "Postulación anterior"}

# Dónde se emitió un comprobante. Conviven los dos caminos (decisión del usuario, 2026-12-06):
# «plataforma» = la plataforma lo envió a SUNAT por APISPERU (series B001/F001/BC01/FC01): están todos y su
# numeración no puede tener huecos. «sol» = se emitió en el portal SOL (series E001/EB01) y se registró aquí a mano
# o con su XML: puede que no estén todos. Un borrador sin emitir aún puede no tenerlo.
ORIGENES_EMISION = {
    "plataforma": ("Plataforma", "Emitido por la plataforma (APISPERU)"),
    "sol":        ("Portal SOL", "Emitido en el portal SOL y registrado aquí"),
}
# Por qué se anula en la plataforma un comprobante emitido en SOL (uno de la plataforma se anula en SUNAT).
MOTIVOS_ANULAR_REGISTRO = {
    "error_registro": "Lo registré por error (no existe en SUNAT o está repetido)",
    "baja_sol":       "Lo di de baja en el portal SOL",
}

# Notas de crédito. Los motivos son el catálogo 09 de SUNAT (norma tributaria, no dato del negocio).
MOTIVOS_NOTA_CREDITO = {
    "01": "Anulación de la operación",
    "02": "Anulación por error en el RUC",
    "03": "Corrección por error en la descripción",
    "04": "Descuento global",
    "05": "Descuento por ítem",
    "06": "Devolución total",
    "07": "Devolución por ítem",
    "08": "Bonificación",
    "09": "Disminución en el valor",
    "10": "Otros conceptos",
    "13": "Ajustes de montos y/o fechas de pago",
}
# Qué pasa con los pagos vinculados a las líneas que la nota afecta. Lo elige siempre el equipo.
EFECTOS_NOTA_CREDITO = {
    "devolucion": ("Se devolvió el dinero",
                   "El pago vuelve a «debe», sin fecha de pago y sin comprobante."),
    "reemplazo":  ("Se emitirá un comprobante nuevo",
                   "El pago sigue pagado, pero queda sin comprobante para emitirle el correcto."),
    "ninguno":    ("No cambia la cobranza",
                   "Descuentos o ajustes que no tocan los pagos."),
}
# Sugerencia inicial del efecto según el motivo. «01» no tiene: puede ser devolución o reemplazo.
EFECTO_NC_SUGERIDO = {"02": "reemplazo", "03": "reemplazo", "06": "devolucion", "07": "devolucion"}

# Facturación (IGV). Valores mientras no se guarden en /configuracion → Facturación e IGV.
# Afectación = catálogo 07 de SUNAT: «10» gravado, «20» exonerado, «30» inafecto, "" = elegir en cada venta.
_FACTURACION_DEFECTO = {
    "tasa_igv": 18,
    "afectacion_por_tipo": {"cuota_anual": "20", "cuota_provincia": "20", "fraccionamiento": "20", "cuota_ingreso": "20", "cuota_ingreso_filial": "20",
                            "evento": "", "otro": ""},
    # El ambiente de APISPERU lo fija su token, no una variable nuestra: la emisión con IGV se habilita
    # a mano cuando el contador revisó la primera prueba.
    "emitir_gravados": False,
    # Copia de todo correo con un comprobante. Vacío = el email de la organización.
    "copia_comprobantes": "",
}

# Valores si la colección aún no los tiene; se editan en /alianzas y /ponentes.
_ALIANZAS_DEFECTO = {"propuestas_por_corrida": 5, "perfil": "", "criterios": ""}
_PONENTES_DEFECTO = {"propuestas_por_corrida": 6, "publico": "", "temas": "",
                     # Mezcla de cada búsqueda: cuántos del Perú y cuántos de fuera (América Latina u otros).
                     "minimo_nacionales": 2, "minimo_internacionales": 2,
                     # Dónde buscar afuera y qué instituciones mirar primero: datos que edita el equipo.
                     "paises_prioritarios": "", "instituciones_referencia": ""}

# ── Agente de correos (/inbox) ─────────────────────────────────────────────────
# Categorías y estados son lógica del agente: el prompt, los filtros y la regla de
# envío automático dependen de ellos. Lo editable (tono, firma, información de pago,
# remitentes internos, modo) vive en config.agente_correo_config.
CATEGORIAS_CORREO: dict[str, tuple[str, str, str]] = {
    # clave: (etiqueta, color de badge, cuándo aplica — se le explica así a Claude)
    "consulta_socio":  ("Socio",          "blue",   "Un socio pregunta por su cuota, estado de cuenta, constancia, comprobante, sus datos o los de otro socio"),
    "pago":            ("Pago",           "amber",  "Envía o menciona un comprobante, voucher o constancia de pago/transferencia"),
    "evento":          ("Evento",         "green",  "Consulta o inscripción a un evento, conversatorio, foro, grabación o certificado de asistencia"),
    "admision":        ("Admisión",       "purple", "Quiere asociarse: requisitos, procedimiento, documentos y cuotas de ingreso (no el estado de una postulación concreta: eso es consulta_socio)"),
    "consulta_general": ("Consulta",      "slate",  "Otra consulta del público que IPIDET puede responder"),
    "institucional":   ("Institucional",  "orange", "Otra institución, universidad o prensa: invitaciones, convenios, propuestas"),
    "proveedor":       ("Proveedor",      "gray",   "Facturas, cobros o avisos de proveedores y plataformas que usa IPIDET"),
    "interno":         ("Interno",        "gray",   "Conversación entre directivos o el equipo de IPIDET"),
    "critico":         ("Crítico",        "red",    "Queja grave, tema legal, reclamo formal o urgencia"),
    "automatico":      ("Automático",     "gray",   "Notificación, boletín, publicidad o código de acceso: no espera respuesta"),
}
# Ciclo de vida de un correo en la cola.
ESTADOS_CORREO: dict[str, tuple[str, str]] = {
    "procesando":   ("Analizando",            "blue"),
    "pendiente":    ("Por atender",           "amber"),
    "enviando":     ("Enviando",              "blue"),
    "enviado":      ("Respondido",            "green"),
    "enviado_auto": ("Respondido por el agente", "green"),
    "respondido_gmail": ("Respondido en Gmail", "green"),
    "reenviado":    ("Reenviado",             "purple"),
    "descartado":   ("Descartado",            "gray"),
    "ignorado":     ("Sin respuesta necesaria", "gray"),
    "error":        ("Error",                 "red"),
}
ESTADOS_CORREO_ABIERTOS = ("procesando", "pendiente", "enviando", "error")
MODOS_AGENTE = {
    "borrador":   "Solo borradores: el equipo revisa y envía cada respuesta",
    "automatico": "Automático: envía solo lo que cumple todas las condiciones; el resto queda en borrador",
}
ESFUERZOS_AGENTE = {"low": "Bajo (más rápido y barato)", "medium": "Medio (recomendado)", "high": "Alto (más cuidadoso)"}
# Categorías en las que una respuesta puede salir sola (si además se apoya solo en FAQs
# o eventos autorizados). El resto —consultas generales, pagos, socios, proveedores, quejas—
# siempre va a revisión del equipo.
CATEGORIAS_CORREO_AUTO = ("evento", "admision")
# Por defecto, estas categorías se responden desde la segunda cuenta (administración); el resto,
# desde la principal. Se cambia en /inbox/configuracion (`categorias_cuenta_2`) y en cada correo.
CATEGORIAS_CUENTA_2_DEFECTO = ["consulta_socio", "pago", "proveedor", "critico"]

# Modelos que se pueden elegir y su tarifa en US$ por millón de tokens (entrada, salida, caché lectura, caché escritura),
# tomada de platform.claude.com/docs. Al elegir uno se guardan sus precios: solo estiman el costo que se muestra.
MODELOS_AGENTE = {
    "claude-haiku-5-5":  ("Haiku: el más barato, unos US$ 0,003 por correo", (0.10, 0.50, 0.01, 0.125)),
    "claude-sonnet-5-6": ("Sonnet: escribe mejor y más corto, unos US$ 0,06 por correo", (2.0, 10.0, 0.10, 2.50)),
}
# Condición (expresión de MongoDB) de lo que casi nunca se responde: proveedores, avisos y temas internos. Va en su
# propia pestaña de la cola para no tapar a las personas; lo urgente se queda siempre en «Por responder».
CORREO_INFORMATIVO = {"$and": [
    {"$ne": ["$prioridad", "alta"]},
    {"$or": [{"$eq": ["$accion", "reenviar_admin"]}, {"$in": ["$categoria", ["proveedor", "interno", "automatico"]]}]}]}
TELEGRAM_AVISOS = {
    "resumen": "Un resumen al día; lo urgente, en el momento",
    "cada_correo": "Un mensaje por cada correo",
}

_AGENTE_DEFECTO = {
    "activo": False,
    "modo": "borrador",
    "intervalo_min": 20,
    "max_por_ciclo": 15,
    # Haiku: clasificar y responder con FAQs es una tarea simple; cuesta ~40 veces menos que Opus.
    "modelo": "claude-haiku-5-5",
    "esfuerzo": "medium",
    "umbral_auto": 0.9,
    "max_auto_dia": 30,
    "max_auto_por_remitente_dia": 2,
    "firma": "Saludos cordiales,\nEquipo IPIDET",
    "estilo": (
        "Profesional y cercano. Escribe en primera persona del plural (nosotros). "
        "Saluda por el nombre cuando lo conozcas. Responde todas las preguntas del correo. "
        "Evita clichés como «a la brevedad posible» y no prometas nada que no esté confirmado."
    ),
    "informacion_adicional": "",
    # Una vez al día lee lo que el equipo respondió (cola y Gmail) y propone FAQs; nada cambia sin aprobación.
    "aprender_de_respuestas": True,
    "automejorar_faqs": True,        # aplica sola la mejora de una FAQ de «solo borradores» (con deshacer)
    "remitentes_internos": [],
    "remitentes_ignorar": [],
    "remitentes_permitidos": [],
    "categorias_cuenta_2": CATEGORIAS_CUENTA_2_DEFECTO,
    # Quien escribe una consulta y no es socio entra solo a Público; si quiere asociarse, a Postulantes.
    "matricular_publico": True,
    # Consultas del público (evento, admisión, consulta general de quien no es socio) se atienden desde la cola,
    # sin aviso por Telegram (decisión del usuario, 2026-11-29). Lo sensible y lo de socios sí se avisa.
    "telegram_consultas_publico": False,
    "telegram_avisos": "resumen",    # TELEGRAM_AVISOS (pedido del usuario, 2026-12-31: antes, un mensaje por correo)
    "telegram_hora": 9,              # hora de Lima del resumen
    # El agente puede LEER la cuenta del socio que escribe (verificado) para el borrador; nunca escribe.
    "datos_socio_en_borradores": True,
    # USD por millón de tokens (tarifa de Haiku 5.5); solo para estimar el costo que se muestra.
    "precio_entrada": 0.10,
    "precio_salida": 0.50,
    "precio_cache_lectura": 0.01,
    "precio_cache_escritura": 0.125,
}

CAMPOS_ORGANIZACION = {
    "email":           "Email de contacto",
    "web":             "Sitio web",
    "telefono":        "Teléfono",
    "ciudad":          "Ciudad (pie de constancia)",
    "firmante_nombre": "Firmante de constancias",
    "firmante_cargo":  "Cargo del firmante",
    "linkedin":        "LinkedIn",
    "instagram":       "Instagram",
    "facebook":        "Facebook",
    "youtube":         "YouTube",
}
# Datos del emisor de comprobantes. Sin valor en la base se usan las variables de Render (IPIDET_*).
# El RUC de Render manda: está atado al token de APISPERU.
CAMPOS_FISCALES = {
    "ruc":              "RUC",
    "razon_social":     "Razón social",
    "nombre_comercial": "Nombre comercial",
    "direccion_fiscal": "Dirección fiscal",
    "distrito":         "Distrito",
    "provincia":        "Provincia",
    "departamento":     "Departamento",
    "ubigeo":           "Ubigeo",
}

# ── Caché breve: _ctx() lee esto en cada request y Atlas no está al lado ───────
# Pasado el minuto se entrega lo que había y se relee en otro hilo: quien entra no espera. Toda escritura de la plataforma
# llama a `invalidar()`, así que lo viejo solo puede venir de un cambio hecho por fuera; a los 10 min se relee antes de mostrar.
_TTL_SEGUNDOS = 60
_TTL_VIEJO = 600
_cache: dict[str, tuple[float, object]] = {}
_releyendo: set[str] = set()
_version = 0          # sube con cada `invalidar()`: una lectura empezada antes no vuelve a poner lo viejo


def _cargar(key: str, loader):
    version = _version
    value = loader()
    if version == _version:
        _cache[key] = (time.monotonic(), value)
    return value


def _releer(key: str, loader) -> None:
    try:
        _cargar(key, loader)
    except Exception as e:   # noqa: BLE001 — se reintenta en la siguiente visita
        print(f"[catalogos] no se pudo releer {key}: {e}")
    finally:
        _releyendo.discard(key)


def _cached(key: str, loader, al_dia: bool = False):
    """`al_dia=True`: nunca más de un minuto de atraso (deudas), aunque quien entre espere la consulta."""
    hit = _cache.get(key)
    edad = time.monotonic() - hit[0] if hit else None
    if edad is None or edad >= (_TTL_SEGUNDOS if al_dia else _TTL_VIEJO):
        return _cargar(key, loader)
    if edad >= _TTL_SEGUNDOS and key not in _releyendo:
        _releyendo.add(key)
        threading.Thread(target=_releer, args=(key, loader), daemon=True).start()
    return hit[1]


def en_memoria(key: str) -> bool:
    hit = _cache.get(key)
    return bool(hit) and time.monotonic() - hit[0] < _TTL_VIEJO


def invalidar() -> None:
    """Descarta la caché. Llamar tras escribir en config, productos o cobros."""
    global _version
    _version += 1
    _cache.clear()


# ── Catálogos ──────────────────────────────────────────────────────────────────

def _slug(texto: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", texto.strip().lower()).strip("_")


def get_catalogo(key: str) -> list:
    """Valores del catálogo. Si nunca se guardó (no existe el documento), los «inicial» de su definición:
    así un catálogo nuevo funciona desde el primer día y el equipo lo edita en /configuracion."""
    def _load():
        doc = _config.find_one({"_id": key})
        if doc is None:
            return list(CATALOGOS.get(key, {}).get("inicial") or [])
        return doc.get("valores") or []
    return _cached(f"catalogo:{key}", _load)


def get_tratamiento(titulo: str) -> str:
    """«C.P.C.», «Dr.»… según el título del socio (catálogo «tratamientos»)."""
    t = (titulo or "").strip().lower()
    return next((v.get("label", "") for v in get_catalogo("tratamientos")
                 if (v.get("valor") or "").strip().lower() == t), "") if t else ""


def set_catalogo(key: str, valores: list) -> list:
    """Valida según el formato del catálogo, guarda y devuelve lo guardado."""
    meta = CATALOGOS.get(key)
    if not meta:
        raise ValueError(f"Catálogo desconocido: {key}")
    limpio: list = []
    vistos: set = set()
    if meta["formato"] == "texto":
        for v in valores:
            v = v.strip() if isinstance(v, str) else ""
            if v and (meta.get("repetibles") or v not in vistos):
                vistos.add(v)
                limpio.append(v)
    else:
        clave = "valor" if meta["formato"] == "valor_label" else "id"
        for item in valores:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            codigo = str(item.get(clave) or "").strip() or _slug(label)
            if label and codigo and codigo not in vistos:
                vistos.add(codigo)
                fila = {clave: codigo, "label": label}
                corto = str(item.get("corto") or "").strip()[:30] if meta.get("corto") else ""
                if corto:
                    fila["corto"] = corto
                limpio.append(fila)
    _config.replace_one({"_id": key}, {"_id": key, "valores": limpio}, upsert=True)
    invalidar()
    return limpio


def get_valores_validos(key: str) -> set:
    """Códigos permitidos de un catálogo valor_label."""
    return {item["valor"] for item in get_catalogo(key)}


# ── Organización ───────────────────────────────────────────────────────────────

def get_organizacion() -> dict:
    def _load():
        doc = _config.find_one({"_id": "organizacion"}) or {}
        org = {campo: doc.get(campo) or "" for campo in CAMPOS_ORGANIZACION}
        org["email"] = org["email"] or BREVO_FROM_EMAIL
        org["web"] = org["web"] or WC_STORE_URL
        return org
    return _cached("organizacion", _load)


def set_organizacion(campos: dict) -> None:
    """Guarda solo los campos que llegan (contacto y/o fiscales): no borra los demás."""
    permitidos = {**CAMPOS_ORGANIZACION, **CAMPOS_FISCALES}
    limpio = {c: str(v or "").strip()[:300] for c, v in campos.items() if c in permitidos}
    if limpio:
        _config.update_one({"_id": "organizacion"}, {"$set": limpio}, upsert=True)
    invalidar()


def get_datos_fiscales() -> dict:
    """Emisor de boletas y facturas (PDF y SUNAT): base de datos, si no las variables de Render."""
    def _load():
        doc = _config.find_one({"_id": "organizacion"}) or {}
        razon = doc.get("razon_social") or IPIDET_RAZON_SOCIAL
        return {
            "ruc":              IPIDET_RUC or doc.get("ruc") or "",
            "ruc_en_base":      doc.get("ruc") or "",
            "ruc_de_render":    IPIDET_RUC or "",
            "razon_social":     razon,
            "nombre_comercial": doc.get("nombre_comercial") or IPIDET_NOMBRE_COMERCIAL or razon,
            "direccion_fiscal": doc.get("direccion_fiscal") or IPIDET_DIRECCION,
            "distrito":         doc.get("distrito") or "",
            "provincia":        doc.get("provincia") or "",
            "departamento":     doc.get("departamento") or "",
            "ubigeo":           doc.get("ubigeo") or IPIDET_UBIGUEO or "",
        }
    return _cached("datos_fiscales", _load)


_IMAGENES_ORG = {"logo": "organizacion_logo", "firma": "organizacion_firma"}


def get_imagen_org(clave: str) -> tuple[bytes, str] | None:
    """Logo o firma cargados en /organizacion: (bytes, tipo MIME), o None si no hay."""
    def _load():
        doc = _config.find_one({"_id": _IMAGENES_ORG[clave]})
        return (bytes(doc["datos"]), doc.get("tipo") or "image/png") if doc and doc.get("datos") else None
    return _cached(f"imagen_{clave}", _load)


def set_imagen_org(clave: str, datos: bytes | None, tipo: str = "") -> None:
    if datos:
        _config.replace_one({"_id": _IMAGENES_ORG[clave]},
                            {"_id": _IMAGENES_ORG[clave], "datos": datos, "tipo": tipo,
                             "actualizado": datetime.now(timezone.utc)}, upsert=True)
    else:
        _config.delete_one({"_id": _IMAGENES_ORG[clave]})
    invalidar()


# ── Facturación ────────────────────────────────────────────────────────────────

def get_facturacion() -> dict:
    def _load():
        doc = _config.find_one({"_id": "facturacion"}) or {}
        return {**_FACTURACION_DEFECTO, **doc,
                "afectacion_por_tipo": {**_FACTURACION_DEFECTO["afectacion_por_tipo"],
                                        **(doc.get("afectacion_por_tipo") or {})}}
    return _cached("facturacion", _load)


def copia_comprobantes() -> str:
    """Quién recibe copia de cada correo con un comprobante (decisión del usuario, 2026-11-27)."""
    return (get_facturacion().get("copia_comprobantes") or get_organizacion().get("email") or "").strip().lower()


def copia_constancias() -> str:
    """Copia de toda constancia enviada a un socio: el correo de IPIDET y consejo, hoy administración
    (decisión del usuario, 2026-12-14: «tiene que estar siempre en copia administracion@»)."""
    return (get_organizacion().get("email") or "").strip().lower()


def set_facturacion(campos: dict) -> None:
    _config.update_one({"_id": "facturacion"}, {"$set": campos}, upsert=True)
    invalidar()


# ── Alianzas ───────────────────────────────────────────────────────────────────

def get_alianzas_config() -> dict:
    def _load():
        return {**_ALIANZAS_DEFECTO, **(_config.find_one({"_id": "alianzas_config"}) or {})}
    return _cached("alianzas_config", _load)


def set_alianzas_config(campos: dict) -> None:
    _config.update_one({"_id": "alianzas_config"}, {"$set": campos}, upsert=True)
    invalidar()


def get_alianzas_por_revisar() -> int:
    return _cached("alianzas_por_revisar", lambda: db.alianzas.count_documents({"estado": "nueva"}))


def get_ponentes_config() -> dict:
    def _load():
        return {**_PONENTES_DEFECTO, **(_config.find_one({"_id": "ponentes_config"}) or {})}
    return _cached("ponentes_config", _load)


def set_ponentes_config(campos: dict) -> None:
    _config.update_one({"_id": "ponentes_config"}, {"$set": campos}, upsert=True)
    invalidar()


def get_ponentes_por_revisar() -> int:
    return _cached("ponentes_por_revisar", lambda: db.ponentes.count_documents({"estado": "nuevo"}))


def get_postulantes_por_atender() -> int:
    """Postulaciones abiertas con el seguimiento vencido o para hoy (contador del menú).
    No cuenta las que no tienen responsable: el usuario lo pidió así (2026-12-07)."""
    from datetime import date
    hoy = date.today().isoformat()
    return _cached("postulantes_por_atender", lambda: db.postulantes.count_documents({
        "etapa": {"$in": list(ETAPAS_POSTULANTE_ABIERTAS)},
        "fecha_seguimiento": {"$nin": [None, ""], "$lte": hoy},
    }))


# ── Agente de correos ──────────────────────────────────────────────────────────

def get_agente_config() -> dict:
    def _load():
        return {**_AGENTE_DEFECTO, **(_config.find_one({"_id": "agente_correo_config"}) or {})}
    return _cached("agente_correo_config", _load)


def set_agente_config(campos: dict) -> None:
    _config.update_one({"_id": "agente_correo_config"}, {"$set": campos}, upsert=True)
    invalidar()


def get_correos_por_atender() -> int:
    return _cached("correos_por_atender", lambda: db.correos.count_documents(
        {"estado": {"$in": ["pendiente", "error"]}, "$expr": {"$not": [CORREO_INFORMATIVO]}}))


def get_faqs_por_revisar() -> int:
    return _cached("faqs_por_revisar", lambda: db.faqs_propuestas.count_documents({"estado": "pendiente"}))


# ── Períodos ───────────────────────────────────────────────────────────────────

def _anio_lima() -> int:
    return datetime.now(timezone(timedelta(hours=-5))).year


def _es_periodo(valor) -> bool:
    return isinstance(valor, str) and bool(re.fullmatch(r"\d{4}", valor))


def _periodos_con_cobros() -> list[str]:
    return sorted((p for p in db.payments.distinct("periodo") if _es_periodo(p)), reverse=True)


def get_periodos() -> list[str]:
    """Todos los períodos conocidos (con cobros o con producto), del más nuevo al más viejo."""
    def _load():
        conocidos = set(_periodos_con_cobros())
        conocidos.update(p for p in db.productos.distinct("periodo") if _es_periodo(p))
        return sorted(conocidos, reverse=True)
    return _cached("periodos", _load)


def get_periodos_cobranza() -> list[str]:
    """Los años que muestran a la vez Cobranzas y las estadísticas, del más viejo al más nuevo: los cuatro últimos con cobros.
    No depende del período de trabajo: al empezar un año, los anteriores siguen a la vista."""
    return _cached("periodos_cobranza", lambda: _periodos_con_cobros()[:4][::-1], al_dia=True)


def periodo_valido(valor: str | None) -> str:
    """El año pedido si tiene cobros; si no, el período de trabajo."""
    return valor if valor and valor in get_periodos_cobranza() else get_periodo_actual()


def get_periodos_cobro() -> list[str]:
    """Períodos que se pueden cobrar hoy: los que tienen un producto de cuota activo."""
    def _load():
        valores = db.productos.distinct(
            "periodo", {"activo": True, "tipo": {"$in": list(TIPOS_CUOTA)}}
        )
        return sorted((p for p in valores if _es_periodo(p)), reverse=True)
    return _cached("periodos_cobro", _load)


def get_periodo_actual() -> str:
    """
    Período de trabajo de toda la plataforma.

    Se puede fijar en /configuracion. Si no, es el año en curso cuando ya tiene
    cobros generados; si aún no, el último período con cobros — así el cambio de
    año ocurre al generar los cobros del año nuevo, no a medianoche del 1 de enero.
    """
    def _load():
        doc = _config.find_one({"_id": "periodo_actual"})
        if doc and _es_periodo(doc.get("valor")):
            return doc["valor"]
        anio = str(_anio_lima())
        con_cobros = _periodos_con_cobros()
        if anio in con_cobros:
            return anio
        anteriores = [p for p in con_cobros if p < anio]
        return anteriores[0] if anteriores else anio
    return _cached("periodo_actual", _load)


def set_periodo_actual(valor: str) -> None:
    """Fija el período de trabajo; con valor vacío vuelve a derivarse de los datos."""
    if _es_periodo(valor):
        _config.replace_one({"_id": "periodo_actual"}, {"_id": "periodo_actual", "valor": valor}, upsert=True)
    else:
        _config.delete_one({"_id": "periodo_actual"})
    invalidar()


def es_periodo_fijado() -> bool:
    return _config.find_one({"_id": "periodo_actual"}) is not None


def get_periodo_anterior(periodo: str | None = None) -> str:
    """Período inmediatamente anterior a `periodo` entre los conocidos."""
    periodo = periodo or get_periodo_actual()
    previos = [p for p in get_periodos() if p < periodo]
    return previos[0] if previos else str(int(periodo) - 1)
