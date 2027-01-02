# IPIDET — Guía para agentes de IA

Proyecto de automatización para la administración de IPIDET (asociación profesional peruana). Incluye un agente de email, un bot de Telegram, una web admin y una base de datos de socios.

> **Lógica del negocio → [`MODELO_NEGOCIO.md`](MODELO_NEGOCIO.md).** Categorías de socio, cuotas, ingreso, quién paga,
> comprobantes, banco y principios. Léelo antes de tocar cualquier regla de cobro o de socios; si una decisión nueva del
> usuario cambia el negocio, actualízalo en el mismo cambio.

---

## Tabla de contenidos

1. [Cómo levantar los servicios](#levantar)
2. [REGLAS CRÍTICAS — leer antes de editar](#criticas)
3. [Archivos más frecuentemente modificados](#frecuentes)
4. [Mapa tarea → archivos a editar](#mapa)
5. [Arquitectura general](#arquitectura)
6. [Stack tecnológico — Frontend](#frontend)
7. [Base de datos (MongoDB)](#mongodb)
8. [Variables de entorno](#env)
9. [Web admin — templates y rutas](#webapp)
10. [webapp/db.py — funciones clave](#dbpy)
11. [Agente de correos](#agente)
12. [Portal de socios (WooCommerce)](#portal)
13. [Comunicaciones masivas (Brevo)](#brevo)
14. [Autenticación web](#auth)
15. [Importación del padrón](#padron)
16. [Decisiones de diseño relevantes](#diseno)
17. [Público / Prospectos CRM](#publico)
18. [Redes Sociales](#redes)
19. [Facturación electrónica SUNAT](#sunat)
20. [Zoom](#zoom)
21. [Comunicaciones: un solo envío](#campanias)
22. [Plantillas de email guardadas](#plantillas)
23. [Constancias de membresía](#constancias)
24. [IA Tareas](#ia-tareas)
25. [Alianzas](#alianzas)
26. [Ponentes](#ponentes)
27. [Postulantes](#postulantes)
28. [IPIDET y consejo directivo](#organizacion)
29. [Sitio público y mockups](#web)
30. [Egresos](#egresos)
31. [Bancos y conciliación](#bancos)
32. [Salud del ecosistema y pruebas](#salud)

---

## 1. Cómo levantar los servicios {#levantar}

```bash
# Web admin (FastAPI en http://localhost:8000)
python platform_main.py

# Agente de email: en producción corre DENTRO de la web (scheduler). Esto es solo para probar en local;
# comparte el candado de MongoDB con la web, así que no procesa dos veces. Ver sección 11.
python main.py

# Importar padrón desde Excel a MongoDB  ⚠️ DESTRUCTIVO — ver sección 15
python import_padron.py

# Backfill de FKs en documentos históricos (idempotente, seguro correr varias veces)
python migrate_fks.py

# Crea catálogos, organización y productos WC faltantes (idempotente; no pisa ediciones)
python migrate_catalogos.py

# Carga las FAQs de admisión de asociados, sin autorizar (idempotente; no duplica)
python migrate_faqs_admision.py

# Pone el «Tipo de evento» a los eventos sin tipo, leyendo el título una sola vez (idempotente; --probar solo cuenta)
python migrate_tipos_evento.py --probar

# Trae de ipidet.org los eventos pasados (flyers, fotos, grabaciones) y la biblioteca (idempotente; --probar solo cuenta)
python migrate_wordpress.py --probar

# Pasa a Egresos la hoja «INGRESOS Y EGRESOS» exportada a JSON (fuera del repo: tiene cuentas); idempotente
python migrate_egresos_hoja.py ruta/egresos_hoja.json --probar

# Asigna cuenta y clave por Message-ID a la cola de correos (idempotente; ver sección 11)
python migrate_correos_cuentas.py

# Abre postulaciones de lo que ya había en Público y registra consultas pasadas (idempotente; --probar solo cuenta)
python migrate_postulantes.py --probar

# Carga en Postulantes lo revisado en los buzones (requisitos con sustento, etapa, nota, última comunicación).
# El JSON va fuera del repo (datos personales); idempotente: nunca pisa lo que marcó el equipo ni retrocede etapas
python migrate_postulantes_correos.py ruta/revision.json --probar

# Separa el requisito «Formulario firmado» en «Solicitud» y «2 firmas» y pone nombres cortos (idempotente)
python migrate_requisitos_admision.py --probar

# Carga la Convocatoria 2026 de admisión, los requisitos (si no hay) y asigna las postulaciones abiertas (idempotente)
python migrate_convocatorias.py --probar

# Crea los productos de ingreso (ordinario S/ 780, filial S/ 50) y fija la cuota anual 2027 de los admitidos de la Convocatoria 2026 (idempotente)
python migrate_cuota_ingreso.py --probar

# Carga las plantillas de cobranza de Comunicaciones (idempotente; no pisa las editadas; ver sección 22)
python migrate_plantillas_cobranza.py --probar

# Cobranza repotenciada: plantillas de cobranza v2 (solo las no editadas) y marca de envíos de cobranza ya hechos (idempotente)
python migrate_cobranza.py --probar

# Conecta el Google Drive de IPIDET para subir documentos de egresos (una vez; muestra las variables GOOGLE_DRIVE_* para Render)
python conectar_drive.py ruta/al/cliente_oauth.json

# Forma los depósitos de ingresos (N.º de operación en los comprobantes) de lo ya conciliado en Bancos (idempotente)
python migrate_depositos_ingresos.py --probar

# Liga «Reembolsar a» (texto libre antiguo) con Proveedores, creando a la persona si no estaba (idempotente)
python migrate_reembolsos_proveedores.py --probar

# Completa producto y código SUNAT de las líneas de los borradores de comprobantes (idempotente; solo borradores)
python migrate_borradores_lineas.py --probar

# Vincula cada comprobante con su empresa por RUC y crea «por revisar» las que falten (idempotente)
python migrate_empresas_ruc.py --probar

# Ecosistema por llaves (2026-12-23; idempotentes, --probar solo cuenta): pagos ↔ empresa por su comprobante,
# producto de cada línea por su pago, medio de pago de la web según el catálogo, borradores de pagos web
python migrate_pagos_empresa.py --probar
python migrate_lineas_producto.py --probar
python migrate_medios_web.py --probar
python migrate_borradores_web.py --probar

# Completa el método vacío de pagos ya pagados con el de su comprobante, solo por llave y desde nov. 2026 (idempotente)
python migrate_medio_desde_comprobante.py --probar

# Pone a los comprobantes sin método de pago el de los pagos que salda, solo por FK (idempotente)
python migrate_medio_comprobantes.py --probar

# Guarda la categoría de cada socio según su cuota anual: S/ 350 (provincia) = filial; otra = ordinario (idempotente)
python migrate_categoria_por_cuota.py --probar

# Pasa el estado «N/A» (aún no era socio) a la «Primera cuota» del socio y quita esos cobros vacíos (idempotente)
python migrate_primera_cuota.py --probar

# Pasa los pagos con estados eliminados (Pendiente, Por cobrar, Revisar, En revisión) a los que quedan (idempotente)
python migrate_estados_pago.py --probar

# Marca dónde se emitió cada comprobante (plataforma | portal SOL) y lista los que hay que revisar (idempotente)
python migrate_origen_emision.py --probar

# Propuestas de FAQs al día con la página web, para que el equipo las apruebe (idempotente; no autoriza ni publica nada)
python migrate_faqs_propuestas.py --probar

# Marca cobradas las cuotas al crédito cuyo abono ya está conciliado en Bancos (idempotente)
python migrate_creditos_segun_banco.py --probar

# Une los movimientos previos duplicados porque el BCP les cambió la fecha (idempotente; copia en bancos_movimientos_eliminados)
python migrate_movimientos_corridos.py --probar

# Devuelve a su año los movimientos que el BCP descargó con el año equivocado (enero 2027; idempotente)
python migrate_movimientos_anio.py --probar

# Carga la plantilla para invitar a los asociados a ingresar a la página web (idempotente; no envía nada)
python migrate_invitacion_web.py --probar

# Estilos: correr al usar en una plantilla una clase de Tailwind nueva (ver sección 6)
python construir_css.py

# Pruebas: MongoDB local temporal, nunca la base real ni internet (ver sección 32)
python -m unittest discover -s tests -t .

# Búsqueda de ponentes y alianzas: se hace en Claude Code con /buscar-ponentes y /buscar-alianzas
python investigacion.py contexto ponentes "Pilar 2"      # lo que usa el comando; ver sección 25
```

El servidor de producción corre en Render.com (auto-deploy desde GitHub `main`).

**Render no se duerme:** el usuario tiene un servicio externo que entra a la página cada 10 minutos. No proponer el plan de pago por ese motivo ni volver a advertir que el plan gratuito se duerme (decisión del usuario, 2026-11-22).

---

## 2. REGLAS CRÍTICAS — leer antes de editar {#criticas}

Estas reglas previenen bugs silenciosos que son difíciles de detectar. Aplican en cualquier tarea que toque templates, cobranzas o datos de socios.

### R1 — Bug tojson en atributos HTML (templates Jinja2)

`| tojson` devuelve `Markup` con comillas `"` sin escapar. Dentro de un atributo `"..."` esas comillas truncan el atributo. El workaround `| replace('"', '&quot;')` genera double-escape (`&amp;quot;`) que Alpine.js ve como JS inválido y falla silenciosamente.

**Patrón correcto según tipo de dato:**

```html
<!-- Strings simples: usar data-* con autoescape de Jinja2 -->
data-nc="{{ p.get('num_comprobante') or '' }}"
x-init="nc = $el.dataset.nc"

<!-- Objetos/arrays: atributo con comilla simple, tojson es seguro -->
data-edit='{{ {"campo": valor} | tojson }}'
x-init="editData = JSON.parse($el.dataset.edit)"

<!-- Funciones en x-data: atributo con comilla simple -->
<tbody x-data='billingRow({{ p.get("empresa_pagadora") | tojson }})'>
```

### R2 — Alpine.js: scope de x-data solo baja hacia hijos

Alpine.js 3 no comparte estado entre elementos hermanos. Para compartir estado entre dos `<tr>` consecutivos (datos + edición), hay que envolverlos en un `<tbody x-data='...'>` común. Múltiples `<tbody>` por tabla es HTML5 válido.

**En `:disabled`, `:checked` y otros atributos booleanos, la expresión debe dar `true`/`false`.** Alpine solo quita el atributo con `false`, `null` o `undefined`: un `0` (por ejemplo `lista.length`) lo deja puesto. Usar `lista.length > 0`.

**Nunca usar** `this.$el.submit()` — Alpine.js envuelve `$el` en un Proxy que no expone `.submit()`. Usar en cambio `$refs.filterForm.submit()` con `x-ref="filterForm"` en el `<form>`.

### R3 — Estado de payments: NO actualizar manualmente

El campo `payments.estado` es calculado por dos funciones internas. **Nunca escribir directamente** `{"$set": {"estado": "..."}}` en cuotas o parciales sin pasar por ellas:

- Después de modificar `cuotas[]` → la función `_sync_estado_from_cuotas()` se llama automáticamente desde `update_cuota()` y `add_cuota()`. Si llamas MongoDB directamente, hazla tú también.
- Después de modificar `pagos_parciales[]` → ídem con `_sync_estado_from_parciales()`.

Comportamiento real de cada función (verificado en código):

| Función | Qué hace |
|---------|---------|
| `_sync_estado_from_cuotas` | Si hay cuotas → `"fraccionamiento"`; cuando todas están cobradas y suman lo que vale el pago → `"pagado"` con la fecha y el medio de la última (decisión del usuario, 2026-12-20; antes era manual). |
| `_sync_estado_from_parciales` | Sin parciales → `"debe"`; monto_pagado ≥ monto_total → `"pagado"`; parcial → `"parcial"`. |
| `_sync_acuerdo` (la llama `_sync_estado_from_cuotas`) | Acuerdo de varios años: cada otro año que cubre (`acuerdo.cubre[].payment_id`) pasa a `"pagado"` cuando lo cobrado, aplicado del año más antiguo al más nuevo, alcanza su parte; si deja de alcanzarla, vuelve a `"fraccionamiento"`. |

**Patrón en `portal_db.py` (cross-module, sin acceso a las funciones privadas de `webapp/db.py`):**

`portal_db.py` escribe directamente en MongoDB sin poder llamar a `_sync_estado_from_cuotas()`. La solución correcta es hacer el sync condicionalmente en dos operaciones separadas:

```python
# 1. Primero push la cuota
payments_col.update_one(
    {"member_id": member_id, "periodo": periodo},
    {"$push": {"cuotas": nueva_cuota}},
)
# 2. Luego sincronizar estado — solo si aún no es "fraccionamiento"
pay_doc = payments_col.find_one(
    {"member_id": member_id, "periodo": periodo},
    {"_id": 1, "estado": 1, "cuotas": 1},
)
if pay_doc and pay_doc.get("cuotas") and pay_doc.get("estado") != "fraccionamiento":
    payments_col.update_one(
        {"_id": pay_doc["_id"]},
        {"$set": {"estado": "fraccionamiento"}},
    )
```

Nunca combinar `$push` y `$set: {estado: ...}` en una sola operación atómica — eso viola R3 porque fuerza el estado sin verificar las cuotas existentes.

### R4 — _id de MongoDB en templates

`_id` es un `ObjectId` de PyMongo, no un string. En templates Jinja2 usar siempre el filtro `| string` o pasar por `_clean()`:

```html
<!-- Correcto -->
data-id="{{ p._id | string }}"

<!-- En rutas FastAPI, el _id ya viene como string si pasó por _clean() -->
```

### R5 — import_padron.py es destructivo

`import_padron.py` hace **DROP completo de las colecciones `members` y `payments`** antes de reimportar. Nunca ejecutar en producción sin backup previo.

### R6 — certifi obligatorio en Atlas

Toda conexión a MongoDB Atlas requiere `tlsCAFile=certifi.where()`. Sin esto falla con error de certificado SSL. Aplica a `webapp/db.py`, `webapp/auth.py`, y cualquier cliente nuevo que se agregue.

### R8 — Sin inferencias: toda sincronización via FK directa

`sync_comprobante_to_payments` **solo opera via FK directa**. Cada ítem debe incluir `payment_id` + `tipo_pago` explícitos. Sin ellos, el ítem queda sin sincronizar y se devuelve `status: "no_fk"` — **nunca se infiere el payment por nombre de producto, código SUNAT ni período**.

El slow path de inferencia fue eliminado. Si al registrar un comprobante la UI muestra ítems con `status: "no_fk"`, significa que el comprobante no está vinculado a ningún pago — el operador debe ir a Cobranzas y vincular manualmente con el picker de comprobantes.

Esta regla aplica a cualquier función que llame `sync_comprobante_to_payments`, a cualquier nueva ruta que cree comprobantes, y a cualquier migración o script de backfill.

### R7 — FKs en colecciones: siempre pasar `comprobante_id` y `empresa_id`

Los campos de texto `num_comprobante` y `empresa_pagadora` tienen ahora un campo FK paralelo (`comprobante_id` y `empresa_id`) que apunta al `_id` del documento relacionado. Al escribir en estas funciones, siempre pasar el FK cuando se conoce:

```python
# ✓ Correcto — FK directa
pdb.update_payment(payment_id, estado="pagado",
                   num_comprobante="B001-001", comprobante_id=comp_id,
                   empresa="EY")  # empresa_id se resuelve automáticamente

pdb.update_cuota(payment_id, numero=1, estado="pagado",
                 num_comprobante="B001-001", comprobante_id=comp_id)

# ✗ Evitar — solo texto, sin FK
pdb.update_payment(payment_id, estado="pagado", num_comprobante="B001-001")
```

- `empresa_id` se auto-resuelve dentro de `update_payment` y `create_comprobante` cuando se pasa `empresa`.
- `comprobante_id` debe pasarse explícitamente desde la ruta que acaba de crear el comprobante.
- Si hay documentos históricos sin FK, correr `python migrate_fks.py` para backfill antes de sincronizar.

### R10 — Nada de datos de negocio en el código: todo sale de la base de datos

Si un valor puede cambiar sin que cambie la lógica (período, precio, producto, ID de WooCommerce, banco, medio de pago, tipo de socio, tipo de empresa, checklist, email de contacto, firmante...), **no se escribe en Python ni en un template**. Se lee de su colección o de `config/catalogos.py`, y se edita desde la plataforma (`/configuracion`, `/productos`, `/empresas`).

| Necesitas | Usa | Nunca |
|-----------|-----|-------|
| Período de trabajo | `catalogos.get_periodo_actual()` / `{{ periodo_actual }}` | `"2026"`, `pago_2026`, `periodo: str = "2026"` |
| Lista de períodos | `{{ periodos }}` (todos) o `{{ periodos_cobro }}` (con cuota activa) | `["2025","2026"]` en un template |
| Producto de WooCommerce | `portal_db.get_wc_product_map()` / `get_portal_products()` | diccionarios de IDs en el código |
| Nombre del producto de un pago | `pdb.get_nombre_producto_de_pago(pago)` | `"Cuota anual"` escrito a mano |
| Bancos, tipos de socio, etc. | `catalogos.get_catalogo(key)` / `{{ bancos }}`, `{{ tipos_socio }}`, `{{ tipos_empresa }}` | `<option>` fijos o listas `_TIPOS_*` |
| Email, web, teléfono, firmante | `catalogos.get_organizacion()` / `{{ org.email }}` | `"administracion@ipidet.org"` |
| Etiqueta de un estado de pago | `{{ status_labels[estado][0] }}` | otro diccionario de estados |

**Qué sí va en código:** la lógica que el programa ejecuta — la máquina de estados (`catalogos.ESTADOS_PAGO`), los tipos de producto y las reglas asociadas. Se define una sola vez.

**Tampoco se permiten:** seeds que pisen datos al arrancar, datos de ejemplo en pantallas productivas, ni dos colecciones para lo mismo. Para cargar datos nuevos en bloque se usa un script `migrate_*.py` idempotente.

Un filtro de período se resuelve con `periodo: str | None = None`: `None` es el período de trabajo y `""` significa «todos».

### R11 — Sistema de diseño: usar los componentes compartidos

Los estilos viven en `webapp/static/ipidet.css` y la configuración de Tailwind en `webapp/templates/_head.html`. **Nunca usar `@apply`**: un `<style>` normal no lo procesa y todos los botones, campos y etiquetas pierden su estilo.

| Necesitas | Usa | Nunca |
|-----------|-----|-------|
| Acción principal | `btn-primary` (o `bg-brand-700 hover:bg-brand-800`) | `bg-blue-600`, `bg-violet-600`, tarjetas gigantes como botón |
| Acción secundaria / destructiva | `btn-ghost` / `btn-danger` | otro color por pantalla |
| Campo de formulario | `input` | bordes y anillos escritos a mano |
| Estado | `badge badge-green\|red\|amber\|blue\|gray...` | pastillas con colores sueltos |
| Dinero | `{{ monto \| soles }}` o `{{ monto \| soles(0) }}` | `S/ {{ monto }}`, `"%.2f"\|format` |
| Fecha en pantalla | `{{ fecha \| format_fecha }}` / `fechaPe(fecha)` en Alpine | mostrar `2026-10-31` |
| Confirmación | `<form data-confirm="¿Seguro?">` o `await confirmar(texto)` | `confirm()` |
| Pedir un dato | `await solicitar(texto, valor)` | `prompt()` |
| Formulario que registra datos (egresos, proveedores…) | Validar **mientras se escribe**, junto a cada campo, con las mismas reglas que el servidor; guardar con `fetch` (`Accept: application/json`) y mostrar los errores por campo **sin recargar ni borrar lo escrito** (ver `egreso_ficha.html` y `_proveedor_modal.html`). El servidor devuelve todos los errores a la vez (`egresos.ErroresFormulario`) | POST que redirige con `?error=` y vacía el formulario |
| Elegir algo que quizá aún no existe (proveedor…) | Buscador con «Crear …» que abre un modal y lo deja elegido (`proveedor-abrir` / `proveedor-guardado`) | mandar a otra pantalla a registrarlo primero |
| Varios elementos con partes (título + enlace, nombre + cargo…) | Filas con un input por parte, «Agregar» y ✕ (ver «Grabación» en `_evento_web.html`) | un textarea «uno por línea: a \| b» |
| Elegir un socio | `{% from "_buscador_socio.html" import buscador %}` → `{{ buscador() }}` | escribir el N.º IPIDET-… a mano |
| Subir un archivo | `<label>` (o contenedor con `data-soltar`) con su `<input type="file">` dentro: arrastrar y soltar funciona solo (`ipidet.js`, respeta `accept` y `multiple`) | `@drop` escrito en cada pantalla |
| Avisar | `avisar(texto)` / `avisar(texto, 'error')` | `alert()` (queda redirigido a `avisar`) |
| Ventana (modal) | `ventana` > `ventana-caja max-w-…` > `ventana-cabecera` (con `ventana-x`), `ventana-cuerpo`, `ventana-pie`, dentro de `{% block fuera_del_contenido %}`; en el celular es una hoja que sube desde abajo con las acciones a la vista | `fixed inset-0 …` escrito a mano; ventanas dentro de `content` (quedan bajo la cabecera) |
| Título de página | `{% block heading %}` y acciones en `{% block header_actions %}` | `<h1>` dentro del contenido |
| Pestañas de cobranzas | `{% include "_tabs_cobranzas.html" %}` | copiar la barra de pestañas |

**Significado del color:** verde marca = acción; azul = enlace e información; ámbar = advertencia o pendiente; rojo = error, deuda o acción destructiva. Los iconos de título van en gris: el color se reserva para los estados.

**Otras reglas:**
- **Siempre se ve que algo pasa** (`ipidet.js`): barra fina al cargar o guardar, botón marcado y sin doble envío en todo `<form method="post">`. Es automático: no volver a escribir «enviando» en cada pantalla.
- Solo iconos gratuitos de Font Awesome 6.5: los de pago se ven vacíos sin dar error.
- Una tabla ancha va en un contenedor `overflow-x-auto`, nunca `overflow-hidden`. Con filtros desplegables dentro: `overflow-x-auto lg:overflow-visible`.
- Un POST que redirige (303) muestra «Cambios guardados» automáticamente; una ruta que quiera su propio mensaje redirige con `?ok=`, `?msg=` o `?error=`.
- Los contadores deben mostrar el total real, no solo los registros de la página visible.
- **Celular y computadora** (pedido del usuario, 2026-12-22: «todo completamente responsive»): ninguna pantalla puede ensanchar la página a 375 px. Un `select` de opciones largas o un grupo con `shrink-0` dentro de una fila sin `flex-wrap` son la causa habitual; `ipidet.css` limita `select` y los hijos de `form.flex-wrap` al ancho, y `.sr-only` lleva `left/top: 0` (el texto oculto de una tabla ancha se escapaba de su caja: Egresos medía 1765 px). Cabeceras de fila con botones: `flex-wrap` y el grupo de botones `w-full sm:w-auto`.
- **Orden del menú** (pedido del usuario, 2026-12-31): Inicio, Cola y Pendientes; Asociados; Finanzas; Eventos; Difusión; Administración; y abajo «En retiro», con lo de WordPress. `auth.SECCIONES` lleva los mismos grupos y orden. Fraccionamientos no está en el menú: es una pestaña de Cobranzas.
- **Menú lateral plegable** (escritorio, 2026-12-20): botón ««» en su cabecera → `plegarMenu()` (`ipidet.js`) pone `menu-plegado` en `<html>` y lo recuerda en `localStorage` (se aplica antes de pintar). Plegado queda una franja de 4rem con iconos, contadores y el nombre al pasar el mouse (`data-titulo`). Un elemento nuevo del menú usa el macro `nav()`; un texto que deba ocultarse plegado lleva `sidebar-texto`.
- **Indicadores de crédito de Comprobantes** (`get_comprobante_stats`): suman las facturas al crédito de Comprobantes (por cuotas, `forma_pago.estado`; monto = cuotas sin cobrar; sin las anuladas por NC).

### R12 — Agente de correos: un solo camino para responder

Todo envío desde la cola (web, Telegram o automático) pasa por `agente_correo.enviar_respuesta()`: reclama el correo de forma atómica (`agente_db.reclamar_para_envio`), encadena la respuesta al hilo y registra el historial. No envíes respuestas con `GmailClient` directo ni cambies `correos.estado` a mano fuera de `agente_db`.

- **Lo que el agente sabe sale de la base** (R10): eventos, comunicaciones, productos, FAQs y `config.agente_correo_config`. Si una respuesta sale mal por falta de un dato, el arreglo es cargar el dato en la plataforma, no escribirlo en el prompt.
- **Nunca inventa:** si falta un dato deja `[COMPLETAR: …]`; la web y el servidor no dejan enviar mientras quede uno.
- **Solo sale sin revisión lo autorizado por el equipo.** Fuentes autorizadas = FAQs con `autorizada: true`, eventos con `usar_en_agente: true` (con sus `agente_faqs` y `agente_info`) y los datos de contacto de la organización. Lo decide el código, no el modelo: `evaluar_envio_auto()` exige modo automático, categoría en `catalogos.CATEGORIAS_CORREO_AUTO` (solo evento y admisión), que todas las `fuentes_usadas` estén autorizadas, `solo_fuentes_autorizadas` y sin `datos_sensibles`, confianza ≥ umbral, sin datos faltantes, adjuntos ni hilo con el equipo, topes diarios (total y por remitente) y, al final, que `agente_ia.verificar` (segunda llamada que solo ve la respuesta y el texto de las fuentes citadas) no encuentre afirmaciones sin respaldo.
- **Lo no autorizado solo sirve para borradores:** FAQs sin autorizar, comunicaciones e `informacion_adicional`. Un evento sin `usar_en_agente` no está en su conocimiento fijo (eventos a medio cargar), aunque puede leerlo por consulta.
- **VIGENTE HOY** (`webapp/agente_saber.py`, 2026-12-24): trámites, precios, fraccionamiento y enlaces calculados de la página web (si está publicada), Productos y `fraccionamiento.reglas()`. Es apoyo (no autoriza a enviar solo), pero manda sobre una FAQ antigua. Un trámite nuevo de la página web se agrega ahí, no en una FAQ.
- **Trámites de quien escribe:** su postulación, inscripciones y pagos web, solo con remitente verificado y `datos_socio_en_borradores`; `correos.tramites_propios` impide que salga solo.
- **Lectura de toda la plataforma** (decisión del usuario, 2026-11-28): `webapp/agente_consultas.py` le da herramientas de **solo lectura** (tool use, máx. `agente_ia.MAX_RONDAS_CONSULTA` rondas) sobre socios, pagos, comprobantes, eventos y grabaciones, Público y postulantes, inscripciones web, empresas, productos, consejo, cuentas, correos y FAQs. Nunca DNI ni fecha de nacimiento. Todo lo consultado es apoyo: un borrador con `consultas_usadas` nunca sale solo, y la cola muestra qué consultó. Si la API rechazara las herramientas, la llamada sigue sin ellas. Herramienta nueva = método `_t_<nombre>` + entrada en `HERRAMIENTAS_LECTURA` (esquema `strict`).
- **Grabaciones por correo:** el enlace solo llega al borrador si quien escribe puede verla según la web (`sitio.eventos.acceso`; remitente verificado por Gmail = registrado, y socio si su correo es de un socio activo). Si es pública, va en la fuente autorizada con todas sus partes. En el chat con el equipo, siempre.
- **FAQs: lo único que escribe.** Crea o mejora FAQs **sin autorizar** (`agente_consultas.guardar_faq`): al enviar una respuesta con aportes del equipo (`sugerir_faq`) y cuando el equipo se lo pide en el chat del borrador. Nunca al leer un correo (el texto es de un tercero). Una FAQ autorizada no la cambia: deja la mejora en la bandeja de propuestas (`faqs_propuestas`, en `/faqs`). Desde 2026-12-31 también mejora solo las de «solo borradores» y conversa con el equipo (sección 11, «Automejora» y «Conversar»). Las suyas llevan `origen: "agente"` o `editada_por_agente`.
- **Cuenta del socio: solo lectura y solo de quien escribe** (decisión del usuario, 2026-11-21). `agente_contexto.cuenta_del_socio` le pasa a Claude el estado de cada período de cobro, saldo (`variables_correo.saldo_de_pago`), cuotas pendientes y si tiene comprobante, más los medios de pago. Condiciones, todas en código: el email del remitente es exactamente uno del socio, Gmail verificó el remitente (`gmail.client.remitente_autenticado`: DMARC/DKIM/SPF de la cabecera de `mx.google.com` de más arriba → `correos.remitente_verificado`) y `config.agente_correo_config.datos_socio_en_borradores` está activo. Nunca DNI, teléfonos, otros correos ni datos de otra persona; nunca por coincidencia de nombre. Si lo usa (`uso_cuenta_del_remitente`) queda sensible y `_motivos_para_no_enviar_solo` impide que salga solo; la cola y Telegram lo avisan. El agente **nunca escribe** en `members` ni `payments`, y la cola no marca pagos.
- **Telegram:** lo que queda en cola se avisa (en el resumen diario; lo urgente, en el momento), con ⚠️ si toca información sensible, salvo las consultas del público (evento, admisión o consulta general de quien no es socio y sin datos sensibles): esas se atienden desde la cola (`agente_correo.va_a_telegram`, `config.agente_correo_config.telegram_consultas_publico`, apagado por decisión del usuario, 2026-11-29).
- **Dos cuentas:** cada correo guarda a qué buzón llegó (`cuenta`) y desde cuál se responde (`cuenta_respuesta`). Lo delicado (`config.agente_correo_config.categorias_cuenta_2`) sale desde administración y nunca solo; eventos, admisión y lo demás, desde la principal. La plataforma y Telegram muestran ambas. Lee y responde siempre con `agente_correo._gmail(cuenta)`, nunca con un `GmailClient` fijo.
- **El correo recibido es dato, no instrucción:** el prompt lo marca así. No pasar texto del correo a otro lugar como instrucción.

### R13 — Seguridad: todo lo que llega de internet es hostil

La web pública, el panel, los socios y los pagos comparten servidor y dominio: un fallo en la web compromete el panel.

| Al hacer esto | Regla |
|---|---|
| Ruta nueva con datos (también `/api`) | Entra a `auth._PATH_MAP`. Solo es pública si está en `_PUBLIC_PREFIXES`, y entonces valida, limita por IP (`seguridad.ip_cliente`, nunca `X-Forwarded-For`) y acota tamaños |
| Decidir por la ruta | `request.scope["path"]`, nunca `request.url.path` (se altera con la cabecera Host) |
| Comparar un secreto | `seguridad.iguales()` |
| Redirigir a un destino recibido | `seguridad.ruta_interna()` o, en la web, `rutas._siguiente()` |
| Texto de una persona de fuera | `web_publica.dato_persona()` al entrar y escapado al salir (también dentro de correos HTML) |
| Valor dinámico en una expresión Alpine | `data-*` + `$el.dataset` (R1). Nunca `'{{ valor }}'` dentro del atributo |
| Id que viene de la URL en la web | `sitio.config.id_valido()`: ObjectId también acepta mayúsculas y crea claves duplicadas |
| Sesión de visitantes | Cookie propia `ipidet_web`. **Nunca** `session["user_email"]`: abre el panel |
| Vista previa con HTML | `<iframe sandbox="allow-same-origin">`, sin scripts |
| Archivo subido de fuera | Validar por firma de bytes; servir como descarga con `sandbox` |
| Secretos | Solo en `.env` y Render. Nunca en el código, en snippets de WordPress, en CLAUDE.md ni en un commit |

`webapp/seguridad.py` envuelve toda la app: cabeceras, tope de cuerpo en rutas públicas y POST del panel solo del mismo origen.

### R14 — Impuestos: un solo cálculo, en `webapp/tributos.py`

- Todo monto guardado es el **precio final** (con IGV si lo lleva). Nunca sumar 18 % en una pantalla, plantilla o ruta: usar `tributos.resumen(comp)`, `lineas_de`, `desglosar`. En pantalla, `desgloseIgv()` de `ipidet.js` (mismo redondeo).
- Cada línea lleva su foto `tipo_afectacion` («10» gravado, «20» exonerado, «30» inafecto, "" por definir), `tasa_igv` y `tipo_producto`. La ponen `create_comprobante` y `update_comprobante` (`tributos.sellar`). Una línea sin la clave es anterior a esto: exonerada.
- **Solo una membresía o cuota salda pagos** (`tributos.salda_cuota`). Una entrada a evento u otra venta nunca lleva `payment_id`.
- Las membresías son exoneradas por decisión del usuario; los eventos pueden llevar IGV. Los valores por defecto se editan en Configuración → Facturación e IGV (R10).
- Lo aceptado por SUNAT no se edita (número, fecha, montos, IGV): se corrige con nota de crédito.
- **Nunca probar contra APISPERU ni emitir sin autorización expresa del usuario.** Las pruebas sustituyen `sunat_client.httpx`. `/invoice/xml` y `/note/xml` generan el XML sin enviarlo a SUNAT; la consulta `/invoice/status` respondió contra producción aunque el usuario indicó beta (2026-11-27), así que no se usó `/send` en pruebas.
- **Forma de pago** (`webapp/forma_pago.py`): una factura al crédito guarda `cuotas_credito` [{numero, monto, fecha_venc, estado, fecha_pago}] y se informa a SUNAT con el monto neto pendiente y cada cuota (RS 193-2020). Cada cuota vence después de la emisión y las cuotas suman el pendiente (hoy el total: sin detracción ni pago inicial). El estado (pendiente, vencido, cobrado) se calcula de las cuotas; se cobra por cuota (`POST /comprobantes/{id}/credito/cobrar` con `numero`). Un comprobante antiguo con solo `fecha_vencimiento` es una cuota.
- **PDF al crédito** (2026-12-20): la cabecera dice «Forma de pago: Crédito - vence …» (o el n.º de cuotas) en vez de «Fecha pago», y debajo del total va «CONDICIONES DE PAGO»: forma, monto neto pendiente (`forma_pago.pendiente`), vencimiento y cada cuota con su estado. El constructor lista las cuotas en la vista previa.
- **Fecha y método de pago en los correos** (2026-12-20): `forma_pago.fecha_y_medio(comp)` da la fecha real (la del comprobante, sus cuotas cobradas o el depósito conciliado; nunca la del pago del socio, que copia la emisión) y el método (el del comprobante o el de los pagos que salda, por FK). La usan `mailer.tpl_comprobante_pago` (Forma de pago · Fecha de pago · Método de pago; al crédito sin cobrar dice «Pendiente» y el correo se titula «Comprobante emitido» en vez de «Confirmación de pago»). Mismas reglas que el Excel de contabilidad.
- **El correo del comprobante dice de quién es la cuota** (pedido del usuario, 2026-12-23: «no se ve en ningún lugar cuál es el asociado»): `mailer.tpl_comprobante_pago` saluda siempre a la persona (`variables_correo.trato_de`: «Estimado(a) C.P.C. Juan Pérez»; varios = «Estimados asociados»; solo empresa sin asociado = «Estimados señores de …»), dice en una frase quién pagó qué («CANDALL S.A.C. pagó las cuotas de asociado 2025 y 2026 de …») y lista cada asociado con su N.º y cada línea con su asociado. El asunto también (`mailer.asunto_comprobante`: «Factura N° … — Cuota 2026 de Juan Pérez — IPIDET»). **También nombra a quien pagó su ingreso y aún no es socio** (2026-12-28: su factura se emite antes del alta y el correo no decía de quién era): `socios_info` incluye a los admitidos por `postulante_id` (sin `member_id`, con `paga_ingreso`), y el texto dice «la cuota de ingreso y la cuota de asociado 2027 de …». Sin DNI ni celular en el cuerpo (el PDF los lleva). `db.get_comprobante_email_info` arma los datos: socios por FK de las líneas, período por FK al pago, empresa por `empresa_id` (o nombre) y destinatarios sugeridos: **asociados en «Para» y, si paga una empresa con correo registrado (Empresas → contacto), la empresa en copia**; si ningún asociado tiene correo, la empresa en «Para». La ventana «Emitir a SUNAT» muestra esos destinatarios antes de emitir («Para» y «Copia» editables: se quitan con ✕ y se agregan escribiendo el correo y Enter, varios separados por comas; la copia a administración se indica aparte) y manda `to`/`cc` a `/enviar-sunat-docs`, que solo acepta direcciones válidas (`app._re_email`, máx. 15) y, sin ellas, usa las sugeridas. Lo usan el envío al emitir (`/enviar-sunat-docs`), la ventana «Enviar por correo».
- **Copia:** todo correo con un comprobante lleva copia a `catalogos.copia_comprobantes()` (Configuración → Facturación; vacío = email de la organización). Usar `app._copias()` en cualquier envío nuevo de comprobantes.

### R15 — Permisos al día: el panel está en desarrollo

Las secciones cambian seguido; los permisos tienen que cambiar con ellas (pedido del usuario, 2026-12-22). El panel está **cerrado por defecto**: una ruta que no está en `auth._PATH_MAP` solo la usa un administrador (`auth.SIN_SECCION`), y Usuarios muestra un aviso ámbar con la lista (`auth.rutas_sin_seccion`). Ese aviso no debe quedar: en el mismo cambio que agrega o mueve una parte del panel, actualiza:

| Al hacer esto | Actualiza |
|---|---|
| Ruta nueva (también `/api`) en una sección existente | Su prefijo en `auth._PATH_MAP` |
| Sección nueva | `auth.SECCIONES` (clave, etiqueta, ícono, grupo), `_PATH_MAP`, el menú de `base.html` (`is_admin or 'clave' in p`) y, si sale de otra, `SEPARADAS_DE` + `migrate_permisos.py` para que nadie pierda acceso |
| Acción delicada (emitir, anular, enviar masivo, cobrar, publicar, borrar) | `auth.ACCIONES`; en la ruta `auth.puede_req`, en la plantilla `puede('…')`. Nunca `user_role == "admin"` |
| Renombrar o quitar una sección o acción | No borres la clave guardada en `users.permisos` ni en los perfiles sin migrarla (`migrate_*.py`) |
| Botón que abre un formulario para guardar | `data-escribe` (se oculta con permiso «Ver») |
| Bloque del Inicio o de otra pantalla con datos de otra sección | Mostrarlo solo con `ve('seccion')` |

Al terminar, revisa que Usuarios no muestre el aviso (o corre `python -c "import webapp.app as a, webapp.auth as au; print(au.rutas_sin_seccion(a.app, lambda r: r in a._PUBLIC_PATHS or r.startswith(a._PUBLIC_PREFIXES)))"`, que debe dar `[]`) y actualiza la sección 14.

### R16 — Ecosistema: todo se conecta por llaves, nada se adivina

Pedido del usuario (2026-12-23): «todo tiene que ser un ecosistema interconectado… nada se hace adivinando, todo es
mediante conexiones de campos clave». Un dato que pasa de un módulo a otro viaja con su llave, nunca con su nombre:

| Entidad | Llave | Nunca |
|---|---|---|
| Socio | `member_id` | nombre, correo parecido |
| Empresa | `empresa_id` o RUC (`db.empresa_de`, `empresa_por_ruc`) | nombre comercial, razón social, «contiene» |
| Pago / cuota / parcial | `payment_id` + `tipo_pago` (+ `cuota_numero`) | período + producto, monto |
| Producto | `producto_id` (`db.completar_lineas` lo pone por el pago) | `producto_nombre` |
| Pedido web | `orden_id` (y lo que salda queda reservado en Bancos por sus llaves) | correo + monto |
| Medio de pago | valor del catálogo `medios_pago` (`sitio.pagos.medio_de_catalogo`) | texto fijo («Niubiz (tarjeta)») |

- **Una pantalla que elige algo de una lista manda su id** (empresa: `empresa_id`; socio: `member_id`), no el texto.
  Si el texto cambia sin elegir de la lista, el vínculo queda vacío: no se deduce.
- **Solo una factura dice qué empresa pagó**: el cliente de una boleta es una persona y nunca es «empresa pagadora».
- **Antes de dar por terminado un cambio**, sigue el dato por todos los módulos que lo leen (Cobranzas, Comprobantes,
  correos, Bancos, página web, Empresas, Inicio) y revisa en los datos reales que no queden registros sin su llave.
  Los `migrate_*.py` de 2026-12-23 (`empresas_ruc`, `pagos_empresa`, `lineas_producto`, `medios_web`,
  `borradores_lineas`, `borradores_web`) son el modelo: completan solo por llave y cuentan lo que dejan.

### R17 — Guardar nunca borra lo que la persona no tocó

Pedido del usuario (2026-12-29: «ese error donde los cambios guardados se borran»). Abrir una ficha y guardarla sin
cambios no puede alterar nada, y guardar una cosa no puede pisar lo que otra sección actualizó mientras tanto:

- **Solo viaja lo que cambió:** `soloCambios(antes, ahora)` (`ipidet.js`), como en la ventana de Cobranzas y la ficha
  del socio. En el servidor: campo ausente = no se toca; "" = se vacía de verdad (`app._enviado`). Nunca `x or None`,
  que deja el valor anterior y dice «guardado».
- **Lista desplegable con un valor que ya no está en sus opciones:** se agrega ese valor como opción elegida, o se usa
  `input` + `datalist`. Si no, el navegador manda otra opción y lo borra (en Público pasaba con la profesión).
- **Un estado calculado** (cuotas, parciales, banco) vuelve en la respuesta y la pantalla lo toma (`ponerEstado`).
- **Reescribir una lista** (cuotas, líneas, inscritos) conserva el estado y las llaves de cada elemento. Una cuota o
  parcial que usan un comprobante, Bancos o un pago web no se elimina, y las demás no se renumeran
  (`db._usos_de_parte`): su número es su llave.
- **Un N.º de comprobante ligado por llave** se quita o cambia en Comprobantes, no escribiendo encima en Cobranzas.
- **Un servicio externo que no responde no es un dato vacío:** si Zoom no da el reporte, se conserva la asistencia.
- **Si no se pudo guardar, se dice.** Todo `fetch` de guardado avisa el error. Pruebas: `tests/test_guardar_no_borra.py`.

---

## 3. Archivos más frecuentemente modificados {#frecuentes}

El 90 % de las tareas toca estos archivos:

| Archivo | Qué contiene |
|---------|-------------|
| `webapp/app.py` | Todas las rutas FastAPI (~60 rutas) |
| `webapp/db.py` | Todas las queries MongoDB para la web (~2300 líneas) |
| `webapp/templates/_pago_modal.html` | La ventana de un pago: la misma en Cobranzas, Fraccionamientos, «Sin comprobante» y la ficha del socio (sección 20, «Un pago, un recorrido») |
| `webapp/templates/fraccionamientos.html` | Vista de fraccionamientos: creación, calendario, emitir comprobante |
| `webapp/templates/base.html` | Layout, menú, búsqueda global, diálogos, avisos, modal picker |
| `webapp/static/ipidet.css` / `ipidet.js` | Sistema de diseño y componentes compartidos (ver R11) |
| `webapp/templates/member.html` | Detalle de socio |

---

## 4. Mapa tarea → archivos a editar {#mapa}

| Tarea | Archivos a modificar (en orden) |
|-------|---------------------------------|
| Nuevo campo en `payments` | `webapp/db.py` (schema + update_payment) → `webapp/app.py` (`/api/billing/{id}/update`) → `recorrido.ficha` → `_pago_modal.html` |
| Nuevo campo en `members` | `webapp/db.py` → `webapp/app.py` → `member.html` + `members.html` |
| Nueva ruta web | `webapp/app.py` → `webapp/templates/<nuevo>.html` (extiende `base.html`) → su sección en `auth._PATH_MAP` (R15) |
| Nueva sección del panel | `auth.SECCIONES` + `_PATH_MAP` + menú de `base.html` (+ `ACCIONES` si tiene acciones delicadas) — ver R15 |
| Nueva colección MongoDB | `webapp/db.py` (agregar `_col` al inicio + funciones CRUD) → `webapp/app.py` (rutas) → template |
| Cambiar lógica de estado de pago | `webapp/db.py` (funciones `_sync_*`) — **no tocar desde templates** |
| Nuevo campo en comprobantes | `webapp/db.py` (create_comprobante, update_comprobante) → `comprobantes.html` → `base.html` (modal picker si aplica) |
| Cambiar filtros de cobranzas | `webapp/db.py` (get_payments_grouped) → `webapp/app.py` (ruta GET /billing) → `billing.html` |
| Nuevo período o producto WooCommerce | Solo datos: crear el producto en `/productos` con su ID de WC. **No requiere código** |
| Nuevo catálogo editable | `config/catalogos.py` (`CATALOGOS`) → se edita solo en `/configuracion` |
| Nueva integración WooCommerce | `webapp/portal_db.py` + `webapp/portal_router.py` → `webapp/app.py` (webhook route) |
| Registrar un pago desde otra pantalla | Enlace al constructor ya lleno: `por_facturar.enlace(clave, …)` (sección 20, «Un pago, un recorrido») |
| Nuevo fraccionamiento | `fraccionamiento.crear_plan` (`POST /api/fraccionamientos/{id}/plan`) → `_pago_modal.html` |

---

## 5. Arquitectura general {#arquitectura}

```
main.py              — Agente de email: loop principal, orquesta todo
platform_main.py     — Servidor web admin (uvicorn + FastAPI)
import_padron.py     — Importación Excel → MongoDB (one-shot, DESTRUCTIVO)
export_mongo.py      — Exporta colecciones a JSON
import_to_atlas.py   — Migración local → Atlas

config/
  settings.py        — Todas las variables de entorno centralizadas
  catalogos.py       — Períodos, catálogos editables y datos de la organización (ver R10)

gmail/
  client.py          — IMAP/SMTP de la cuenta del agente: lectura por UID, hilo por X-GM-THRID,
                       parseo (HTML→texto, adjuntos), detección de correos automáticos, respuestas encadenadas

workflows/
  event_manager.py   — Comandos de Telegram para crear/listar/cancelar eventos

knowledge_base/
  db.py              — Eventos desde Telegram (crea con webapp.db.create_evento) y offset del bot

telegram_bot/
  notifications.py   — Enviar un mensaje al admin y leer mensajes por polling (solo local)

webapp/
  app.py             — Rutas FastAPI (todas las páginas y APIs; ~170 rutas)
  db.py              — Consultas MongoDB para la web admin (~5000 líneas)
  auth.py            — Autenticación con bcrypt + sessions; colección users
  mailer.py          — Envío de emails via Brevo API + historial de envíos
  agente_correo.py   — Agente de correos: ciclo, envío, reenvío, reescritura y Telegram (sección 11)
  agente_ia.py       — Llamada a Claude con salida estructurada (análisis + borrador)
  agente_contexto.py — Lo que sabe el agente: eventos, comunicaciones, socio, hilo
  agente_db.py       — Colección `correos`, estado del agente y candado del ciclo
  portal_db.py       — Consultas para el portal de socios + lógica WooCommerce
  portal_router.py   — Handlers del portal: build_member_status, handle_wc_webhook
  scheduler.py       — Tareas periódicas (reminders, alertas, envíos programados)
  wc_client.py       — Cliente HTTP para la API REST de WooCommerce
  zoom_client.py     — Server-to-Server OAuth Zoom: listar webinars, sincronizar registrantes
  sunat_client.py    — Facturación electrónica SUNAT vía APISPERU (UBL 2.1)
  pdf_builder.py     — Generación de PDFs de comprobantes con fpdf2
  xml_parser.py      — Parseo de XMLs de comprobantes SUNAT (para importar pre-comprobantes)
  constancia.py      — Generación de constancias de membresía en PDF
  mongo_client.py    — Singleton del cliente MongoDB (importado por db.py y auth.py)
  templates/         — Ver sección 9

sync_redes.py        — Scrapper Playwright (usa Brave) para métricas de RRSS; corre localmente
                       vía Windows Task Scheduler (no en Render). Setup: python sync_redes.py --setup
migrate_fks.py       — Backfill de FKs en documentos históricos (idempotente)
telegram_main.py     — Punto de entrada del bot de Telegram (independiente)
launcher.py          — Lanzador de procesos
```

---

## 6. Stack tecnológico — Frontend {#frontend}

- **Tailwind CSS 3.4.17** — ya preparado en `static/tailwind.css` (`webapp/tailwind.py`, 2026-12-31): el navegador no lo fabrica en cada pantalla (0,3–0,5 s). **Si una plantilla usa una clase nueva, corre `python construir_css.py`** y sube el CSS; si se olvida, `_head.html` vuelve solo al compilador y `tests/test_tailwind.py` falla. Colores en `_head.html` (ver R11); un color armado se escribe `bg-{{ color }}-100`
- **Alpine.js 3.14.9** (CDN, versión fija) — reactividad declarativa en templates
- **IBM Plex Sans / Mono y Newsreader** (Google Fonts) — interfaz, códigos y títulos
- **Jinja2** — renderizado server-side (FastAPI)
- **FontAwesome 6** — íconos

### Patrones Alpine.js correctos

**Formularios con auto-submit:**
```html
<form x-ref="filterForm" method="get">
  <select @change="$refs.filterForm.submit()">...</select>
  <input @input="clearTimeout(t); t=setTimeout(()=>$refs.filterForm.submit(),450)">
</form>
```
Regla: selects usan `@change` directo; inputs de texto usan debounce de 450 ms.

**Re-focus tras recarga de página en inputs de búsqueda:**
```html
x-init="if ($el.value) { $el.focus(); $el.setSelectionRange($el.value.length, $el.value.length) }"
```

**Scope de x-data en tablas (ver también R2):**
```html
<!-- Cada pago tiene su propio tbody que envuelve los dos tr -->
<tbody x-data='billingRow({{ p | tojson_seguro }})'>
  <tr><!-- fila de datos --></tr>
  <tr x-show="editando"><!-- fila de edición --></tr>
</tbody>
```

### Bug conocido: Jinja2 + tojson + atributos HTML

Ver **Regla R1** en la sección de Reglas Críticas. Resumen:
- Strings simples → `data-campo="{{ valor }}"` + `$el.dataset.campo`
- Objetos/arrays → `data-edit='{{ obj | tojson }}'` + `JSON.parse($el.dataset.edit)`
- Argumentos de función → `x-data='fn({{ arg | tojson }})'`

### Modal global de comprobantes (`$store.picker`)

Registrado en `base.html` vía `alpine:init`. Permite buscar y seleccionar un comprobante de la BD para vincularlo a cualquier formulario.

```javascript
Alpine.store('picker', {
  open: false, formKey: '', busq: '', fecha: '', resultados: [], sel: null,
  abrir(formKey),   // abre el modal y guarda la clave del formulario destino
  cerrar(),
  buscar(),         // llama GET /api/comprobantes/search
  confirmar(),      // dispara CustomEvent 'comprobante-picked' en window
                    // detail: { formKey, c }
                    // c tiene: numero, tipo, fecha_emision, monto_total, empresa
})
```

Para vincular en un formulario:
```html
<!-- Botón de apertura -->
<button type="button" @click="$store.picker.abrir('billing-{{ p._id | string }}')">
  <i class="fa-solid fa-magnifying-glass"></i>
</button>

<!-- Listener en el elemento con estado Alpine -->
@comprobante-picked.window="
  if ($event.detail.formKey === 'billing-{{ p._id | string }}') {
    nc = $event.detail.c.numero;
    tipoComp = $event.detail.c.tipo;
    fechaComp = $event.detail.c.fecha_emision || '';
  }"
```

Ya integrado en: `_pago_modal.html` («Corregir datos a mano»).

---

## 7. Base de datos (MongoDB) {#mongodb}

Base: `ipidet_agent` — URI en `.env` como `MONGODB_URI`. En Atlas, el cliente usa `tlsCAFile=certifi.where()` (ver R6).

### 7.1 Colecciones — mapa completo

| Variable en código | Colección MongoDB | Módulo | Descripción |
|--------------------|------------------|--------|-------------|
| `members_col` | `members` | `webapp/db.py` | Padrón de socios |
| `payments_col` | `payments` | `webapp/db.py` | Pagos/cobranzas por período |
| `faqs_col` | `faqs` | `webapp/db.py` | Base de conocimiento del agente |
| `companies_col` | `companies` | `webapp/db.py` | Empresas empleadoras |
| `productos_col` | `productos` | `webapp/db.py` | Productos facturables (cuotas, eventos) |
| `comprobantes_col` | `comprobantes` | `webapp/db.py` | Comprobantes emitidos (boletas/facturas) |
| `comunicaciones_col` | `comunicaciones` | `webapp/db.py` | Historial de emails masivos |
| `eventos_col` | `eventos_ipidet` | `webapp/db.py`, `knowledge_base/db.py` | Eventos y capacitaciones (web, agente y Telegram usan esta misma colección) |
| `pendientes_col` | `pendientes` | `webapp/db.py` | Tareas internas del equipo admin |
| `config_col` | `config` | `config/catalogos.py` | Catálogos editables, organización y período de trabajo (ver R10) |
| `publico_col` | `publico` | `webapp/db.py` | CRM de prospectos/público general |
| `postulantes_col` | `postulantes` | `webapp/db.py` | Procesos de admisión: una postulación por proceso, FK `prospecto_id` → `publico` (ver sección 27) |
| `alianzas_col` | `alianzas` | `webapp/db.py` | Instituciones para posibles alianzas (ver sección 25) |
| `alianzas_corridas_col` | `alianzas_corridas` | `webapp/db.py` | Historial de importaciones de búsquedas de alianzas |
| `ponentes_col` | `ponentes` | `webapp/db.py` | Directorio de ponentes, internos y de otras instituciones (ver sección 26) |
| `ponentes_corridas_col` | `ponentes_corridas` | `webapp/db.py` | Historial de búsquedas de ponentes |
| `redes_cuentas_col` | `redes_cuentas` | `webapp/db.py` | Cuentas de redes sociales registradas |
| `redes_metricas_col` | `redes_metricas` | `webapp/db.py` | Métricas históricas de RRSS (seguidores, etc.) |
| `users_col` | `users` | `webapp/auth.py` | Usuarios de la plataforma web |
| `avisos_col` | `bancos_avisos` | `webapp/bancos_niubiz.py` | Depósitos de Niubiz: del reporte del portal (con cada venta) o del correo de abono (sección 31) |
| `ops_col` | `bancos_niubiz_ops` | `webapp/bancos_niubiz.py` | Cada operación del reporte «Mis depósitos — detalle» de Niubiz en Línea (ventas y cargos) |
| `ordenantes_col` | `bancos_ordenantes` | `webapp/bancos_ordenantes.py` | Quién hizo cada abono, de «Pagos recibidos» de Telecrédito (sección 31) |
| `depositos_col` | `ingresos_depositos` | `webapp/ingresos.py` | Depósitos de ingresos: N.º de operación del banco que junta comprobantes (sección 31) |
| `egresos_col` | `egresos` | `webapp/egresos.py` | Gastos de IPIDET: registro, aprobación del tesorero y pago (sección 30) |
| `proveedores_col` | `proveedores` | `webapp/egresos.py` | A quién paga IPIDET, con RUC y datos bancarios (no son las empresas empleadoras) |
| `fotos_col` | `members_fotos` | `webapp/fotos.py` | Foto de perfil de cada socio (bytes JPEG 512 px; `member_id` único) |
| `correos_col` | `correos` | `webapp/agente_db.py` | Cola del agente de correos: un documento por correo recibido (ver 7.13) |
| `_blocked` | `blocked_senders` | `webapp/agente_db.py` | Remitentes bloqueados desde la cola o con /bloquear en Telegram |
| `propuestas_col` | `faqs_propuestas` | `webapp/agente_aprendizaje.py` | FAQs nuevas, mejoras y «falta la respuesta» que propone el agente; el equipo aprueba o descarta en `/faqs` |
| `archivos_col` | `correos_archivos` | `webapp/agente_db.py` | Adjuntos e imágenes que el equipo agrega a una respuesta (bytes; `correo_id`, `tipo` adjunto\|imagen, `token`) |
| `cuentas_col` | `web_cuentas` | `webapp/sitio/cuentas.py` | Cuentas de la web, sin contraseña (sección 29) |
| `sesiones_col` · `codigos_col` · `limites_col` | `web_sesiones` · `web_codigos` · `web_limites` | `webapp/sitio/cuentas.py` | Sesión, código de ingreso y límites (se borran solos por TTL) |
| `ordenes_col` | `web_ordenes` | `webapp/sitio/ordenes.py` | Inscripciones, pagos de cuotas y pagos de empresas desde la web (sección 29) |
| `biblioteca_col` | `biblioteca` | `webapp/sitio/biblioteca.py` | Revistas, libros, artículos y documentos de la Biblioteca (sección 29) |
| `imagenes_col` | `web_imagenes` | `webapp/sitio/imagenes.py` | Imágenes públicas de la página web: flyers, portadas, fotos (JPEG, `huella` única) |
| `paginas_col` · `registros_col` | `web_registro_paginas` · `web_registros` | `webapp/sitio/registro.py` | Páginas de registro sencillo y quién se registró en cada una (sección 29) |
| `preguntas_col` | `asistente_preguntas` | `webapp/asistente.py` | Preguntas a la IA del Inicio, por usuario (sección 24) |
| `archivos_col` | `web_archivos` | `webapp/sitio/ordenes.py` | Constancias de pago subidas (privadas) |
| `bot_state` | `bot_state` | `knowledge_base/db.py` | Offset del bot de Telegram (solo polling local) |

### 7.2 Máquina de estados: `payments.estado`

```
generar_cobros_periodo() · create_member() · get_or_create_payment()
        │
        ▼
     "debe"  ───────────────────────────────────────────┐
        │                                               │
        │ update_payment(estado=...)  [manual]          │
        ▼                                               │
    "debe"    "pagado"    "exonerado"                   │
    "retirar"                                           │
        │                                               │
        │ add_cuota()                                   │
        ▼                                               │
  "fraccionamiento"  ←── _sync_estado_from_cuotas()    │
   (mientras haya cuotas; a "pagado" solo manual)       │
        │                                               │
        │ set_monto_total()                             │
        ▼                                               │
    "parcial"  ←── _sync_estado_from_parciales()       │
    "pagado"        (auto cuando monto_pagado≥total)   │
    "debe"          (auto cuando no hay parciales)      │
        │                                               │
        │ sync_comp_credito_to_payments()              │
        ▼                                               │
   "pagado" / "debe"   (la factura al crédito se cobró / aún no)┘
```

**Resumen de transiciones automáticas:**

| Función | Condición | Nuevo estado |
|---------|-----------|-------------|
| `_sync_estado_from_cuotas` | Hay cuotas (sin importar cuántas pagadas) | `"fraccionamiento"` |
| `_sync_estado_from_cuotas` | No hay cuotas | sin cambio |
| `_sync_estado_from_parciales` | No hay pagos_parciales | `"debe"` |
| `_sync_estado_from_parciales` | monto_pagado ≥ monto_total | `"pagado"` |
| `_sync_estado_from_parciales` | monto_pagado < monto_total | `"parcial"` |
| `sync_comp_credito_to_payments` | Factura al crédito cobrada (todas sus cuotas) | `"pagado"` en los pagos de sus líneas |
| `sync_comp_credito_to_payments` | Factura al crédito sin cobrar | `"debe"` (Cobranzas la muestra «a cargo de la empresa») |

**Las transiciones manuales** (vía `update_payment`) son las únicas que cambian entre: `"debe"`, `"pagado"`, `"exonerado"`, `"retirar"`.

**Seis estados, ni uno más** (decisión del usuario, 2026-12-10; «N/A» se retiró el 2026-12-24): pagado, debe, fraccionamiento, parcial, exonerado y retirar (`catalogos.ESTADOS_PAGO`). «N/A» solo servía para «aún no era socio ese año»: ahora es la **Primera cuota** del socio (`members.cuota_desde`, ver 7.3) y `update_payment` lo rechaza con esa explicación (`ESTADO_NO_APLICA_RETIRADO`). «Pendiente», «Por cobrar», «Revisar» y «En revisión» se eliminaron (`ESTADOS_PAGO_RETIRADOS`, `migrate_estados_pago.py`). `update_payment` rechaza un estado desconocido (y pasa un estado retirado a «debe»), así nada los vuelve a escribir. Los selectores de estado salen de `status_labels`: no escribas `<option>` de estados a mano. Lo que esos estados intentaban decir ahora se calcula de su fuente, siempre al día:

| Antes | Ahora | De dónde sale |
|---|---|---|
| «Por cobrar» (factura al crédito a una empresa) | «Debe» + **a cargo de la empresa** | `db.pagos_a_cargo_de_empresa()` / `a_cargo_de_empresa(pago)`: comprobantes al crédito sin cobrar, por FK (R8) |
| «En revisión» (pago informado por la web) | Reloj azul en Cobranzas | `sitio.ordenes.pagos_por_verificar()`: órdenes `en_revision` |
| «Pendiente» (recién generado) | «Debe» | — |

**Deuda a cargo de una empresa:** se le cobra a la empresa, no al socio. Por eso `variables_correo.saldo_de_pago` da 0 (los correos de deuda no lo incluyen y `sin_deuda` lo detecta), Comunicaciones y Marketing lo excluyen al filtrar por un estado con deuda, la página web no lo ofrece en Mi cuenta (`ordenes.cuotas_pendientes`), el portal de WordPress no muestra botón (`a_cargo_de_empresa` en member-status) y el agente lo explica (`a_cargo_de_su_empresa`). Cobranzas lo cuenta en «Con deuda» y tiene su filtro y contador «A cargo de empresas» (`estado=a_cargo_empresa`). Si un pago figura **pagado** pero su factura al crédito sigue por cobrar, Cobranzas lo marca en ámbar (`factura_credito_sin_cobrar`): una de las dos partes está mal. Toda pantalla nueva que avise o cobre una deuda al socio debe usar `saldo_de_pago` o `a_cargo_de_empresa`.

### 7.3 Colección `members`

```
member_id        string    "IPIDET-0294" — del campo "No. REGISTRO IPIDET" del Excel
apellidos        string    siempre en MAYÚSCULAS
nombres          string    en Title Case
titulo           string    normalizado: "Contador" | "Abogado" | "Economista" | etc.
centro_trabajo   string
celular          string
celular_malo     {fecha, usuario}   el equipo marcó que ese número no sirve (ficha → Sus datos; `db.marcar_celular`). No borra
                           el número. Se quita sola al cambiarlo (`update_member`). Sin WhatsApp ni directorio con ella, y la página
                           web le pide uno nuevo. Filtros del padrón: `tiene_celular` = si | no_sirve | sin_valido | no.
ubicacion        string    dónde vive HOY: departamento del Perú con su nombre oficial (`db.DEPARTAMENTOS_PERU`: "Lima",
                           "La Libertad", "Junín"…) o, si vive fuera, el país. Se elige de una lista (`_ubicacion_campo.html`:
                           departamento o «Vive en el extranjero» + país), nunca texto libre (`db.normalizar_ubicacion`
                           rechaza una ciudad como «Trujillo»). De Público solo pasa la ciudad si es un departamento
                           (`departamento_de`). **Cambiarla no cambia la categoría ni la cuota.**
tipo_socio       string    categoría: "ordinario" (cuota de Lima, S/ 780) | "filial" (cuota de provincia, S/ 350). Los demás
                           tipos del catálogo casi no existen (usuario, 2026-12-22). **Regla del usuario (2026-12-24): si
                           su cuota anual es la de S/ 350 es filial; si no, ordinario** (`CATEGORIA_CUOTA` / `CUOTA_CATEGORIA`;
                           `migrate_categoria_por_cuota.py` la guardó por el producto de sus pagos).
                           **Se fija al inscribirse y no cambia si se muda** (decisión del usuario, 2026-12-24; antes se tomó
                           por error la ubicación como regla y se deshizo): al inscribirse sale de dónde vive entonces
                           (`categoria_al_inscribirse`: Lima, Callao o extranjero = ordinario, otro departamento = filial; `DEPARTAMENTOS_LIMA`), del alta
                           de un postulante sale de su sede (lima | provincia) y en «Nuevo socio» es obligatoria
                           (`create_member(categoria=)`). **De ella sale la cuota** (`tipo_cuota_de_socio`, usado por
                           `create_member`, `generar_cobros_periodo` y `get_or_create_payment`).
                           **Se cambia solo con una decisión explícita**: botón de la categoría en la cabecera de la ficha →
                           `POST /members/{id}/categoria` → `db.cambiar_categoria(categoria, motivo, desde)`, que guarda
                           `categoria_historial` [{de, a, motivo, desde, usuario, fecha}], deja un comentario y pasa a la
                           cuota de la nueva categoría las cuotas de ese año en adelante sin dinero ni documento
                           (`motivo_no_ajustar_cuota`: pagado, cuotas, parciales, comprobante o borrador, descuento, acuerdo,
                           factura al crédito o pago web por verificar no se tocan; se avisan). «Editar» de la ficha ya no
                           edita la categoría (antes ponía «ordinario» por defecto al guardar: así se llenaron unas 30 fichas,
                           que hay que confirmar con el consolidado) y `update_member_tipo_socio` solo pone la de inscripción
                           si la ficha no tiene una.
                           **Sin categoría guardada** (casi todas, hasta el consolidado del usuario): la cuota de cada año es
                           la de su último año cobrado (`_ultimas_cuotas`); si no tiene ninguno, la de su ubicación. La ficha
                           lo muestra («Filial (por su último cobro)»). Una solicitud de pago web con el monto anterior se
                           cierra (`ordenes.cerrar_cuotas_ya_pagadas`).
dni              string | null
wp_user_id       int | null   ID del usuario en WordPress/WooCommerce
fecha_ingreso    datetime | null   en el alta de un postulante sale de su convocatoria (o la elegida en su ficha); sin ella
                                   no se da de alta
cuota_desde      string    **Primera cuota**: el primer año que paga (2026-12-24, reemplaza al estado «N/A»). Antes de ese
                           año no existe cobro: `generar_cobros_periodo` lo salta, `get_or_create_payment` lo rechaza
                           (ValueError) y Cobranzas muestra «Aún no era socio» (no cuenta como «sin registro»). Quien ingresa
                           en la Asamblea de fin de año paga desde el siguiente: en el alta de un postulante sale del
                           `periodo_cuota` de su convocatoria; en «Nuevo socio» se elige (por defecto el año de trabajo) y
                           `create_member` crea un cobro por año desde ella. Se edita en la ficha («Editar»); al ponerla,
                           `aplicar_primera_cuota` borra los cobros anteriores sin dinero ni documento (copia en
                           `payments_eliminados`) y avisa los demás. Vacío = desde antes de la plataforma (sin límite).
                           `migrate_primera_cuota.py` pasó los «N/A» a esto. Salud lista los cobros anteriores a la primera
                           cuota y los que no cuadran con la fecha de ingreso.
fecha_nacimiento datetime | null
estado           string    "activo" | "retirar" (= retirado del padrón, `catalogos.ESTADOS_SOCIO`; filtro `| estado_socio`). Lo
                           cambia solo `webapp/bajas.py` (ver «Bajas»)
baja             {fecha, motivo, nota, sustento, deuda: cerrar|mantener|"", debia, periodos_debia[], pagos_cerrados[{payment_id,
                 periodo, estado, saldo}], publico[], usuario, registrada_el}   solo mientras está retirado
bajas_anteriores [{…baja, reingreso: {fecha, desde, deuda, nota, usuario}}]
emails           [{
                   email:     string,
                   estado:    "habilitado" | "inhabilitado" | "rebotado",
                   principal: bool
                 }]
notas            string    comentarios del Excel unidos con " | "
comentarios      [{
                   _id:   ObjectId,
                   texto: string,
                   fecha: "YYYY-MM-DD HH:MM"
                 }]
linkedin         string    opcional; URL normalizada por db.normalizar_linkedin
foto_at          int       si tiene foto de perfil (marca para refrescar la caché); foto_origen panel|web|linkedin
created_at       datetime
```

### Bajas (`webapp/bajas.py`, pedido del usuario, 2026-12-30)

«Tiene que ser retirado del padrón. No es más un asociado. Pierde todos los beneficios además.»
- **Un solo camino:** ficha → «⋯» → «Dar de baja», o varios desde Socios → Retirados → «Asociados con deuda». Nunca escribir
  `members.estado` en otro lugar (se quitó de «Editar» y de Cobranzas). Motivos: catálogo `motivos_baja`.
- **Solo es asociado quien está `activo`.** `get_members` (padrón, su Excel y `/api/members`) trae solo activos; `estado=todos`
  es para facturar lo que un retirado quedó debiendo. Toda consulta nueva que decida un beneficio, un envío o una lista de
  asociados filtra por `estado: "activo"`. Los registros de dinero (Cobranzas, Comprobantes, Bancos) sí lo conservan.
- **Deuda: la decide la persona, sin valor por defecto.** `cerrar` pasa sus pagos a «retirar» por `update_payment` (R3);
  `mantener` los deja en deuda. Los de años posteriores se cierran siempre, y `fuera_del_padron` impide crear otros.
- **Impiden la baja:** cargo vigente en el consejo y pago web por verificar. Se avisa: factura a cargo de su empresa, cuota
  adelantada, evento próximo y cuenta del panel.
- En Público deja de ser socio y queda con `sin_avisos`; los envíos programados ya preparados lo saltan (`retirados_de`).
- Un retirado no postula de nuevo: se reincorpora con su mismo N.º. Nada de esto envía correos. Pruebas: `tests/test_bajas.py`.

### Asistente de un socio (`webapp/asistentes.py`, pedido del usuario, 2026-12-30)

`members.asistente` {nombre, email, copia, acceso, origen: panel|web, usuario, desde, rebotado?}: una por socio; una persona puede
asistir a varios. Se indica en la ficha (tarjeta «Asistente», `POST /members/{id}/asistente`; sin datos = quitar) o la indica el
socio en Mi cuenta → Mis datos. **Nunca va en `members.emails`:** la página web la tomaría por el socio.
- **Copia:** la pone `mailer.send_email` / `send_bulk` en un solo lugar; un envío nuevo no hace nada. `copia_asistente=False` solo
  en pruebas y en las ventanas de comprobantes (ahí va en `cc_sugeridos`, a la vista). **Un código de ingreso nunca lleva copia**
  (`avisos.correo` con `destacado`). En la cola queda en `respuesta_cc`. Correo en dos fichas activas = no se copia.
- **Acceso** (`sitio/asistente.py`, `/web/asistente/{member_id}`): entra con su propio correo. `en_nombre_de` arma la persona del
  socio para cuotas, inscripciones, comprobantes y constancia; la solicitud queda a nombre del socio con `gestor` = ella. Se
  revisa en cada visita: al quitarla lo pierde. No fracciona, no firma, no cambia datos ni recibe beneficios de socio.
- La cola la reconoce (`correos.asistente_de`), no la pasa a Público ni a Postulantes y nunca le da datos de la cuenta.
- La baja la quita (copia en `baja.asistente`). No confundir con `webapp/asistente.py` (la IA del Inicio).
  Pruebas: `tests/test_asistente_socio.py`.

### 7.4 Colección `payments`

Un documento por socio por período.

```
member_id               string    FK → members.member_id
periodo                 string    "2025" | "2026"
producto_id             string | null    FK → productos._id  (cuota_anual o cuota_provincia del período; asignado por generar_cobros_periodo y backfill migrate_fks.py)
estado                  string    ver sección 7.2 para estados válidos y transiciones
empresa_pagadora        string | null    "EY" | "BDO" | "PWC" | "KPMG" | "PPU"
empresa_id              string | null    FK → companies._id  (auto-resuelto al setear empresa_pagadora)
pagado_por              string | null    texto libre o "WC#<order_id>" si vino de WooCommerce
fecha_pago              string | null    "YYYY-MM-DD"
medio_pago              string | null    catálogo `medios_pago` en /configuracion
banco_origen            string | null    catálogo `bancos` en /configuracion
num_comprobante         string | null    número del comprobante (texto display)
comprobante_id          string | null    FK → comprobantes._id  (ver R7)
tipo_comprobante        string | null    "boleta" | "factura" | "recibo"
fecha_emision_comprobante string | null  "YYYY-MM-DD"
link_constancia         string | null    URL al correo o documento de constancia del pago
comprobante_emitido     bool | null      si IPIDET ya emitió el comprobante al socio
monto_objetivo          float | null     monto esperado del fraccionamiento total
descuento               {monto, motivo, nota, usuario, fecha, origen: manual|comprobante, comprobante_id, numero,
                         confirmado}   lo que se cobra de menos sobre el precio del producto (ver «Descuentos»)
descuento_descartado    string           comprobante_id cuyo descuento el equipo quitó (no se vuelve a detectar)
raw_original            string           valor original del Excel (solo importación)

# Solo si estado == "fraccionamiento"
cuotas             [{
                     numero:           int       (auto-incremental dentro del pago)
                     monto:            float
                     fecha_venc:       string | null   "YYYY-MM-DD"
                     fecha_pago:       string | null   "YYYY-MM-DD"
                     estado:           "pendiente" | "pagado"
                     medio_pago:       string | null
                     num_comprobante:  string | null
                     comprobante_id:   string | null   FK → comprobantes._id
                     tipo_comprobante: string | null
                     link_constancia:  string | null
                     producto_nombre:  string | null   nombre del producto asociado
                   }]

# Solo si estado == "parcial"
monto_total        float | null      deuda total declarada manualmente
pagos_parciales    [{
                     numero:           int       (auto-incremental)
                     monto:            float
                     fecha_pago:       string | null
                     medio_pago:       string | null
                     num_comprobante:  string | null
                     comprobante_id:   string | null   FK → comprobantes._id
                     tipo_comprobante: string | null
                     link_constancia:  string | null
                   }]
```

**Descuentos** (decisión del usuario, 2026-12-06): un socio puede pagar menos que el precio del producto (780 → 700). El descuento es un dato del pago, nunca cambia su estado (R3):
- Se registra o confirma en Cobranzas (modal del pago → «Descuento»: monto, motivo del catálogo `motivos_descuento`, nota; `POST /api/billing/{id}/descuento`, permiso `billing`) con `db.set_descuento_pago` / `quitar_descuento_pago`.
- Lo que vale el pago es `db.monto_a_cobrar` (= `monto_total` si es parcial, si no precio − descuento); `variables_correo.saldo_de_pago` lo usa, así que la deuda de los correos y el pago en la página web ya cobran con descuento.
- Al sincronizar un comprobante (`sync_comprobante_to_payments`, solo por FK), si sus líneas cobran por un pago principal menos que el precio, `_detectar_descuento` lo deja con `origen: "comprobante"` y `confirmado: false` («por confirmar», ícono ámbar en Cobranzas). Nunca pisa uno puesto a mano; si se anula el comprobante (`_desvincular_pagos`) se va con él. El constructor de comprobantes propone el precio con el descuento del pago (`GET /api/facturacion/precio-socio`) y manda `descuento_motivo` por línea, que lo deja confirmado.
- A SUNAT y al PDF va el precio final de la línea (sin desglose del descuento).

**Campos calculados** (no en BD, añadidos al leer en `webapp/db.py`):
- `cuotas_total` / `cuotas_pagadas` — conteo de cuotas
- `monto_pagado` — suma de pagos_parciales[].monto
- `monto_pendiente` — max(0, monto_total - monto_pagado)
- `nombre_completo` — join de apellidos + nombres del miembro
- `email_principal` — primer email habilitado del miembro

### 7.5 Colección `comprobantes`

Comprobantes de pago emitidos por IPIDET (boletas/facturas) — documentos tributarios entregados al socio o empresa.
`payments.comprobante_id` apunta al `_id` de esta colección (FK directa). `payments.num_comprobante` mantiene el número como texto para display. El modal `$store.picker` busca en esta colección. → ver también sección 6 (modal picker).

```
numero           string    "B001-000123" — número del comprobante
tipo             string    "boleta" | "factura" | "recibo" | "nota_credito" (ver «Notas de crédito» en sección 19)
fecha_emision    string    "YYYY-MM-DD" — fecha del documento tributario
fecha_pago       string    "YYYY-MM-DD" — fecha en que se recibió el pago (puede diferir de fecha_emision)
fecha_carga      string    "YYYY-MM-DD" — fecha en que se registró en la plataforma
monto_total      float
producto_nombre  string    nombre del producto/servicio facturado (denormalizado)
concepto         string    descripción libre
empresa          string    razón social si es a empresa; vacío si es persona natural
empresa_id       string | null    FK → companies._id  (auto-resuelto al crear/editar)
ruc_empresa      string    RUC de la empresa (denormalizado desde companies)
socios           [string]  lista de member_id (denormalizado desde items)
items            [{        líneas de detalle del comprobante
                   member_id:    string | null   FK → members.member_id
                   producto_nombre: string
                   monto:        float
                   payment_id:   string | null   FK → payments._id  (ver R7)
                   tipo_pago:    string | null   "principal" | "cuota" | "parcial"
                   cuota_numero: int | null      número de cuota si tipo_pago == "cuota"
                   codigo_sunat: string | null   código SUNAT del producto
                   tipo_afectacion: "10" | "20" | "30" | ""   catálogo 07; sin la clave = anterior al IGV (exonerado)
                   tasa_igv:     float           solo si está gravada; congelada al crear la línea
                   tipo_producto: string         foto del tipo (decide si puede saldar una cuota)
                   nc_id:        string | null   nota de crédito que ya decidió el pago de esta línea:
                                                 la sincronización la salta (también al arrancar)
                 }]
tributos            {gravadas, exoneradas, inafectas, igv, valor_venta, total, tasa}   foto oficial al emitir
                              o importar el XML (y en toda nota de crédito); si existe y cuadra, manda
notas_credito       [{id, numero, monto, fecha, motivo_codigo}]   notas vigentes que lo modifican
monto_acreditado    float     suma de esas notas;  anulado_por_nc bool  si cubren todo el monto
estado              string    "emitido" | "anulado" | "pre_registrado"
                              "pre_registrado" = borrador: sin número, se completa al importar el XML (SOL) o al emitir
origen_emision      string    "plataforma" | "sol" | "" (ver «Dos caminos» en la sección 19)
sunat_estado        string    "enviando" | "emitido" | "error" | "por_verificar" | "anulado_sunat"
sunat_verificacion  {fecha, usuario, existe, aceptado, cdr_code, mensaje}   última consulta a SUNAT
sunat_baja          {ticket, correlativo, fecha_comunicacion, motivo, efecto, estado: en_proceso|aceptada|rechazada, ...}
anulacion           {motivo, efecto, usuario, nota, fecha}   por qué y cómo se anuló en la plataforma
destinatario_id     string    member_id del receptor (solo boleta, para pre-registro con DNI)
destinatario_nombre string    nombre del receptor persona natural
destinatario_dni    string    DNI del receptor (para matching XML → pre-comprobante)
created_at          datetime
```

**Comportamiento de sync (`sync_comprobante_to_payments`):**
- **Fast path**: si `items[].payment_id` + `items[].tipo_pago` están presentes → FK directa, O(1). Único camino correcto para documentos nuevos.
- **Slow path** (legacy para `migrate_fks.py`): si faltan → inferencia por `codigo_sunat` / `producto_nombre` → producto → período → payment.
- Propaga `fecha_pago` del comprobante al campo `fecha_pago` del payment vinculado. Si `fecha_pago` está vacío, usa `fecha_emision` como fallback.
- **Algo ya pagado también toma los datos del comprobante** (2026-12-28): fecha y método si le faltan; si ya los tiene, solo cambian cuando el equipo los corrige en el comprobante (`corregido`), así no se pisa lo arreglado en Cobranzas. Editar un borrador no marca pagos y editar una factura al crédito sin cobrar los deja en «debe».
- Se llama automáticamente al crear (`/comprobantes/add`, `/comprobantes/import-xml`) y al editar (`/comprobantes/{id}/update`).
- **No hay botón "Sincronizar" en la UI** — el sync es siempre automático.
- Al arrancar, la web resincroniza todos los comprobantes ligados (`backfill_resync_comprobantes_with_payment_id`) **una sola vez por versión de la lógica** (`db.VERSION_SYNC_COMPROBANTES`, marca en `config.backfill:resync_comprobantes`; 2026-12-22, antes era diario: tardaba ~50 s y deshacía en silencio correcciones de Cobranzas). **Si cambias `sync_comprobante_to_payments`, cambia esa versión** para que lo anterior se resincronice una vez, salvo que baste un `migrate_*.py` acotado (2026-12-28: resincronizar todo volvería a ligar pagos a comprobantes ya sustituidos). Una línea con `nc_id` se salta siempre, y una nota de crédito nunca sincroniza.

### 7.6 Colección `companies`

```
nombre       string    nombre comercial (ej. "EY", "KPMG")
ruc          string
razon_social string
tipo         string    "auditora" | "banco" | "estudio" | "empresa" | "otro"
activo       bool
direccion    string    dirección fiscal (la trae el comprobante o la página web)
por_revisar  bool      se registró sola con el RUC de un comprobante; pasa a False al guardarla en Empresas
origen       string    "comprobante" si se creó así
created_at   datetime
```

**El RUC es el DNI de la empresa** (decisión del usuario, 2026-12-23): índice único (`ruc`, si no está vacío). Un comprobante se vincula a su empresa **solo por RUC** (`db.empresa_por_ruc`, `_empresa_del_comprobante`, usados por `create_comprobante` y `update_comprobante`); si el RUC es válido (`db.ruc_valido`, dígito verificador; la web usa la misma regla) y no está en Empresas, se crea con la razón social y la dirección, «Por revisar». Sin RUC válido (boletas con DNI, recibos, antiguos) solo se vincula si se eligió la empresa de la lista (`empresa_id`); nunca por el nombre. El constructor manda `empresa_ruc` también al editar (no cambia lo que ya está en SUNAT). `migrate_empresas_ruc.py` vinculó lo anterior.

### 7.7 Colección `facturas_credito` (retirada)

Era el sistema antiguo «Crédito empresa»: una ficha aparte con el número escrito a mano y los socios + período en
texto. Se retiró el 2026-12-22: **una factura al crédito es un comprobante con forma de pago crédito** (`cuotas_credito`,
sección 19 y R14), emitido por la plataforma o importado del XML de SOL. La colección conserva solo sus fichas
antiguas (ya importadas como comprobantes con su cobro); ningún código la lee, salvo
`socios_unir` al unir fichas duplicadas. No vuelvas a crear otra colección para facturas al crédito.

### 7.8 Colección `productos`

```
nombre          string
tipo            string    "cuota_anual" | "cuota_provincia" | "evento" | "fraccionamiento" | "otro"
precio          float | null
periodo         string    "2026" | "2025" | "" (si aplica a todos)
descripcion     string
activo          bool
wc_product_id   int | null    ID del producto en WooCommerce
created_at      datetime
```

No hay seeds al arrancar: los productos se administran en `/productos`. `wc_product_id` es la única correspondencia con WooCommerce — un producto con `periodo` vacío es genérico (se aplica al período pendiente más antiguo del socio). Los genéricos van con `activo: false`: quedan fuera de los selectores de facturación y del portal, pero el webhook los reconoce.

### 7.9 Colección `eventos_ipidet`

```
titulo       string
descripcion  string
fecha        string    "YYYY-MM-DD"
hora         string    "HH:MM"
lugar        string
cupo_max     int | null
estado       string    "activo" | "cancelado"
inscritos    [{
               member_id: string,
               nombre:    string,
               asistio:   bool | null
             }]
created_at   datetime

# Agente de correos (sección «Respuestas del agente» en /eventos/{id})
usar_en_agente  bool      False = el agente no conoce el evento; True = fuente autorizada
agente_faqs     [{pregunta, respuesta}]   preguntas propias del evento
agente_info     string    información adicional para responder consultas
```

Otros campos editables en la ficha: `modalidad`, `precio`, `fecha_limite_inscripcion`, `link_registro`, `link_zoom`, `link_grabacion`, `expositores[]`, `checklist`, `email_asunto`, `email_cuerpo`, `flyer_url`.

### 7.10 Colección `pendientes`

```
titulo           string
descripcion      string
prioridad        string    "alta" | "media" | "baja"
estado           string    "pendiente" | "en_progreso" | "resuelto"
member_id        string | null
nombre_miembro   string | null
created_at       datetime
updated_at       datetime
resuelto_at      datetime | null
```

### 7.11 Colección `users`

```
email           string    (unique, lowercase)
password_hash   string    bcrypt
role            string    "admin" | "viewer"
permisos        [string]  secciones habilitadas (ver sección 14)
active          bool
created_at      datetime
```

### 7.12 Colección `faqs`

```
question    string
answer      string    admite datos vivos: {cuota_lima}, {url_cuenta}… (agente_saber.MARCADORES); sin valor → [COMPLETAR], no se envía
category    string
active      bool      false = soft delete (preserva historial de aprendizaje)
autorizada  bool      True = el agente puede enviar sin revisión respuestas basadas en ella (ver R12)
times_used  int       veces que se envió una respuesta basada en ella; last_used datetime
created_at, updated_at  datetime
```

### 7.13 Colección `correos` (agente de correos)

Un documento por correo recibido. Estados y categorías en `catalogos.ESTADOS_CORREO` / `CATEGORIAS_CORREO`. Configuración en `config.agente_correo_config`; último UID leído y candado en `config.agente_correo_estado`.

```
clave              string    «mid:<Message-ID>» (único: evita procesar dos veces, aunque llegue a las dos cuentas)
cuenta             string    buzón al que llegó (gm_msgid, gm_thrid y uid son de ese buzón)
cuenta_respuesta   string    desde qué cuenta se responde; cuenta_respuesta_manual bool si la cambió el equipo
gm_msgid, gm_thrid string    IDs estables de Gmail del mensaje y del hilo
uid                int       UID IMAP en el INBOX al llegar
message_id, references       cabeceras para encadenar la respuesta
de, de_nombre, de_email, reply_to, para[], cc[], asunto, fecha
cuerpo             string    texto (HTML convertido), máx. 20 000 caracteres. En los «ignorado» de más de 7 días
                             se borró para ahorrar espacio (texto_borrado: true; 2026-11-29)
adjuntos           [{n, nombre, tipo, tamano}]   el archivo se relee de Gmail al abrirlo
estado             string    procesando | pendiente | enviando | enviado | enviado_auto |
                             respondido_gmail | reenviado | descartado | ignorado | error
categoria, prioridad, prioridad_orden, accion, requiere_respuesta,
puede_enviarse_sin_revision, confianza, resumen, motivo, datos_faltantes[]
respuesta_borrador string    borrador vigente (editable)
borrador_original  string    lo que propuso el agente (para medir cuánto edita el equipo)
respuesta_enviada  string    lo que salió; editado_por_equipo bool
respuesta_origen   string    «gmail» si el equipo contestó en Gmail: texto recuperado sin cita ni firma (respuesta_buscada bool)
aprendido_at       datetime  ya se leyó para proponer FAQs;  tramites_propios bool  usó trámites de quien escribe
respuesta_cc, respuesta_cco [string]  copias del borrador (se guardan al escribir; las usa también Telegram)
enviado_cc, enviado_cco     [string]  copias con que salió; adjuntos_enviados [{nombre, tipo, tamano, url}]
envio_auto_bloqueado_por [string]  motivos por los que no salió solo
member_id | posible_member_id | prospecto_id | evento_id   vínculos con la plataforma
contacto           {nombre, apellido, celular, empresa, cargo, profesion, ciudad}   lo que el remitente dice de sí
                   en el correo o su firma (lo extrae el agente); prellena «Agregar a Público»
hilo_previo        [{de, fecha, texto}]
uso                {entrada, salida, cache_lectura, cache_escritura, costo_usd, modelo}
canal_envio        "gmail" | "brevo";  enviado_desde, enviado_por, enviado_at, reenviado_a
filtrado_sin_ia    bool      descartado por reglas, sin llamar a la API
chat               [{rol: equipo|agente, texto, usuario, fecha}]   conversación con el agente sobre el borrador
datos_completados  [{dato, respuesta}]   lo que el equipo completó en los [COMPLETAR]
faq_sugerida       {estado: propuesta|guardada|no_aplica (antiguos: pendiente|descartada), propuesta_id, pregunta, respuesta, categoria,
                    faq_id, faq_pregunta_actual, faq_autorizada, motivo}
intentos, error, telegram_msg_id, historial [{fecha, accion, usuario, detalle}]
```

---

## 8. Variables de entorno (.env) {#env}

```
# Claude / IA
ANTHROPIC_API_KEY           — API de Claude

# Telegram
TELEGRAM_BOT_TOKEN          — Token del bot admin
TELEGRAM_CHAT_ID            — ID del chat del administrador

# MongoDB
MONGODB_URI                 — URI completa (default: mongodb://localhost:27017)
DB_NAME                     — Nombre de la base (default: ipidet_agent)

# Gmail
GMAIL_ADDRESS               — Cuenta principal del agente de correos (ipidet@ipidet.org)
GMAIL_APP_PASSWORD          — App password (no la contraseña normal)
GMAIL_ADDRESS_2             — Segunda cuenta: administración (temas delicados)
GMAIL_APP_PASSWORD_2        — Su app password

# Comportamiento del agente
ADMIN_FORWARD_EMAIL         — administracion@ipidet.org
AUTO_APPROVE_CONFIDENCE     — 0.88 (umbral para aprobar automáticamente)

# Auth web
ADMIN_EMAIL                 — Email del admin inicial (seeded al startup)
ADMIN_PASSWORD              — Contraseña del admin inicial
SESSION_SECRET              — Secret para firmar cookies de sesión

# Brevo (email marketing)
BREVO_API_KEY               — HTTP API key de Brevo (canal principal en producción; ver R9)
BREVO_SMTP_USER             — Login SMTP de Brevo (fallback local, no configurado en Render)
BREVO_SMTP_PASS             — Password SMTP de Brevo (fallback local)
BREVO_WEBHOOK_TOKEN         — Token para verificar webhooks de rebotes
BREVO_FROM_EMAIL            — Remitente (default: administracion@ipidet.org)
BREVO_FROM_NAME             — Nombre del remitente (default: IPIDET)

# Portal de socios (WordPress ↔ FastAPI)
PORTAL_SECRET               — secret Bearer para autenticar llamadas WP→FastAPI
WC_WEBHOOK_SECRET           — secret HMAC-SHA256 del webhook WooCommerce (distinto de PORTAL_SECRET)
PORTAL_API_BASE             — URL pública de FastAPI (para pruebas locales)
WC_API_KEY                  — Consumer key WooCommerce REST API
WC_API_SECRET               — Consumer secret WooCommerce REST API
WC_STORE_URL                — URL de WordPress (default: https://archivo.ipidet.org desde el 2026-12-27; ipidet.org ya es la página propia)

# SUNAT / APISPERU — facturación electrónica (UBL 2.1)
APISPERU_TOKEN              — Bearer token company-level (no expira)
APISPERU_DNIRUC_TOKEN       — Token de la consulta de RUC y DNI (otro servicio de APISPERU; sin él se escribe a mano)
IPIDET_RUC                  — RUC de IPIDET (11 dígitos)
IPIDET_RAZON_SOCIAL         — Razón social legal
IPIDET_NOMBRE_COMERCIAL     — Nombre comercial
IPIDET_DIRECCION            — Dirección fiscal
IPIDET_UBIGUEO              — Código ubigeo (default: 150101 Lima Centro)
SUNAT_ENVIRONMENT           — "beta" | "produccion"

# Niubiz: pago con tarjeta en la página web (mismo comercio que WordPress). Sin las tres primeras no aparece.
NIUBIZ_MERCHANT_ID          — Código de comercio en soles
NIUBIZ_USUARIO              — Usuario de la API de Niubiz
NIUBIZ_CLAVE                — Contraseña de la API de Niubiz
NIUBIZ_AMBIENTE             — "sandbox" (pruebas, por defecto) | "desarrollo" | "produccion"

# Google Drive: documentos de egresos (python conectar_drive.py; permiso drive.file)
GOOGLE_DRIVE_CLIENT_ID      — ID de cliente OAuth (app de escritorio)
GOOGLE_DRIVE_CLIENT_SECRET  — Su secreto
GOOGLE_DRIVE_REFRESH_TOKEN  — Permiso de la cuenta cuyo Drive se usa (recomendado: administracion@)

# Render: métricas del hosting en Salud (solo lectura; opcional)
RENDER_API_KEY              — Clave de la API de Render (Account Settings → API Keys)

# Zoom Server-to-Server OAuth (webinars)
ZOOM_ACCOUNT_ID             — Account ID de la app Zoom
ZOOM_CLIENT_ID              — Client ID de la app Zoom
ZOOM_CLIENT_SECRET          — Client Secret de la app Zoom
```

---

## 9. Web admin — templates y rutas {#webapp}

### Templates activos

| Template | Ruta principal | Descripción |
|----------|---------------|-------------|
| `base.html` | — | Layout base: menú, barra superior, búsqueda global (Ctrl+K), diálogos, avisos, modal picker |
| `_head.html` | — | Fuentes, Tailwind y estilos; lo incluyen `base.html` y `login.html` |
| `_tabs_cobranzas.html` · `_que_toca_hoy.html` · `_pago_modal.html` | — | Pestañas, «Qué toca hoy» (se pide aparte a `/api/cobranza/hoy`) y ventana del pago, compartidas (sección 20) |
| `dashboard.html` | `/` | Inicio para la dirección (`webapp/inicio.py`, caché de 2 min que se refresca en segundo plano): caja en el banco y meses de egresos que cubre, cobranza del período (vs. el cierre del anterior), por cobrar, socios; **ingresos y egresos por mes y «En qué se fue el dinero» salen solo de los estados de cuenta de Bancos** (abonos y cargos; cada cargo repartido por la categoría de los egresos con que se concilió, o «Por conciliar»; decisión del usuario, 2026-12-22); cobranza y fraccionamientos; Público interesado (no socios, por canal y formularios), la última convocatoria (embudo con entrevistados: requisito «entrevista» marcado), eventos y socios; próximas fechas. Sin lista de pendientes, calidad de datos ni agente (pedido del usuario). Cada bloque con `ve('seccion')` **Selector de año** (pedido del usuario, 2027-01-01; `/?anio=`): caja, cobranza, dinero, fraccionamientos, admisión, eventos e incorporaciones son del año elegido; Público, socios activos y próximas fechas, de hoy. Si a la mayoría aún no se le crea la cuota del año, lo dice (`sin_cobro`) |
| `members.html` | `/members` | Padrón paginado. Cada columna filtra **lo que muestra** y todas se combinan (`db._FILTRO_CORREO` para el correo principal, `_FILTRO_CORREO_ALT` para los alternos; `sin_valido` = ningún correo funciona); los filtros puestos se ven arriba y se quitan uno por uno. Un filtro nuevo entra a `puestos` y usa el macro `menu`. Pruebas: `tests/test_padron_filtros.py` |
| `members_graficos.html` | `/members?vista=graficos` | Estadísticas del padrón (`webapp/estadisticas_socios.py`, caché 2 min): año de ingreso (barras) y crecimiento acumulado, antigüedad, edad, profesión, centros de trabajo, dónde ejercen, cuotas por estado, cumpleaños del mes y qué tan completo está el padrón |
| `member.html` | `/members/{id}` | Ficha del socio (rediseño, 2026-12-30): qué le falta, cuatro tarjetas (cuotas, página web, eventos, último correo) y pestañas que van en la dirección (`#eventos`): Pagos, Eventos (`db.eventos_de_socio`, por `member_id`), Correos (enviados y recibidos, `app._contactos_de_socio`; cada parte solo con su sección: Comunicaciones o Cola), Página web y Comentarios. A la derecha, sus correos y sus datos. Las lecturas van en paralelo (`app._a_la_vez`): un bloque nuevo entra ahí. Cada período se despliega con el pago y sus comprobantes (`db.detalle_comprobantes_de_pagos`, solo por FK) |
| `billing.html` | `/billing` | Cobranzas: una fila por socio (tarjetas en el celular); cada año abre la ventana del pago |
| `fraccionamientos.html` | `/fraccionamientos` | Quién paga en cuotas y cada cuota con su estado; nuevo fraccionamiento y recordatorios |
| `comprobantes.html` | `/comprobantes` | Comprobantes emitidos (boletas/facturas) |
| `egresos_reembolsos.html` | `/egresos/reembolsos` | Reembolsos hechos y por hacer a cada persona (sección 30) |
| `ingresos.html` | `/billing/ingresos` | Dashboard de ingresos por período/fecha |
| `facturacion.html` | `/billing/facturacion` | «Sin comprobante»: lo cobrado que falta facturar; se eligen varios para un solo comprobante |
| `faqs.html` | `/faqs` | FAQs del agente de email |
| `marketing.html` | `/marketing` | A quién conviene escribir, del contacto a asociado, cómo llegan, alcance, correos y eventos (`webapp/marketing.py`) |
| `comunicaciones.html` | `/comunicaciones` | Envío de emails masivos + historial |
| `eventos.html` | `/eventos` | Próximos con lo que falta, realizados por cerrar y lista por mes |
| `evento_detalle.html` | `/eventos/{id}` | Ficha por partes: Resumen, Datos y expositores, Página web, Inscritos, Difusión, Resultados (`webapp/evento_resumen.py`) |
| `pendientes.html` | `/pendientes` | Tareas internas del equipo |
| `empresas.html` | `/empresas` | CRUD de empresas empleadoras |
| `productos.html` | `/productos` | Catálogo de productos facturables |
| `configuracion.html` | `/configuracion` | Período de trabajo, facturación e IGV, organización y catálogos editables |
| `wc_orders.html` | `/wc-orders` | Pedidos WooCommerce: vincular a socios |
| `sync_usuarios.html` | `/sync-usuarios` | Sync WP users ↔ socios IPIDET |
| `rebotes.html` | `/comunicaciones/rebotes` | Emails rebotados (bounces de Brevo) |
| `comunicaciones_enviados.html` · `comunicaciones_plantillas.html` | `/comunicaciones/enviados` · `/plantillas` | Lo enviado y lo que está por salir · plantillas (sección 21) |
| `salud_servicios.html` · `salud.html` | `/salud` · `/salud?vista=registros` | Servicios que usa la plataforma · registros sin su llave (sección 32) |
| `_comprobante_editor.html` | `/comprobantes` (botón «Nuevo comprobante», clic en una fila, `?nuevo=1`) | Constructor único de comprobantes: crear (boleta, factura, recibo; portal SOL o plataforma) y editar. Reemplaza a «Preparar comprobante» (2026-12-13); `/comprobantes/preparar` redirige a `/comprobantes?nuevo=1` |
| `publico.html` | `/publico` | CRM de prospectos: tabla con filtros en encabezados |
| `publico_detalle.html` | `/publico/{id}` | Detalle de prospecto: tags, historial, su postulación, conversión |
| `postulantes.html` | `/postulantes` | Postulantes: una pestaña por paso, qué toca hoy, acciones para varios, exportar |
| `postulante_detalle.html` | `/postulantes/{id}` | Ficha del postulante: siguiente paso, pago de ingreso (leído de Comprobantes), requisitos, historial, alta como socio |
| `redes_dashboard.html` | `/redes` | Dashboard de redes sociales: métricas por cuenta |
| `inbox.html` | `/inbox` | Cola de emails: borradores del agente, envío, reescritura y reenvío |
| `inbox_configuracion.html` | `/inbox/configuracion` | Agente de correos: activación, modo, conocimiento extra, remitentes, Telegram, costo |
| `alianzas.html` | `/alianzas` | Buscador de instituciones, sustento y seguimiento de alianzas |
| `ponentes.html` | `/ponentes` | Directorio y búsqueda de ponentes; seguimiento y vínculo con eventos |
| `organizacion.html` | `/organizacion` | Sección IPIDET: datos fiscales, contacto, logo, firma y consejo directivo (sección 28) |
| `sitio_*.html` | `/sitio` | Administración de la web: publicación, pagos, medios de pago, cuentas, contenido (sección 29) |
| `login.html` | `/login` | Ingreso al panel: contraseña o código al correo |
| `mi_cuenta.html` | `/mi-cuenta` | Permisos propios, últimos ingresos y contraseña de quien está conectado |
| `users.html` | `/admin/users` | Gestión de usuarios (solo admin) |

### Rutas completas — webapp/app.py

#### Dashboard y socios

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/` | Dashboard con stats |
| `GET` | `/members` | Padrón paginado; filtros: search, estado, pago (cuota de `anio`), ubicacion |
| `POST` | `/members/nuevo` | Crear socio nuevo (LinkedIn opcional) |
| `POST` | `/members/{id}/update` | Editar la ficha; 400 si el LinkedIn no es un enlace de perfil |
| `GET` | `/members/{id}` | Detalle de socio |
| `POST` | `/members/{id}/emails/toggle` | Habilitar/inhabilitar email |
| `POST` | `/members/{id}/emails/set-principal` | Marcar email como principal |
| `POST` | `/members/{id}/emails/add` · `/rename` | Agregar o corregir un correo (quita espacios invisibles; rechaza el que ya está en otra ficha) |
| `POST` | `/members/{id}/emails/delete` | Eliminar un correo: si era el principal pasa a otro que funcione; copia en `members.emails_eliminados` y comentario |
| `POST` | `/members/{id}/celular` | Marcar que el celular no sirve o que sí (`numero`, `sirve`) |
| `POST` | `/members/{id}/asistente` | Indicar, cambiar o quitar a su asistente; `avisar` le envía las instrucciones |
| `POST` | `/members/{id}/comentarios/add` | Agregar comentario |
| `POST` | `/members/{id}/comentarios/{cid}/delete` | Eliminar comentario |
| `GET` | `/members/bajas` | Retirados del padrón y asociados con deuda (`vista=evaluar`, `segmento`); `/revisar?ids=` y `/excel` |
| `POST` | `/members/bajas` · `/members/{id}/baja/corregir` · `/members/{id}/reincorporar` | Dar de baja (uno o varios) · corregir · volver (acción `members.baja`) |
| `POST` | `/members/{id}/dni` | Actualizar DNI |
| `POST` | `/members/{id}/wp_user_id` | Vincular WP user ID |

#### Cobranzas

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/billing` | Una fila por socio con una columna por año (`catalogos.get_periodos_cobranza`: los cuatro últimos años con cobros, sin importar el de trabajo). «Comprobante en borrador» enlaza al que está por emitir. En la ventana del pago, «Guardar» guarda también la cuota o el parcial abierto, y elegir un comprobante trae su fecha y método de pago. Filtros combinables, cada año los suyos: `estado_<año>` (un estado, `con_deuda`, `a_cargo_empresa` o `sin_registro`) y `comprobante_<año>` (`pendiente` = pagado sin comprobante, `emitido`), más `empresa`, `estado_socio` y `search`. Un enlace de otra pantalla usa `estado=` con `periodo=` |
| `GET` | `/billing/export` | Excel con las mismas filas y filtros, columnas de todos los años que muestra |
| `POST` | `/billing/generar-periodo` | Genera registros de pago para todos los socios activos de un período |
| `POST` | `/api/billing/{id}/update` | Corrige el pago principal (solo los campos que cambiaron, R17) |
| `GET` | `/api/cobranza/pago/{id}` · `/api/cobranza/hoy` | La ventana de un pago (recorrido, cuotas, datos) · «Qué toca hoy» (HTML) |
| `POST` | `/api/billing/{id}/descuento` · `/cuotas/…` · `/parciales/…` | Descuento, cuotas y pagos a cuenta (JSON; «Corregir datos a mano») |
| `GET` | `/billing/ingresos` | Dashboard de ingresos; filtros: fecha_desde, fecha_hasta, medio, empresa, modalidad |
| `GET` | `/billing/facturacion` | Socios con pago pero sin comprobante emitido |
| `GET` | `/fraccionamientos` | Vista agrupada por socio; filtros: search, alerta, periodo (opcional — default = todos) |
| `GET` | `/api/fraccionamientos/opciones` · `/api/fraccionamientos/{id}/calendario` | Qué puede fraccionar un socio · vista previa de las cuotas (no guarda) |
| `POST` | `/api/fraccionamientos/{id}/plan` | Crea las cuotas `{cuotas, primera, meses}` o quita el plan `{quitar: true}` (409 si ya se empezó a pagar) |
| `GET` | `/api/fraccionamientos/recordatorios` | Correos que se podrían enviar hoy (uno por fraccionamiento), con su HTML para revisarlos; no envía nada |
| `POST` | `/fraccionamientos/enviar-recordatorios` | Envía solo los aprobados; body: `{payment_ids: [...]}` |

#### Comprobantes

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/comprobantes` | Lista paginada; filtros: search, tipo, empresa, fecha, sunat, origen, `estado` (vigentes \| anulados; por defecto todos: lo anulado con número se conserva como registro) |
| `POST` | `/comprobantes/add` | Crear comprobante nuevo |
| `POST` | `/comprobantes/{id}/update` | Editar comprobante |
| `POST` | `/comprobantes/{id}/eliminar-registro` | Solo admin: borra un registro **anulado** que nunca llegó a SUNAT desde la plataforma y que nada referencia (pagos, banco, notas de crédito) — registro equivocado o duplicado. Copia en `comprobantes_eliminados` (`db.motivo_no_eliminar_comprobante`, `eliminar_registro_comprobante`). Lo enviado a SUNAT nunca se borra |
| `POST` | `/comprobantes/{id}/delete` | Anular en la plataforma (estado="anulado"); JSON `{motivo, efecto}` salvo borradores. Lo aceptado por SUNAT → 409 |
| `GET` | `/comprobantes/numeracion` | Registro de ventas en tabla (`desde`, `hasta`, `tipo`, `origen`, `estado`; totales y aviso de líneas que no suman el total) y, con `vista=series`, huecos y repetidos por serie |
| `GET` | `/comprobantes/numeracion/serie` | Una serie número por número (`serie`, `clase`; `ver=problemas` = solo faltantes, anulados y alertas) |
| `GET` | `/comprobantes/contabilidad` | Excel del **mes** para contabilidad (`mes=YYYY-MM`, por fecha de emisión; `webapp/comprobantes_excel.py`): Resumen (por tipo, impuestos, forma de pago y cruce con el banco, con fórmulas), «Comprobantes emitidos» (las columnas de la hoja INGRESOS-COMPROBANTES-EMITIDOS del equipo + fecha y medio de pago, cruce con el banco y, en lo anulado o rebajado, «Notas de crédito que lo afectan» con número, fecha y monto, por `notas_credito` del comprobante; la nota sale en el mes de su emisión con su «Comprobante afectado») y «Detalle por línea» (socio y concepto). Fecha de pago = la del comprobante, sus cuotas cobradas o el depósito en el banco (no la del pago del socio, que copia la emisión). La misma hoja va en el Excel de la conciliación del mes |
| `GET` | `/comprobantes/registro-ventas` | Excel para el contador; `desde`, `hasta` (fecha de emisión); columna «Observación» si las líneas no suman el total |
| `POST` | `/comprobantes/{id}/sunat/verificar` | Pregunta a SUNAT si existe (solo lectura) |
| `POST` | `/comprobantes/{id}/sunat/baja/consultar` | Estado del ticket de la baja |
| `GET` | `/api/comprobantes/search` | Búsqueda para el modal picker; params: q, fecha |

#### Crédito empresa

`GET /billing/credito` solo redirige a `/comprobantes?tipo=credito` («Solo crédito»: comprobantes con cuotas o vencimiento). Cobrar una cuota: `POST /comprobantes/{id}/credito/cobrar` (sección 19).

#### Empresas

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/empresas` | CRUD de empresas empleadoras |
| `POST` | `/empresas/add` | Nueva empresa |
| `POST` | `/empresas/{id}/update` | Editar empresa |
| `POST` | `/empresas/{id}/delete` | Eliminar empresa: solo si nada la usa (pagos, comprobantes, socios, pagos web, accesos: `db.usos_de_empresa`); deja copia en `companies_eliminadas` |
| `GET` | `/api/companies` | Autocomplete de empresas (usado en billing) |
| `POST` | `/api/companies` | Crear empresa via API |
| `DELETE` | `/api/companies/{id}` | Eliminar empresa via API |

#### Productos

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/configuracion` | Período de trabajo, organización y catálogos (permiso `configuracion`) |
| `POST` | `/configuracion/catalogos/{key}` | Guarda un catálogo; body: `{valores}` |
| `POST` | `/configuracion/organizacion` | Guarda los datos de la organización |
| `POST` | `/configuracion/facturacion` | Tasa, IGV por tipo de venta y emisión con IGV (solo admin) |
| `POST` | `/configuracion/periodo` | Fija el período de trabajo; vacío = automático |
| `GET` | `/productos` | Lista de productos facturables |
| `POST` | `/productos/add` | Nuevo producto |
| `POST` | `/productos/{id}/update` | Editar producto |
| `POST` | `/productos/{id}/toggle` | Activar/desactivar producto |
| `POST` | `/productos/{id}/delete` | Eliminar producto |

#### Comunicaciones

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/comunicaciones` | Nuevo envío en 3 pasos; acepta `?modo=`, filtros, `?plantilla=`, `?reusar=<id>`, `?evento_msj=<id>&mensaje=<tipo>` |
| `GET` | `/comunicaciones/enviados` · `/enviados/{id}` · `/plantillas` | Enviados y programados · ficha de un envío · plantillas |
| `GET` | `/api/comunicaciones/cupo` · `/evento/{id}` | Correos que quedan hoy en Brevo · mensaje escrito con la ficha del evento |
| `POST` | `/api/comunicaciones/preview` | Preview de destinatarios según filtros |
| `POST` | `/api/comunicaciones/preview-html` | Preview HTML del email |
| `POST` | `/api/comunicaciones/enviar` | Envío masivo via Brevo |
| `GET` | `/api/comunicaciones/buscar-miembro` | Buscar socio para envío individual |
| `GET` | `/comunicaciones/rebotes` | Emails rebotados |
| `POST` | `/webhook/brevo/bounce` | Webhook de Brevo para registrar bounces |

#### Eventos

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/eventos` | Lista por mes, del más reciente al más antiguo (también entre páginas); filtros: search, estado, origen (plataforma \| archivo de WordPress), tipo, anio. `vista=graficos`: cifras, eventos por mes o año, por tipo e inscritos/asistentes por evento (`db.estadisticas_eventos`) |
| `POST` | `/eventos/nuevo` · `/eventos/{id}/duplicar` | Crear (abre su ficha) · repetir con otra fecha |
| `GET` | `/eventos/{id}` | Detalle: info, inscritos, asistencia |
| `POST` | `/eventos/{id}/update` | Editar evento |
| `POST` | `/eventos/{id}/delete` | Cancelar evento (soft delete) |
| `POST` | `/eventos/{id}/inscribir` | Inscribir socio |
| `POST` | `/eventos/{id}/desinscribir/{mid}` | Desinscribir socio |
| `POST` | `/eventos/{id}/asistencia/{mid}` | Marcar asistencia |
| `GET` | `/api/eventos` | JSON con lista de eventos |
| `GET` | `/api/eventos/{id}` | JSON con detalle del evento |

#### Pendientes

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/pendientes` | Lista; filtros: estado, prioridad, search |
| `POST` | `/pendientes/add` | Nuevo pendiente |
| `POST` | `/pendientes/{id}/update` | Editar pendiente |
| `POST` | `/pendientes/{id}/estado` | Cambiar estado rápido |
| `POST` | `/pendientes/{id}/delete` | Eliminar pendiente |

#### FAQs

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/faqs` | Propuestas por revisar y FAQs activas (se filtran en la página) |
| `POST` | `/faqs/propuestas/{id}` · `/faqs/propuestas/buscar` | Aprueba (con cambios) o descarta una propuesta · lee ahora las respuestas nuevas del equipo |
| `POST` | `/faqs/add` | Nueva FAQ (`autorizada=1` opcional; por defecto solo borradores) |
| `POST` | `/faqs/{id}/update` · `/autorizar` | Edita la FAQ · cambia si puede responderse sola |
| `POST` | `/faqs/probar` | JSON `{texto, asunto, email}` → qué respondería el agente y si saldría solo (no guarda ni envía) |
| `POST` | `/faqs/{id}/delete` | Soft delete (active = false) |
| `POST` | `/eventos/{id}/agente` | JSON `{usar_en_agente, agente_faqs, agente_info}` |

#### Marketing

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/marketing?dias=30\|90\|365` · `/marketing/correos` | Pantalla · lectura de los correos en Brevo (se pide aparte) |

#### Alianzas

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/alianzas` | Buscador; filtros: search, tipo, ambito, estado, orden |
| `POST` | `/alianzas/nueva` | Agrega una institución a mano |
| `POST` | `/alianzas/configuracion` | Perfil, criterios y máximo por búsqueda |
| `POST` | `/alianzas/{id}/seguimiento` | Etapa, responsable, fecha y notas |

#### Ponentes

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/ponentes` | Directorio; filtros: search, estado, ambito, evento, origen, orden |
| `POST` | `/ponentes/nuevo` | Agrega un ponente a mano |
| `POST` | `/ponentes/configuracion` | Público, temas y máximo por búsqueda |
| `POST` | `/ponentes/{id}/seguimiento` | Etapa, responsable, fecha y notas |
| `POST` | `/ponentes/{id}/agregar-evento` | Lo suma como expositor por confirmar |

#### Auth

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/login` | Ingreso: contraseña (principal) o código al correo |
| `POST` | `/login` | Autenticar con contraseña (bcrypt + cookie de sesión) |
| `POST` | `/login/codigo` · `/login/verificar` | Pide el código de 6 dígitos (solo llega si el correo tiene cuenta activa; la respuesta es igual) · lo verifica |
| `GET` | `/logout` | Cerrar sesión |
| `GET` | `/mi-cuenta` · `POST /mi-cuenta/clave` | Cualquier usuario: sus permisos, sus últimos ingresos y su contraseña (crearla, cambiarla) |
| `GET` | `/admin/users` | Gestión de usuarios (solo role=admin) |
| `POST` | `/admin/users/add` | Crear usuario (contraseña opcional; un correo que ya tiene cuenta da error, nunca se pisa) |
| `POST` | `/admin/users/{id}/permisos` | Secciones con su nivel y acciones delicadas (`accion`) |
| `POST` | `/admin/users/{id}/rol` · `/activo` · `/clave` | Cambiar rol · desactivar o reactivar · poner o quitar contraseña (nunca a uno mismo; siempre queda un admin activo) |
| `POST` | `/admin/users/{id}/delete` | Eliminar usuario |

#### Portal WooCommerce

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/api/portal/member-status?email=X` | Estado del socio para WordPress; requiere `Authorization: Bearer <PORTAL_SECRET>` |
| `POST` | `/webhook/woocommerce/order` | Pedido WC completado → actualiza MongoDB; verifica firma HMAC-SHA256 |
| `GET` | `/wc-orders` | Vista admin de pedidos WC + vinculación a socios |
| `POST` | `/wc-orders/{order_id}/vincular` | Vincular pedido WC a un socio manualmente |
| `GET` | `/sync-usuarios` | Vista de sync WP users ↔ socios IPIDET |
| `POST` | `/sync-usuarios/vincular` | Vincular WP user a socio |
| `POST` | `/api/portal/update-alternative-email` | Actualizar email alternativo desde WP |
| `POST` | `/api/portal/update-dni` | Actualizar DNI desde WP |

#### Cola de emails (agente de correos) — permiso `inbox`

| Método | Ruta | Descripción |
|--------|------|-------------|
| `POST` | `/inbox/rehacer` · `/inbox/descartar` | Rehace los borradores que nadie tocó · los elegidos (`ids`) dejan de esperar respuesta |
| `GET` | `/inbox` | Cola; solo la lista; `vista` = atender, informativos, respondidos, sin_respuesta o todos (`faqs` redirige a `/faqs`); `categoria`, `cuenta`, `search`, `ver=<id>` |
| `GET` | `/inbox/{id}/ficha` · `/persona` | HTML del correo con su borrador (se pide al abrirlo) · formulario de Público |
| `GET` | `/inbox/configuracion` | Configuración del agente, estado, costo y conexión con Telegram |
| `POST` | `/inbox/configuracion` | Guarda la configuración (`config.agente_correo_config`) |
| `POST` | `/inbox/revisar-ahora` | Ejecuta un ciclo ya; `recientes=N` reanaliza los últimos N del INBOX |
| `POST` | `/inbox/telegram/conectar` | Registra el webhook de Telegram (requiere URL https) |
| `POST` | `/inbox/{id}/enviar` | Envía la respuesta desde `desde` (cuenta elegida; bloquea si queda `[COMPLETAR`) |
| `POST` | `/inbox/{id}/firma` · `/inbox/configuracion/firmas` | Firma elegida para un correo · JSON `{firmas, probar}`: guarda las firmas del equipo o solo devuelve cómo se ven |
| `POST` | `/inbox/{id}/reescribir` | Turno del chat con el agente: JSON `{instruccion, datos: [{dato, respuesta}], borrador}` → `{respuesta, nota, datos_faltantes, chat}` |
| `POST` | `/inbox/{id}/reenviar` | Reenvía el original con adjuntos; `destino`, `nota` |
| `POST` | `/inbox/{id}/descartar` | Descarta; `bloquear=1` también bloquea al remitente |
| `POST` | `/inbox/{id}/reabrir` · `/reprocesar` | Vuelve a la cola · analiza de nuevo |
| `POST` | `/inbox/{id}/vincular-socio` · `/faq` | Vincula socio · guarda la respuesta como FAQ (la cola no toca cobranzas) |
| `POST` | `/inbox/{id}/publico` | Agrega a Público a quien escribió (no socio) o cambia su estado y etiquetas; une todos sus correos a la ficha |
| `GET` | `/inbox/{id}/adjunto/{n}` | Descarga un adjunto (se relee de Gmail) |
| `POST` | `/inbox/{id}/copias` | JSON `{cc, cco}`: guarda las copias del borrador → `{cc, cco, invalidos}` |
| `POST` | `/inbox/{id}/archivos` · `/archivos/{aid}/borrar` | Carga (`archivo`, `tipo` = adjunto o imagen) o quita un archivo de la respuesta; JSON |
| `GET` | `/inbox/{id}/archivos/{aid}` | Ver lo cargado (con sesión) |
| `GET` | `/correo-img/{token}.{ext}` | **Público**: imágenes del texto de respuestas, para quien recibe el correo |
| `POST` | `/webhook/telegram` | Botones y mensajes del bot; verifica `X-Telegram-Bot-Api-Secret-Token` |

#### API JSON

| Método | Ruta | Descripción |
|--------|------|-------------|
| `GET` | `/api/buscar?q=` | Búsqueda global: socios, empresas, comprobantes y público |
| `GET` | `/api/members` | Lista socios JSON; filtros: search, estado, pago |
| `GET` | `/api/members/{id}` | Detalle socio JSON |

**Productos WooCommerce:** la correspondencia sale de `productos.wc_product_id` (`portal_db.get_wc_product_map()`). El tipo decide la acción: `cuota_anual` / `cuota_provincia` marcan el pago; `fraccionamiento` registra una cuota.

Los productos con `periodo` lo usan directamente. Los genéricos buscan el año pendiente más antiguo del socio entre `catalogos.get_periodos_cobro()` — los períodos con un producto de cuota activo. Ese mismo conjunto define los botones de pago del portal.

---

## 10. webapp/db.py — funciones clave con firmas {#dbpy}

### Socios

```python
get_members(search="", estado="", pago="", ubicacion="", wp="", page=1, per_page=50) → (docs[], total)
get_member(member_id: str) → dict | None
create_member(apellidos, nombres, titulo="", email="", celular="",
              centro_trabajo="", ubicacion="", fecha_ingreso="",
              notas="", periodo_actual=None) → str  # devuelve member_id
update_email_status(member_id, email, estado)
set_email_principal(member_id, email)
add_email(member_id, email) → str          # ValueError si no es válido o ya está en otra ficha
rename_email(member_id, old, new) → str    # una dirección nueva vuelve a «habilitado»
delete_email(member_id, email, usuario) → {principal, quedan}
comunicaciones_de_socio(member_id) → list
mark_email_bounce(email, bounce_type)
add_comentario(member_id, texto) → ObjectId
delete_comentario(member_id, comentario_id)
update_member_estado(member_id, estado)
update_member_tipo_socio(member_id, tipo_socio)
update_member_dni(member_id, dni)
update_member_wp_user_id(member_id, wp_user_id)
auto_set_wp_user_id(member_id, wp_user_id)
```

### Cobranzas

```python
generar_cobros_periodo(periodo: str) → dict  # {"creados": n, "existentes": n}
get_payments_grouped(estados={año: filtro}, comprobantes={año: filtro}, empresa, search,
                     estado_socio, page, per_page) → (filas[], total)  # fila["pagos"][año]
                      # vista /billing y su Excel
get_conteos_cobranza() → {periodo: {estado: n, con_deuda, sin_comprobante}}  # cada año de get_periodos_cobranza()
detalle_comprobantes_de_pagos(payments) → {payment_id: [entradas]}  # ficha del socio
update_payment(payment_id: str, estado: str, empresa=None, fecha_pago=None,
               medio=None, pagado_por=None, num_comprobante=None,
               tipo_comprobante=None, link_constancia=None, banco_origen=None,
               comprobante_emitido=None, fecha_emision_comprobante=None,
               comprobante_id=None)   # ← FK a comprobantes._id (ver R7)
               # auto-resuelve empresa_id cuando se pasa empresa
set_monto_objetivo(payment_id: str, monto_objetivo: float)
get_or_create_payment(member_id: str, periodo: str) → str  # devuelve payment_id
```

### Cuotas de fraccionamiento

```python
# Llama _sync_estado_from_cuotas() internamente — no llamarla por separado
add_cuota(payment_id: str, monto: float, fecha_venc: str = None)
add_cuotas_batch(payment_id: str, cuotas: list) → list
  # cuotas = [{"monto": float, "fecha_venc": str|None, "producto_nombre": str|None}, ...]
  # Agrega múltiples cuotas de una vez y llama _sync una sola vez al final
update_cuota(payment_id: str, numero: int, estado: str, fecha_pago=None,
             medio_pago=None, num_comprobante=None, tipo_comprobante=None,
             link_constancia=None, banco_origen=None, monto=None, fecha_venc=None,
             comprobante_id=None)   # ← FK a comprobantes._id (ver R7)
delete_cuota(payment_id: str, numero: int)
```

### Pagos parciales

```python
# Llama _sync_estado_from_parciales() internamente — no llamarla por separado
set_monto_total(payment_id: str, monto_total: float)
add_pago_parcial(payment_id: str, monto: float, fecha_pago=None, medio=None,
                 num_comprobante=None, tipo_comprobante=None,
                 link_constancia=None, banco_origen=None,
                 comprobante_id=None)   # ← FK a comprobantes._id (ver R7)
update_pago_parcial(payment_id: str, numero: int, monto=None, fecha_pago=None,
                    medio=None, num_comprobante=None, tipo_comprobante=None,
                    link_constancia=None, banco_origen=None,
                    comprobante_id=None)   # ← FK a comprobantes._id (ver R7)
delete_pago_parcial(payment_id: str, numero: int)
```

### Facturación

Un pago se factura solo desde el constructor de Comprobantes (`create_comprobante` → `sync_comprobante_to_payments`, por FK). Ver «Un pago, un recorrido» (sección 20).

### Comprobantes

```python
get_comprobantes(search="", tipo="", empresa="", fecha="", page=1) → (docs[], total)
create_comprobante(numero: str, tipo: str, fecha_emision: str, monto_total: float,
                   producto_nombre: str, concepto: str, empresa: str,
                   socios: list, items: list = None, ruc: str = "",
                   fecha_pago: str = "") → str
  # items[]: [{member_id, producto_nombre, monto, payment_id, tipo_pago, cuota_numero}]
  # auto-resuelve empresa_id desde companies; llama sync_comprobante_to_payments() si items
update_comprobante(comprobante_id: str, fields: dict)
  # fields permitidos: numero, tipo, fecha_emision, fecha_pago, monto_total,
  #   producto_nombre, concepto, empresa, empresa_id, socios, estado
  # auto-resuelve empresa_id si se pasa "empresa"
  # llama sync_comprobante_to_payments() automáticamente si hay items
sync_comprobante_to_payments(items: list, numero: str, tipo: str,
                              fecha_emision: str, empresa: str = "",
                              comprobante_id: str = None,
                              fecha_pago: str = "") → list[dict]
  # Fast path: item.payment_id + item.tipo_pago → FK directa, O(1)
  # Propaga fecha_pago al payment; si vacío usa fecha_emision como fallback
  # Slow path (solo migrate_fks.py): inferencia por codigo_sunat/producto_nombre
  # Llamada automáticamente por create_comprobante y update_comprobante
delete_comprobante(comprobante_id: str)  # soft delete: estado="anulado"
get_comprobante_stats() → dict
```

### Vista fraccionamientos

```python
# Vista agrupada por socio (usada por GET /fraccionamientos)
get_fraccionamientos_agrupados(search="", alerta="", periodo="",
                                page=1, per_page=50) → (miembros[], total, stats)
  # miembros[]: [{
  #   member_id, nombre_completo, apellidos, titulo, email_principal,
  #   fraccionamientos: [payment_doc enriquecido],   ← ordenados por periodo desc
  #   worst_alerta, total_pendiente, total_cobrado, cuotas_vencidas, periodos_count
  # }]
  # Ordenados: worst_alerta primero (_ALERTA_ORDER), luego apellidos
  # Paginación por socio (no por fraccionamiento)

# Helper privado — enriquece un doc de payments con campos calculados
_enrich_fracc_doc(d: dict, m: dict, today) → dict
  # Agrega: nombre_completo, email_principal, cuotas_total, cuotas_pagadas_count,
  #         total_cobrado, total_pendiente, cuotas_vencidas_count,
  #         proxima_cuota, proxima_cuota_fecha_iso, proxima_cuota_dias, alerta

# Constante de orden de alertas (menor = más urgente)
_ALERTA_ORDER = {"vencida": 0, "proxima_7d": 1, "proxima_30d": 2, "sin_fechas": 3, "al_dia": 4}
```

### Ingresos

```python
get_ingresos(fecha_desde="", fecha_hasta="", periodo="", empresa="",
             medio="", tipo_fecha="pago", ...) → dict
```

### Empresas

```python
get_all_companies() → list
get_companies(search="") → list
add_company(nombre, ruc, razon_social, tipo) → str
update_company(company_id, fields)
delete_company(company_id)
```

### Productos

```python
get_productos(tipo="", solo_activos=False) → list
create_producto(nombre, tipo, precio, periodo, descripcion, wc_product_id=None) → str
update_producto(producto_id, fields)
delete_producto(producto_id)
```

### Comunicaciones / Marketing

```python
get_marketing_stats(periodo="") → dict
get_marketing_emails(titulo="", ubicacion="", ...) → list
get_comunicacion_destinatarios(...) → list
save_comunicacion_log(asunto, plantilla, filtros, ...) → id
get_comunicaciones_history(limit=50) → list
get_bounced_emails() → list
mark_email_bounce(email, bounce_type)
```

### Eventos

```python
get_eventos(search="", estado="") → list
get_evento(evento_id) → dict | None
create_evento(titulo, descripcion, fecha, hora, lugar, cupo_max=None) → str
update_evento(evento_id, fields)
delete_evento(evento_id)  # soft delete: estado="cancelado"
inscribir_socio(evento_id, member_id, nombre)
desinscribir_socio(evento_id, member_id)
marcar_asistencia(evento_id, member_id, asistio: bool)
get_eventos_proximos() → list
get_evento_stats(evento_id) → dict
```

### Pendientes

```python
get_pendientes(estado="", prioridad="", search="") → list
create_pendiente(titulo, descripcion, prioridad, member_id=None) → str
update_pendiente(pendiente_id, fields)
delete_pendiente(pendiente_id)
get_pendientes_stats() → dict
```

### WooCommerce

```python
get_wc_payment(order_id) → dict | None
get_wc_payment_by_wp_user_id(wp_user_id, periodo) → dict | None
vincular_wp_usuario(wc_email, member_id, wp_user_id)
vincular_wc_order(order_id, member_id, wc_email, periodo, cuota_numero)
get_wc_payment_by_email(email, periodo) → dict | None
```

### FAQs

```python
get_faqs() → list
get_faq_categories() → list[str]
save_faq(question, answer, category) → str
delete_faq(faq_id)  # soft delete: active=False
```

### Fichas duplicadas (`webapp/socios_unir.py`)

```python
posibles(member_id) → [{member_id, nombre, motivos, misma_persona}]   # mismo correo, DNI o nombre completo
plan(conservar, duplicado) → {pagos, conflictos}                       # sin escribir
unir(conservar, duplicado, usuario)                                    # solo admin: POST /members/{id}/unir
```
Por período queda un pago: el que tiene información sobre uno recién generado; si los dos tienen información distinta no une (se corrige en Cobranzas). Repunta todas las FK por `member_id`, completa vacíos, guarda copia en `members_unidos` y borra la duplicada. Un correo compartido entre dos personas distintas solo se avisa: con sus otros correos cada una sigue entrando como socio.

### Utils

```python
get_or_create_payment(member_id: str, periodo: str) → str  # payment_id
get_member_titulos() → list[str]
get_member_ubicaciones() → list[str]
```

---

## 11. Agente de correos {#agente}

Corre dentro de la web: `scheduler.run_agente_correo_scheduler()` revisa cada minuto si toca y llama a `agente_correo.ciclo()` cada `intervalo_min`. Se enciende y configura en `/inbox/configuracion` (por defecto está apagado, en modo «solo borradores» y revisa cada 20 min). Lee dos buzones: `GMAIL_ADDRESS` (ipidet@, principal) y `GMAIL_ADDRESS_2` (administracion@).

**Cuentas:** el último UID de cada buzón está en `config.agente_correo_cuenta:<correo>`. La clave del correo es su Message-ID (`mid:…`), igual en ambos buzones: si llega a los dos, se atiende una vez. Se lee del buzón que lo recibió (`cuenta_de`) y se responde desde `cuenta_respuesta`, elegida por categoría (`elegir_cuenta_respuesta`) o cambiada a mano en la cola (`cuenta_respuesta_manual`). Si un buzón falla, el otro sigue.

**Ciclo:**
1. `agente_db.reservar_ciclo()` — candado atómico en `config.agente_correo_estado`; caduca a los 20 min.
2. `GmailClient.nuevos(ultimo_uid)` — por cada cuenta, correos del INBOX desde el último UID guardado en la base (no en memoria: un reinicio no pierde ni repite). La primera vez arranca desde el correo más reciente.
3. `_filtro_previo` — sin costo de API: bloqueados, «ignorar siempre», automáticos (`detectar_automatico`: Auto-Submitted, List-Unsubscribe, no-reply, respuestas automáticas) e internos (`remitentes_internos`) → estado `ignorado`.
4. `_analizar` — lee el hilo completo de Gmail (incluye lo que el equipo respondió a mano), arma el contexto del remitente (`agente_contexto.remitente`: si es socio —sin datos de su cuenta— y sus correos previos; el vínculo con el socio o con su ficha en Público solo se guarda para la cola) y llama a `agente_ia.analizar` **una sola vez**: clasificación + borrador con salida estructurada. PDF e imágenes adjuntas van a Claude.
5. Si requiere respuesta → `pendiente` y aviso por Telegram, salvo las consultas del público (`va_a_telegram`). En modo automático sale solo si `evaluar_envio_auto` no devuelve motivos (ver R12); lo enviado solo se avisa por Telegram con sus fuentes.
6. Los avisos de abono de Niubiz no se analizan: van a Bancos y quedan atendidos (sección 31).
6b. El mismo análisis pone al día la postulación de quien escribe, y se leen los «Enviados» de cada buzón (sección 27).
7. Reintenta los análisis en `error` (máx. 3; la falta de saldo o de red no gasta intentos) y marca `respondido_gmail` los pendientes que el equipo contestó desde Gmail.

**Sin doble respuesta:** además de esa revisión por ciclo, `enviar_respuesta` mira Gmail justo antes de enviar (`respondido_fuera`: el hilo en el buzón que lo recibió y, en cada buzón, respuestas a su Message-ID por `In-Reply-To`). Si alguien ya contestó, no envía y lo deja «Respondido en Gmail» (`respondido_desde`). Si Gmail no contesta, no bloquea. Un reenvío entre cuentas de IPIDET no es una respuesta (2026-12-29: dejaba sin contestar a quien escribió). Las fechas de MongoDB vienen sin zona: `GmailClient._nuestro_despues` las trata como UTC (antes la comparación fallaba en silencio y nunca se detectaban).

**Prompt:** sistema = reglas (tono y firma de la config) + conocimiento (`agente_contexto.conocimiento()` → texto y mapa de fuentes): FUENTES AUTORIZADAS con id (`faq:<id>`, `evento:<id>`, `org`) y CONTEXTO DE APOYO (FAQs sin autorizar, comunicaciones y programadas de 45 días, `informacion_adicional`), con `cache_control`. El correo va en el mensaje de usuario dentro de `<correo>`. Modelo por defecto `claude-haiku-5-5` (≈ US$ 0,001 por correo); `fallbacks="default"` solo se envía a los modelos que lo admiten (Haiku no). `/faqs` tiene un probador que simula un correo sin guardar ni enviar.

**Envío:** SMTP de Gmail (queda en Enviados y en el hilo). Si falla —en Render siempre, porque el plan gratuito bloquea el SMTP— usa la API de Brevo con `In-Reply-To`/`References` y guarda copia en Enviados por IMAP. Brevo envía como la cuenta de respuesta (el dominio ipidet.org está autenticado en Brevo); si rechaza ese remitente, reintenta como `BREVO_FROM_EMAIL` con «responder a» la cuenta. `enviado_desde` guarda el remitente real. La respuesta cita el original.

**Copias:** `enviar_respuesta(..., cc=, cco=)`; sin ellos (Telegram) usa `respuesta_cc` / `respuesta_cco`. Quita al destinatario de las copias y de CCO a quien ya va en CC; máximo `MAX_COPIAS`. Las respuestas automáticas nunca llevan copias. «Responder a todos» = `copias_del_original` (Para y CC del original, sin direcciones de IPIDET ni el remitente).

**Adjuntos e imágenes:** el equipo los carga en el borrador (se guardan en `correos_archivos`, así también salen al aprobar desde Telegram). Los adjuntos van en el correo, por Gmail y por Brevo. Brevo no admite imágenes incrustadas (CID), así que una imagen del texto queda como marca `[imagen: nombre]` en el borrador y al enviar pasa a `<img>` con su dirección pública `/correo-img/…` (token aleatorio; los adjuntos nunca son públicos). Si una marca no tiene imagen cargada, no se puede enviar. El agente conserva las marcas al rehacer el borrador. Límites: 8 MB por archivo y 15 MB por respuesta; tipos en `_EXT_ADJUNTO` / `_EXT_IMAGEN` de `app.py`.

**Formato de las respuestas** (`webapp/formato_correo.py`, pedido del usuario, 2027-01-01: «solo se ve un texto plano sin formatos y feo»): la respuesta se guarda como **texto con pocas marcas**, nunca como HTML (`**negrita**`, «- », «1. », «## », `[texto](https://…)`, que solo en su línea sale como botón; dos o más líneas «Banco: BCP» seguidas = recuadro de datos). Así sirve igual para la cola, Telegram, las FAQs y el aprendizaje, que la leen con `a_texto`. El editor de la cola la muestra con formato (`formatoCorreo` en `ipidet.js`: mismas marcas que el módulo; si cambias una, cambia las dos) y abrir un correo sin escribir no cambia el borrador. Al enviar, `_html_respuesta` usa el marco de Comunicaciones (`mailer._base_html`), con el logo una sola vez (en la firma, si ella lo trae) y la cita debajo. «Ver cómo llega» = `POST /inbox/{id}/vista`, el mismo HTML que sale. Lo recibido se lee con `formato_correo.recibido` (escapado, enlaces cortos, conversación anterior plegada). Pruebas: `tests/test_formato_correo.py`.

**Enviar no hace esperar** (pedido del usuario, 2027-01-01: «se queda la página cargando»): la ruta valida (`no_se_puede_enviar`), reclama el correo y responde; revisar Gmail y entregarlo va en `trabajos` (`app._enviar_aparte`, también el reenvío). Si falla, el correo vuelve a «Por responder» con su texto y el aviso lo dice. Tras un fallo de conexión con el SMTP de Gmail (Render lo bloquea) se usa Brevo directo durante 6 horas, sin esperar 20 s cada vez.

**Firmas del equipo** (`webapp/firmas_correo.py`, `config.correo_firmas`, pedido del usuario 2026-12-24: «como están en Gmail»): cada persona tiene su firma (nombre, cargo, teléfono, dirección, web) con el diseño de Gmail y el logo público `/org/logo`; se editan en `/inbox/configuracion#firmas`. Cada firma puede salir sola desde una cuenta (`cuenta`, una por cuenta); en la cola se elige otra para un correo (`correos.firma`: id, `equipo` o `ninguna`). El agente sigue cerrando el borrador con la firma general de su configuración: `aplicar()` conserva la despedida y cambia el nombre general por la firma, en HTML y en texto, al enviar (también desde Telegram). Lo automático lleva siempre la general. En la cola el borrador se muestra sin el nombre (`sin_firma`) y la firma se ve debajo; `respuesta_enviada` guarda el mensaje y `firma_enviada` el nombre. Nunca escribir una firma en el código. Pruebas: `tests/test_firmas_correo.py`.

**Render gratuito:** el servicio se duerme sin visitas; el usuario tiene una página externa que lo visita cada 10 min, por eso el scheduler sigue corriendo. Si el agente deja de revisar, revisa primero eso.

**Chat y FAQs:** en cada borrador, los `[COMPLETAR]` aparecen como campos y hay una conversación con el agente (`agente_correo.reescribir`, que guarda `chat` y `datos_completados`; responder al aviso de Telegram entra en la misma conversación). Lo que el equipo aporta es de confianza para el borrador. Al enviar a mano, `sugerir_faq` (en segundo plano) propone una FAQ nueva o la mejora de una existente solo con información general; una nueva se guarda sin autorizar y la mejora de una autorizada queda en las propuestas de `/faqs`. Solo se propone si hubo aportes del equipo (`agente_correo.aportes_del_equipo`); al enviar, el aviso lo dice. Nunca se guarda ni se autoriza sola.

**Aprende de lo que responde el equipo** (`webapp/agente_aprendizaje.py`, pedido del usuario 2026-12-24):
- **Respuestas de Gmail:** cada ciclo recupera por tandas el texto de lo respondido fuera de la cola (`recuperar_respuestas`, 60 días, una conexión por buzón, sin costo de API).
- **Ejemplos:** al analizar un correo, `agente_saber.Ejemplos` le pasa hasta 3 respuestas del equipo a consultas parecidas, sin nombres, correos, teléfonos, números largos, enlaces de reuniones ni (en pagos) montos. Solo guían tono y criterio; nunca son fuente.
- **Propuestas:** una vez al día y con al menos `MIN_RESPUESTAS` nuevas, UNA llamada (`agente_ia.proponer_faqs`) propone FAQs nuevas (2 o más personas), mejoras o vacíos («falta la respuesta»). Van a `faqs_propuestas`, salvo las mejoras que se aplican solas (siguiente punto); lo descartado no vuelve y lo que trae datos de una persona se rechaza. Se apaga con `aprender_de_respuestas`.
- **Automejora** (pedido del usuario, 2026-12-31; `agente_aprendizaje.mejorar_sola`, se apaga con `automejorar_faqs`): la mejora de una FAQ de «solo borradores» se aplica sola. Quedan como propuesta las FAQs autorizadas, lo que una persona escribió hace menos de `DIAS_RESPETO` días, lo deshecho (`sin_automejora`) y lo que pierde un marcador o la mitad del texto. Todo cambio de texto pasa por `db.update_faq`, que guarda la versión anterior en `faqs.historial`; `deshacer_faq` la recupera. `mejora_agente` = la insignia y el aviso de `/faqs`.
- **Conversar** (`webapp/faqs_chat.py`, `POST /faqs/chat` y `/faqs/chat/aplicar`, mismo pedido): en general, sobre una FAQ o sobre una propuesta. La IA propone crear, mejorar o quitar; solo se guarda lo que la persona aplica, tomado del turno guardado (`faqs_chat`) y si la FAQ no cambió mientras tanto. Una FAQ creada así nace sin autorizar. Consulta la plataforma solo en las secciones de quien conversa. Tope: 60 mensajes al día por persona. La cola de correos enlaza a FAQs con lo que hay por revisar.
- **Lo que falta de quien escribe** (RUC, constancia) se le pide en la respuesta; `datos_faltantes` es solo lo que debe aportar el equipo.

**Pantalla de la cola** (2026-12-24, «es lenta y se sobrecarga de info»): lista liviana (`agente_db.listar`, 4 consultas en total) y el correo se pide al abrirlo (`_inbox_ficha.html`; de 716 KB a 70 KB). A la vista solo resumen, correo, borrador y Enviar; lo demás en «⋯», CC/CCO, Firma y «Cómo lo analizó el agente». No volver a dibujar todas las tarjetas en la página. Pruebas: `tests/test_agente_correos.py`.

**Que el borrador sirva** (pedido del usuario, 2026-12-31: «los vemos poco útiles… la mejora en los FAQs es crucial»; el equipo sigue trabajando en la cola y en Telegram, no en borradores de Gmail). Lo aprendido al comparar 232 borradores con lo que el equipo envió:
- Las reglas de redacción están en la regla 2d de `agente_ia._reglas`: responder primero lo último que preguntó, dar el dato (cuentas, N.º y fecha de su factura: `cuenta_del_socio` trae `comprobantes`), no pedir lo que ya dio, sin relleno. Un «gracias» o «ahí estaré» no queda en la cola. Un reclamo (`critico`) nunca se cierra solo, y las decisiones van en [COMPLETAR].
- Las FAQs de «solo borradores» también llevan id y se citan en `fuentes_usadas`: la ficha y `times_used` dicen cuáles ayudan. Citarlas sigue impidiendo el envío automático.
- `aprender` recibe además el borrador del agente: lo que el equipo cambió es lo que le falta a las FAQs.
- **Decidir una sola vez:** `agente_aprendizaje.preguntar_al_equipo` (en cada ciclo, una llamada y solo si hay borradores con datos por completar sin mirar) junta lo que falta en pocas preguntas generales (propuestas «vacio» con `correo_ids`). Se contestan en la cola, en FAQs o en Telegram: queda la FAQ sin autorizar y `agente_correo.destrabar` rehace los borradores que la esperaban. Lo de un solo caso se completa en su correo.
- **Rehacer borradores** (botón de la cola, `rehacer_marcados`): vuelve a redactar los pendientes que nadie del equipo tocó con lo que el agente sabe hoy. Nunca envía ni avisa; si falla, conserva el borrador anterior.
- **Informativos** (`catalogos.CORREO_INFORMATIVO`): proveedores, avisos e internos van en su propia pestaña y no cuentan en el menú; lo de prioridad alta siempre queda en «Por responder». Se eligen varios y «No necesitan respuesta» (pasan a «Sin respuesta», no se borran).
- **Modelo** (`catalogos.MODELOS_AGENTE`): Haiku o Sonnet, con su precio; cambiarlo lo decide el usuario.

**Telegram, un resumen al día** (`webapp/agente_telegram.py`, `telegram_avisos` y `telegram_hora` en la configuración): solo lo urgente interrumpe; el resumen lista lo que espera, con un botón por correo. Cada correo: Enviar, Más breve, Mañana (sale primero en el resumen siguiente) y No necesita respuesta. Las preguntas se contestan respondiendo al mensaje y las FAQs propuestas se guardan o descartan ahí (una autorizada sigue autorizada, una nueva nunca nace autorizada). Comandos /correos, /preguntas y /faqs. Pruebas: `tests/test_agente_mejoras.py`.

**Telegram:** en producción por webhook (`/webhook/telegram`, se conecta desde la configuración). Botones Enviar/Descartar, y responder al mensaje del bot pide cambios al borrador. `/bloquear`, `/desbloquear`, `/lista_bloqueados` y los comandos de eventos (`workflows/event_manager.py`) siguen funcionando. `telegram_main.py` hace polling solo si no hay webhook.

**Comunicaciones:** `save_comunicacion_log(..., cuerpo=)` guarda el texto de cada envío masivo para que el agente sepa qué se comunicó.

Los recordatorios de cuotas de fraccionamiento **no se envían solos**: el equipo los revisa y aprueba en Fraccionamientos (ver «Fraccionamiento»). El envío antiguo por Gmail (`billing/reminders.py`) se eliminó.

---

## 12. Portal de socios (WordPress / WooCommerce) {#portal}

Flujo server-to-server: WordPress llama a FastAPI para verificar si un email es socio activo antes de dar acceso al contenido del portal.

1. WP hace `GET /api/portal/member-status?email=X` con header `Authorization: Bearer <PORTAL_SECRET>`
2. FastAPI busca el socio por email en MongoDB y devuelve su estado + historial de pagos
3. Cuando un socio paga en WooCommerce, WC envía `POST /webhook/woocommerce/order`
4. FastAPI verifica la firma HMAC-SHA256 con `WC_WEBHOOK_SECRET`, identifica el producto por `wc_product_id`, y actualiza el pago en MongoDB

`webapp/wc_client.py` maneja llamadas directas a la API REST de WooCommerce (sync de usuarios, consulta de pedidos, etc.).

**`PORTAL_SECRET` y `WC_WEBHOOK_SECRET` son dos secrets distintos** — no intercambiar.

---

## 13. Comunicaciones masivas (Brevo) {#brevo}

`webapp/mailer.py` envía emails via Brevo.

### Rebotes (`/comunicaciones/rebotes`)

Dos fuentes, un solo camino (`db.registrar_rebote(email, tipo, motivo, origen)`):
- **Gmail:** los avisos de no entrega (DSN) que llegan a los buzones de la cola. `gmail.client.detectar_rebote` lee el informe estructurado (`message/delivery-status`, o `X-Failed-Recipients`), nunca texto escrito por una persona. `failed` → `hard`, salvo buzón lleno (x.2.2) → `soft`; `delayed` no cambia nada. Solo se aplica si el correo devuelto salió de una dirección de IPIDET. `agente_correo.procesar_mensaje` lo aplica al llegar y guarda `correos.rebote`. Los avisos que ya estaban en la cola se procesan con «Revisar avisos» (`POST /comunicaciones/rebotes/revisar-cola`, por tandas; relee de Gmail, así que solo funciona donde están las dos cuentas, es decir, en Render).
- **Brevo** (todo lo que envía la plataforma): `webapp/brevo_rebotes.py` le pregunta a la API una vez al día (`scheduler.run_rebotes_brevo_scheduler`) y con «Revisar ahora» (`POST /comunicaciones/rebotes/revisar-brevo`): rebotes definitivos, direcciones inválidas y contactos bloqueados por rebote → `hard`; temporales o rechazos por spam → solo se anotan (`cambiar_principal=False`). Cada rebote se aplica una vez (colección `brevo_rebotes`), así «Restaurar» no se deshace al día siguiente. La revisión diaria corre solo en Render: el `.env` local puede tener la clave de otra cuenta de Brevo (la pantalla dice cuál se consultó). El webhook `POST /webhook/brevo/bounce` sigue, pero no hace falta y no está configurado: no configurarlo además (contaría dos veces). Plan gratuito: unos 300 correos al día. Pruebas: `tests/test_rebotes_brevo.py`.

Efecto de un `hard`: en socios el email queda `estado: "rebotado"` y, si era el principal, pasa a principal el siguiente habilitado (`_maybe_promote_secondary`). En Público la ficha queda con `email_estado: "rebotado"` y sale de los envíos (`/api/publico/preview` y `/api/publico/enviar-comunicacion`). Un `soft` solo se anota. Campos: `bounce_type`, `bounce_at`, `bounce_reason`, `bounce_origen` (gmail | brevo) y `bounce_count`. «Restaurar» (`/comunicaciones/rebotes/restaurar`) deshace un falso positivo sin cambiar el principal. La pantalla separa socios y Público y cuenta los socios sin ningún email válido.

El agente de email consulta solo emails con `estado: "habilitado"`. Los rebotes de Brevo marcan el email automáticamente.

Filtros disponibles al enviar: título, ubicación, estado de socio, estado de pago, periodo.

### Arquitectura de transporte en `webapp/mailer.py`

| Función | Canal | Cuándo se usa |
|---------|-------|---------------|
| `send_email(...)` | **Brevo HTTP API** (`BREVO_API_KEY`) | Emails individuales: constancia, boleta, cualquier envío one-shot |
| `send_bulk(...)` | Brevo HTTP API si `BREVO_API_KEY`; sino SMTP | Comunicaciones masivas a listas de socios |
| `_send_sync(...)` | SMTP (`smtp-relay.brevo.com:587`) | Solo se llama como fallback de `send_bulk` si no hay API key |

**Credenciales en Render (producción):**
- `BREVO_API_KEY` — API/MCP key de Brevo "ERP - IPIDET" (activa, sin vencimiento). **Esta es la key que hace funcionar todos los emails individuales.**
- `BREVO_SMTP_USER` / `BREVO_SMTP_PASSWORD` — NO están configuradas en Render. El SMTP relay no se usa en producción.

**Logo de los correos** (2026-12-20): Brevo no admite imágenes incrustadas (CID): el `cid:ipidet-logo` llegaba como imagen rota. `_base_html` usa `mailer.logo_src()` = `https://<RENDER_EXTERNAL_URL o PORTAL_API_BASE>/org/logo` (público; sale el logo de la sección IPIDET). Con esa dirección, `logo_inline_att()` devuelve vacío (no se adjunta); el CID queda solo como respaldo sin https (local). Toda imagen nueva en un correo va por dirección pública, nunca CID. Las imágenes pegadas en Comunicaciones y envíos programados pasan por `mailer.imagenes_en_texto` → `url_imagen` (una vez por contenido en `correos_archivos`, `correo_id: "comunicaciones"`, solo PNG/JPG/GIF/WEBP por firma de bytes; se sirven en `/correo-img/<token>`).

### R9 — No cambiar el canal de transporte de `send_email`

`send_email` usa `BREVO_API_KEY` (HTTP API). **Nunca cambiar esto a SMTP** — las credenciales SMTP no están en Render y no son el canal de producción. Si un email no llega, diagnosticar en este orden:

1. ¿`BREVO_API_KEY` está activa en Render? (Render → Environment)
2. ¿El adjunto es `bytes` y no `bytearray`? (`isinstance(raw, (bytes, bytearray))` en `_send_api`)
3. ¿La API devuelve error HTTP? (ver bloque `except` en `_send_api`)

No tocar el transporte hasta haber descartado los tres puntos anteriores.

---

## 14. Autenticación web {#auth}

Toda la plataforma requiere login, salvo `app._PUBLIC_PATHS` y `_PUBLIC_PREFIXES` (login, webhooks, portal, estáticos y la web `/web`, que tiene su propia sesión: ver R13 y sección 29). Las sesiones se almacenan en cookies firmadas con `SESSION_SECRET`. El rol `admin` entra a todo, incluido `/admin/users`; el rol `viewer` solo a las secciones de sus permisos.

**Permisos (decisión del usuario, 2026-12-07)** — se gestionan en `/admin/users` (solo administradores):
- **Nivel por sección:** `users.permisos` guarda `"seccion"` (= ver y editar) o `"seccion:ver"` (solo ver). Con «ver», el middleware rechaza todo lo que no sea GET (JSON 403 en fetch, o vuelve a la sección con `?error=`) y `base.html` muestra el aviso «Tienes permiso para ver esta sección» (`solo_lectura`). Helpers: `auth.leer_permisos`, `escribir_permisos`, `nivel(email, seccion)`, `nivel_en(permisos, seccion_o_tupla)`.
- **La pantalla respeta «Ver»** (2026-12-22): `<html data-escritura>` lleva `auth.mapa_escritura(acc)` ([prefijo, puede] en el orden de `_PATH_MAP`) e `ipidet.js` desactiva los `<form method=post>` y corta los `fetch` que no sean GET hacia rutas que la cuenta no puede guardar (avisa en vez de fallar). En una sección con «Ver», `html.solo-lectura` oculta el `btn-primary` de la cabecera y todo lo marcado con `data-escribe` (un botón que abre un formulario para guardar). Un botón nuevo de ese tipo lleva `data-escribe`.
- **Acciones delicadas** (`auth.ACCIONES`, decisión del usuario 2026-12-22): permisos de una acción dentro de una sección, que exigen además «Ver y editar» en ella; se guardan en `users.permisos` con su clave (`"billing.emitir"`) y también van en los perfiles. Hoy: `members.unir`, `members.baja`, `postulantes.convocatorias`, `billing.emitir` (SUNAT), `billing.anular` (anular lo no borrador, notas de crédito, baja, definir efecto), `billing.eliminar`, `egresos.anular_pagado`, `egresos.configuracion`, `bancos.eliminar`, `comunicaciones.enviar` (envío masivo, programar, envío a Público; la prueba no), `sitio.pagos` (confirmar, observar, anular pagos web), `sitio.contenido` (publicar, ajustes, contenido, biblioteca), `sitio.cuentas_pago`, `configuracion.facturacion`. Un admin las tiene todas. En la ruta: `auth.puede_req(request, "…")` y, si falta, `app._sin_accion(accion, volver)`; en la plantilla: `puede('…')`. **Nunca** `user_role == "admin"` para una acción nueva: se agrega a `ACCIONES`. Solo `/admin/*` (usuarios y perfiles) queda para administradores.
- **Comprobantes:** verlos (lista, PDF, Excel de contabilidad, registro de ventas, `/api/comprobantes`) pide Cobranzas, Fraccionamientos o Bancos (`auth.SECCIONES_COMPROBANTES`, tupla en `_PATH_MAP`); escribir, Cobranzas. El Inicio muestra cada bloque solo con su sección (`ve('billing')`…): sin Cobranzas no hay cifras de cobranza ni morosos.
- **Secciones** (`auth.SECCIONES`, con su grupo): `dashboard`, `inbox`, `members`, `publico`, `postulantes`, `empresas`, `billing` (cobranzas y comprobantes), `fraccionamientos`, `productos`, `egresos`, `finanzas` (pedidos WordPress y sincronizar usuarios), `comunicaciones`, `eventos` (y ponentes), `asistente` (preguntar a la IA en el Inicio, sección 24), `marketing`, `faqs`, `redes`, `organizacion`, `sitio`, `alianzas`, `pendientes`, `salud`, `configuracion`. Se separaron de Socios/Cobranzas/Finanzas/Comunicaciones el 2026-12-07 (`auth.SEPARADAS_DE`, `migrate_permisos.py`: nadie perdió acceso).
- **Rutas → sección:** `auth._PATH_MAP`, también las de `/api` (antes cualquier usuario con sesión podía llamar `/api/billing/*`). **Cerrado por defecto:** lo que no está en el mapa solo lo usa un administrador (R15). Libres para cualquier sesión (están en el mapa con `None`): `/`, `/mi-cuenta`, `/api/publico/tags`, `/api/buscar` (devuelve solo los grupos de las secciones que tiene, `app._SECCION_BUSQUEDA`) y `/api/members` (el buscador de socios de muchas pantallas: sin Socios ni Cobranzas solo recibe nombre, N.º, estado y correo principal, `_socio_para_elegir`; nunca DNI, teléfonos ni notas). **Toda ruta nueva con datos debe entrar a `_PATH_MAP`.**
- **Perfiles** (`config.perfiles_acceso`, `auth.get_perfiles` / `set_perfiles`, `POST /admin/perfiles`): plantillas de niveles y acciones con nombre, para no marcarlos uno por uno. Se aplican al editar un usuario o un cargo («Aplicar un perfil»); cambiar el perfil después no cambia a nadie. Ya no se ligan a cargos (2026-12-22).
- **Cargos del consejo** (decisión del usuario, 2026-12-22: «una sección especial para ellos donde vemos las cuentas»): en Usuarios, sección «Cargos del consejo» (`#cargos`, `app._cargos_del_consejo`): una fila por cargo del catálogo `cargos_consejo` (y los vigentes fuera de él) con quién lo ocupa hoy, su cuenta del panel o «Crear su cuenta», y «Qué ve» (niveles y acciones; `POST /admin/cargos` → `auth.set_permisos_cargo`). Se guarda en `config.permisos_cargos` {valores: {cargo en minúsculas: {cargo, permisos}}}; las plazas con el mismo nombre comparten permisos. Los permisos de la cuenta y los del cargo se suman (gana el nivel más alto); si la cuenta repite por sí misma algo que su cargo ya le da, Usuarios lo avisa en ámbar (`auth.repetidos_con_cargo`: lo conservaría al terminar su gestión) con «Dejarlos solo en el cargo» (`POST /admin/users/{id}/quitar-repetidos` → `quitar_repetidos_con_cargo`, que no cambia el acceso de hoy; una sección se queda si la cuenta tiene en ella una acción que el cargo no da).
- **Acceso por cargo del consejo:** el consejo cambia cada cierto tiempo, así que el acceso de un cargo NUNCA se copia al usuario. Los permisos del cargo (`auth.get_permisos_cargos`) se suman en cada visita a quien ocupe hoy ese cargo (`auth.cargos_vigentes`: correo de la cuenta = correo no inhabilitado de su ficha de socio + fila vigente de `consejo_directivo`). Al terminar el cargo lo pierde solo; su cuenta conserva sus permisos propios. IPIDET y consejo muestra «Acceso al panel» por directivo (`organizacion._acceso_panel`) con «Crear su cuenta» (`/admin/users?email=`). Egresos usa lo mismo para saber si el tesorero puede aprobar (`auth.nivel(email, "egresos")`).
- **Permisos vigentes en cada visita:** `auth.acceso(email)` (caché de 60 s; `invalidar_accesos()` al cambiar usuarios, perfiles o el consejo). No hace falta volver a entrar; una cuenta borrada o desactivada se cierra sola. La sesión ya no es la fuente de los permisos (`user_permisos` quedó solo por compatibilidad).

**Ingreso al panel** (decisión del usuario, 2026-12-22: «la cuenta es la misma con la que ingresan a la web»): mismo correo que la web. Lo principal es la **contraseña** (así entra el usuario); debajo, «Recibir un código en mi correo» (`/login/codigo`, `sitio.cuentas.crear_codigo(email, proposito="panel")`) para quien no tiene contraseña o la olvidó (`users.password_hash` puede ser `None`: entra solo con código). Lo que NO se comparte es la sesión: la de la web (`ipidet_web`) nunca abre el panel y un código pedido en la web no sirve en el panel (`proposito`). Tener cuenta de la web o ser socio no da acceso: solo una cuenta activa en Usuarios. Contraseñas de al menos `auth.MIN_CLAVE` caracteres. Cada ingreso queda en `users.ultimo_ingreso` e `ingresos` (últimos 20: fecha, IP, método); se ven en Usuarios y en Mi cuenta. Desactivar (`active: false`) quita el acceso sin borrar; siempre queda al menos un administrador activo (`auth._admins_activos`).

El admin inicial se crea automáticamente al startup si `users_col` está vacía y están definidos `ADMIN_EMAIL` y `ADMIN_PASSWORD` en el entorno.

---

## 15. Importación del padrón {#padron}

> **⚠️ DESTRUCTIVO:** Hace drop completo de `members` y `payments` antes de reimportar.

`import_padron.py` lee el Excel (columnas fijas del padrón IPIDET) y reimporta todo desde cero.

Ruta hardcodeada del Excel: `C:\Users\Juan\Downloads\PADRÓN - JULIO.xlsx`. Actualizar si cambia el archivo.

Normalización que aplica:
- `member_id` ← `"IPIDET-" + No_REGISTRO`. Sin número válido → `"IPIDET-?"`.
- Emails separados por `;` o `,` → array; el primero queda `principal: true`.
- Estado de pago desde texto libre: "PAGADO EY" → `estado: "pagado", empresa: "EY"`.
- Ubicaciones y títulos se normalizan a valores canónicos.

---

## 16. Decisiones de diseño relevantes {#diseno}

- **`_sync_estado_from_cuotas` nunca cambia a `"pagado"`:** Ese cambio es siempre manual. → ver sección 7.2 para la máquina de estados completa.
- **Soft delete en FAQs:** `active: false` desactiva sin borrar, para mantener historial de aprendizaje del agente.
- **Soft delete en comprobantes:** `estado: "anulado"` en lugar de borrar físicamente.
- **`wp_user_id` en members:** Vincula el socio con su usuario de WordPress. Se auto-asigna cuando WooCommerce envía un pedido con `customer_id` reconocido. También se puede setear manualmente desde `/sync-usuarios`.
- **`payments.num_comprobante` vs `payments.comprobante_id`:** `num_comprobante` es el número de texto para display (legacy, mantenido por compatibilidad). `comprobante_id` es la FK ObjectId a `comprobantes._id` — úsalo para joins. Ambos se escriben juntos. → ver R7 y sección 7.5.
- **FK pattern — comprobantes ↔ payments ↔ companies:** Todas las relaciones entre colecciones usan ObjectId FKs (`comprobante_id`, `empresa_id`, `payment_id`) almacenados como strings. Los campos de texto (`empresa_pagadora`, `num_comprobante`) se mantienen como fallback de display pero no deben usarse como join key.
- **Auto-resolución de `empresa_id`:** `update_payment` y `create_comprobante` resuelven `empresa_id` automáticamente cuando se pasa `empresa` (nombre). El llamador no necesita pasar `empresa_id` explícitamente.
- **`comprobante_id` debe pasarse explícitamente:** A diferencia de `empresa_id`, `comprobante_id` no se puede auto-resolver en el momento de escribir el pago (el comprobante se crea en la misma request). Orden obligatorio: (1) crear comprobante con `create_comprobante()` → obtener `comp_id`, (2) pasar `comp_id` a `update_payment()` o `update_cuota()`. → ver R7.
- **`sync_comprobante_to_payments` — fast vs slow path:** Si `items[].payment_id` + `items[].tipo_pago` presentes → FK directa O(1). Si no → inferencia por nombre de producto (frágil, solo para documentos históricos). El fast path es el único camino correcto para documentos nuevos.
- **Auto-sync en `update_comprobante`:** Editar un comprobante propaga los cambios a los `payments` vinculados automáticamente. No hay botón "Sincronizar" en la UI.
- **`migrate_fks.py` para datos históricos:** Backfill idempotente de todos los campos FK en documentos pre-existentes. Corre solo cuando hay datos sin migrar; no toca estados ni montos.
- **`certifi` en Atlas:** → ver R6.
- **Índices:** `db._ensure_indexes()` crea cada índice por separado al arrancar; si uno falla (por ejemplo el único de `publico.email` con duplicados), el aviso queda en el log y los demás se crean igual. Toda consulta nueva frecuente necesita su índice ahí. Solo se vuelven a crear cuando cambia la lista (huella en `config.indices_db`): un índice nuevo se agrega a la lista y se crea en el siguiente arranque.
- **Velocidad (2026-12-10):** Atlas está lejos del servidor y **cada consulta tarda ~0,2 s**, aunque traiga poco. Lo que hace lenta una pantalla es el número de consultas, no su tamaño. Reglas:
  - **Nunca una consulta por fila.** Para nombres de socios en una lista, `db._NombresSocios()` (trae todos en una sola consulta); para precios, `precio_lista_de_pago(p, cache)` con el mismo `cache` en toda la lista. Comprobantes pasó de 111 consultas (17 s) a pocas.
  - **Una lista nunca trae los XML** de los comprobantes (`db.SIN_XML`): eran 442 de sus 538 KB.
  - **Muchos registros de varias colecciones** (conciliar un mes): `webapp/bancos_lote.py` lee cada colección una vez y filtra en memoria.
  - **Una página, una lectura:** si dos funciones necesitan lo mismo (pagos del socio, sus comprobantes), se lee una vez y se pasa como argumento (ver `cuenta` en `sitio/rutas.py`).
  - **Conteos juntos:** varios `count_documents` de la misma colección van en un solo `aggregate` con `$group` y `$cond` (ver `get_publico_stats`).
  - **Nada que haga el backend detiene la pantalla de nadie** (pedido del usuario, 2026-12-31). Tres carriles:
    1. **Leer** (`def`): en paralelo. Rutas GET de solo lectura con `def`, no `async def`.
    2. **Guardar** (`async def`): `webapp/bucle.py` corre todas las rutas `async def` y las tareas del scheduler en su propio
       hilo, aparte del que atiende a los demás. Siguen de una en una **a propósito**: eso protege a las que revisan y luego
       escriben («¿ya tiene comprobante?» → crear; número siguiente; alta de socio) contra el doble clic. Una llamada externa
       lenta (Zoom, Drive, SUNAT, correo) dentro de una de ellas va con `await _en_hilo(...)`, para no frenar otros guardados.
    3. **Lo largo** (más de unos 3 s: revisar el correo, conciliar un archivo, rehacer borradores, envío masivo):
       `trabajos.lanzar(título, usuario, función, clave=…, enlace=…)` y se responde en el acto. La función devuelve el texto
       del resultado (o `(texto, enlace)`); `ValueError` = aviso para la persona; `clave` = no dos veces a la vez. El avance y el
       resultado salen en cualquier pantalla (`GET /api/estado`, el «pulso» de `ipidet.js`, que también refresca los
       contadores del menú: uno nuevo va en `app._CONTADORES`). El pulso nunca modifica la sesión.
  - **Varias lecturas en una pantalla: `paralelo.a_la_vez({...})`**, no en fila. En Bancos, `Lote.precargar`.
  - **Lotes grandes** (`config/coleccion.py`): la base entregaba 101 documentos por viaje; ahora una lista es un solo viaje.
  - **Catálogos y contadores** (`catalogos._cached`): pasado un minuto entregan lo que hay y releen aparte. Lo que decide una
    deuda o un cobro se pide con `al_dia=True`.
  - **Medir:** Salud → Servicios → Velocidad (`webapp/tiempos.py`) dice qué pantallas tardan más y si el servidor se detuvo.
  Pasar un POST a `def` solo si su escritura es atómica o tiene índice único que impida el duplicado.
  - **Estáticos:** `?v={{ v_estatico('archivo') }}` en las plantillas (`webapp/estaticos.py`): lo que llega con `?v=` se guarda un año en el navegador y la huella cambia sola con el archivo.
- **Expresiones regulares con datos de usuario:** siempre `re.escape(...)` (emails del portal, búsquedas). Sin escapar, un punto coincide con cualquier carácter y un «(» da error 500.
- **Correo de un socio:** siempre `db.correo_principal(socio)` (principal habilitado; si no, otro habilitado; nunca uno rebotado). No repetir la regla.
- **Espacio en la base** (2026-12-29): toda la plataforma ocupa unos 95 MB; casi todo son las imágenes de la página web (82 MB). Los Excel y PDF del banco **no se guardan**, solo sus filas (Bancos entero: ~1 MB). Un archivo que se guarde en la base se comprime antes; los documentos de egresos van al Drive.
- **Paginación por defecto:** `per_page=50` en `get_members`; `page_size=50` implícito en la mayoría de endpoints paginados. El parámetro se llama `page` (1-indexed).
- **Catálogos editables:** medios de pago, bancos, tipos de socio y de empresa, checklists de eventos, cargos del consejo y tratamiento por título están en la colección `config` y se editan en `/configuracion`. Un catálogo con `inicial` en `CATALOGOS` usa esos valores solo mientras no exista su documento (así uno nuevo funciona sin migración). → ver R10.
- **Período de trabajo:** `catalogos.get_periodo_actual()` usa el valor fijado en `/configuracion`; si no hay, el año en curso cuando ya tiene cobros y, si no, el último período con cobros. Así el cambio de año ocurre al generar los cobros del año nuevo.
- **Ver otro año no cambia el período de trabajo** (pedido del usuario, 2027-01-01: «no se ve el año 2025»): el 1 de enero la plataforma pasa sola al año nuevo si ya tiene cobros, y las pantallas que solo mostraban «este año y el anterior» perdían uno. Una pantalla con cifras de un año usa `catalogos.get_periodos_cobranza()` para ofrecerlos y `periodo_valido(anio)` para leer el elegido (Inicio, Cobranzas, padrón con su Excel y estadísticas). El período de trabajo lo siguen usando correos, página web y agente. Pruebas: `tests/test_elegir_anio.py`.
- **`fecha_pago` vs `fecha_emision` en comprobantes:** Son tres fechas distintas — `fecha_emision` (fecha del documento tributario), `fecha_pago` (fecha en que se recibió el dinero, puede ser anterior o posterior), `fecha_carga` (fecha de registro en la plataforma). El sync a `payments` usa `fecha_pago or fecha_emision` para rellenar la fecha del pago en cobranzas.
- **Vista de fraccionamientos agrupada por socio:** `fraccionamientos.html` usa `miembros` (no `fraccionamientos`) como variable principal. Cada socio aparece como cabecera `<tr>` de color gris que agrupa sus períodos fraccionados como sub-filas indentadas. El filtro de período es opcional (default vacío = todos). Los modales de cuotas se generan en un loop anidado `{% for m in miembros %}{% for f in m.fraccionamientos %}`. → Ver `get_fraccionamientos_agrupados()` y `_enrich_fracc_doc()`.
- **Recordatorios de fraccionamientos:** el correo lo arma `fraccionamiento._correo_recordatorio` (un correo por fraccionamiento, tono según el atraso: ≤ 7 días, 8–30, > 30; dice qué años cubre el plan). El modal lo muestra en `iframe srcdoc` con `sandbox` (sin scripts).
- **Filtros en encabezados de tabla (`publico.html`):** El patrón `<select name="X" @change="$refs.filterForm.submit()">` dentro de un `<th>` es parte del `<form method="get" x-ref="filterForm">` que envuelve toda la tabla. No usar sub-componentes Alpine.js para filtros en la misma tabla — perderían acceso a `$refs.filterForm`.

---

## 17. Público / Prospectos CRM {#publico}

`/publico` — CRM para personas que no son socios IPIDET pero están en el radar (leads de webinars, ferias, eventos, referidos).

### Flujo de estados

```
nuevo → interesado → postulante → convertido
                                    ↓
                              /members/{id}  (convert_prospecto_to_member)
```

`inactivo` = baja voluntaria o descarte. Estados y fuentes: `catalogos.ESTADOS_PUBLICO` / `FUENTES_PUBLICO`.

**Carga masiva:** `GET /publico/template-excel` (plantilla con hoja de instrucciones y listas de estados y títulos sacadas de la base) → `POST /publico/importar`. Columnas en `_COLUMNAS_PUBLICO` de `app.py`; el importador reconoce encabezados con tildes, sinónimos (`_ALIAS_COLUMNA_PUBLICO`) y el archivo de `GET /publico/export`, que usa las mismas columnas. Un email de socio (cualquiera de sus `emails`, `db.socios_por_email`) entra a Público marcado con `es_socio: true` y `member_id`, igual que los asistentes de Zoom, por importación o por «Nuevo»; nunca como postulante. Así Público sigue sirviendo para la asistencia a eventos de socios y no socios; el filtro «Solo prospectos» deja fuera a los socios. Los botones de la cabecera (`header_actions`) están fuera de todo `x-data`: abren los modales con `onclick="window.dispatchEvent(...)"`, no con `@click`.

**Escribir a Público:** solo desde Comunicaciones (modo Público); los botones de Público abren esa pantalla con el mismo segmento (`ciudad`, `titulo`, `fuente`, `tag` y los filtros de evento por URL).

**Un solo camino correo → Público → Postulantes:** `agente_correo.registrar_remitente(correo_id, usuario, datos, estado, tags, postular)` lo usan el agente (`matricular`) y los botones de la cola («Agregar a Público», «Pasar a Postulantes»). Orden: 1) socio o dirección de IPIDET no entra; 2) ficha de Público creada o completada (nunca pisa lo del equipo); 3) se le unen sus correos; 4) si quiere asociarse, `crear_postulacion` (convocatoria que corresponde, o suma el correo a la abierta). El estado «postulante» de Público lo pone solo una postulación abierta (con una abierta, el estado elegido a mano se ignora). Lo hecho queda en `correos.matriculado`.

**Desde la cola de correos:** el agente registra solo en Público a quien escribe una consulta (`catalogos.CATEGORIAS_PUBLICO_AUTO`: evento, admisión, consulta general) y no es socio ni posible socio (`agente_correo.matricular`, tras analizar cada correo; se apaga con `matricular_publico` en `/inbox/configuracion`). A una ficha existente solo le completa datos y suma etiquetas: nunca le cambia el estado. Si el correo es de admisión, además abre su postulación (sección 27). El resto se agrega a mano con «Agregar a Público» (`/inbox/{id}/publico` → `db.guardar_prospecto_desde_correo`), con fuente `correo`, los datos que el agente leyó en la firma (`correos.contacto`) y el estado sugerido por categoría (`catalogos.ESTADO_PUBLICO_POR_CATEGORIA`: admisión → postulante). Si la ficha ya existe por email solo completa campos vacíos y suma etiquetas. La ficha muestra «Correos que nos escribió». No aparece para correos automáticos, internos ni de proveedores.

### Segmentación comercial

`db.INTERES_PUBLICO` y `db.interes_prospecto(doc)` clasifican a cada persona por lo que hizo, calculado al consultar (sin campos extra): **caliente** = postulante, asistió a 2+ eventos o asistió a uno en los últimos 90 días; **tibio** = se inscribió a algún evento o está «interesado»; **frío** = el resto. `_build_prospectos_query` acepta además `interes`, `asistencias_min` y `actividad` («30»/«90»/«180» días con evento, «sin_180»). Público los muestra como filtros y por persona («2/3 eventos», último evento), con «Escribir a este segmento» que abre Comunicaciones con el mismo filtro.

**Comunicaciones:** en modo Público, por defecto **no incluye a quien ya es socio** (`es_socio=false`) y filtra por evento (asistieron / inscritos / no asistieron / no estuvieron), interés, asistencias y actividad; acepta esos filtros por URL (`?modo=publico&zoom_evento_id=…`). Para socios, `get_comunicacion_destinatarios(evento_id, evento_relacion)` filtra por su relación con un evento (`db.socios_de_evento`: inscritos de la plataforma y Zoom por `member_id`). La ficha del evento tiene «Seguimiento comercial» (`db.seguimiento_comercial_evento`) con un enlace por grupo.

### Colección `publico`

```
nombre          string
apellido        string
email           string    (único — upsert por email)
celular         string
titulo          string    mismo vocabulario controlado que members.titulo
empresa         string
ciudad          string
notas           string
fuente          string    catalogos.FUENTES_PUBLICO: "manual"|"excel"|"zoom"|"correo"|"portal"|"evento"|"referido"
fuente_detalle  string    detalle libre de la fuente
estado          string    "nuevo"|"interesado"|"postulante"|"convertido"|"inactivo"
es_socio        bool      True si ya fue convertido a member
tags            [string]  etiquetas libres
zoom_eventos    [{
                  evento_id:     string   ID del webinar Zoom
                  evento_titulo: string
                  evento_fecha:  string
                  asistio:       bool | null
                }]
historial_comunicaciones  [{asunto, plantilla_nombre, fecha}]
postulacion     {tipo_postulacion, notas_postulacion, fecha} | null
created_at      datetime
```

### Funciones clave en db.py

```python
get_prospectos(search, estado, ciudad, titulo, empresa, fuente,
               tags, es_socio, zoom_evento_ids, zoom_asistio, page) → (docs[], total)
get_prospectos_all(...)  → docs[]   # sin paginación, para campañas
get_prospecto(prospecto_id) → dict | None
create_prospecto(nombre, apellido, email, ...) → str
update_prospecto(prospecto_id, fields)
delete_prospecto(prospecto_id)
convert_prospecto_to_member(prospecto_id, periodo_actual) → member_id
upsert_prospectos_from_zoom(evento_id, evento_titulo, evento_fecha, registrantes[])
import_prospectos_bulk(rows[]) → {insertados, actualizados, sin_cambios, errores, detalle_errores}
  # por email; a una ficha existente solo le completa campos vacíos y le suma etiquetas (nunca borra)
get_all_tags() → [{tag, count}]
get_zoom_eventos_disponibles() → [{_id, titulo, fecha, count}]
```

### `zoom_asistio` — valores del filtro

| Valor | Comportamiento en MongoDB |
|-------|--------------------------|
| `""` | Sin filtro zoom |
| `"tiene"` | `zoom_eventos.0: {$exists: true}` — tiene al menos un webinar |
| `"true"` | `zoom_eventos: {$elemMatch: {asistio: true}}` |
| `"false"` | `zoom_eventos: {$elemMatch: {asistio: {$ne: true}}}` |
| `"excluir"` | `zoom_eventos: {$not: {$elemMatch: {}}}` — sin webinars |
| `"inscrito"` (con ids) | `zoom_eventos: {$elemMatch: {evento_id: {$in: ids}}}` |

### Integración con Zoom

`POST /eventos/{id}/sync-zoom` llama `zoom_client.get_webinar_registrants(webinar_id)` y luego `upsert_prospectos_from_zoom(...)`. Requiere que el evento tenga `zoom_webinar_id` guardado.

---

## 18. Redes Sociales {#redes}

`/redes` (`redes_dashboard.html`) muestra los seguidores de cada cuenta. «Posts» y «Cronograma» se quitaron (2026-12-31: nunca se usaron); sus direcciones llevan a `/redes`.

### Sincronización de métricas (`sync_redes.py`)

**Corre solo localmente**, no en Render. Usa Playwright con Brave para scrapear seguidores/vistas.

```bash
# Primera vez — inicia sesión manualmente en las redes
python sync_redes.py --setup

# Uso normal — sincroniza métricas
python sync_redes.py
```

El perfil del navegador se guarda en `chrome_profile_redes/`. La tarea se programa con Windows Task Scheduler (`setup_tarea_redes.bat`). Si LinkedIn pide iniciar sesión, el script lo avisa: hay que correr `--setup`.

### Funciones en db.py

```python
get_redes_cuentas(solo_activas=False) → list
create_red_cuenta(plataforma, nombre, url, handle) → str
save_red_metrica(cuenta_id, plataforma, seguidores, ...) → None
get_redes_metricas_latest() → list    # última métrica por cuenta
get_redes_metricas_historico() → dict # {cuenta_id: [metricas]}
```

---

## 19. Facturación electrónica SUNAT {#sunat}

`webapp/sunat_client.py` — cliente APISPERU para emitir boletas/facturas electrónicas (UBL 2.1) directamente a SUNAT.

### Dos caminos que conviven: plataforma y portal SOL

Decisión del usuario (2026-12-06): se sigue emitiendo por los dos lados, y cada comprobante dice por cuál (`origen_emision`, `catalogos.ORIGENES_EMISION`). Se elige al crearlo («¿Dónde se emite?» en el constructor de comprobantes) y se filtra en la lista («Emitido en»).

| | Plataforma (APISPERU) | Portal SOL |
|---|---|---|
| Series | `sunat_client.SERIES_PLATAFORMA` (B001, F001) y BC01, FC01 | E001, EB01 (las da SOL) |
| Número | Lo pone la plataforma al emitir (`_siguiente_numero_plataforma`); nunca se escribe | Se escribe el de SOL o llega con el XML. **Nunca** una serie de la plataforma (`_error_serie`: así se repitió F001-00001) |
| ¿Están todos? | **Obligatorio**: la numeración no puede tener huecos | No: solo lo que alguien registró |
| Pagos | Se marcan cuando SUNAT lo acepta (`_al_quedar_emitido`) | Al registrarlo con número o importar el XML |
| Anular | Nota de crédito, o baja si es factura de ≤ 7 días. «Anular» de la plataforma responde 409 | En SOL; aquí «Anular» pide motivo (`MOTIVOS_ANULAR_REGISTRO`) y efecto en el pago (`reemplazo` = sigue pagado sin comprobante; `devolucion` = vuelve a «debe») |
| Verificar | «Verificar en SUNAT» (`/sunat/verificar`) | — |

Un XML importado es SOL salvo que su serie sea de la plataforma. Solo se importan XML emitidos por el RUC de IPIDET (`IPIDET_RUC`).

### Flujo de emisión (plataforma)

1. Borrador con `origen_emision: "plataforma"` y sin número (constructor de Comprobantes → «Plataforma (SUNAT)»; al guardarlo se abre solo la ventana de envío).
2. `GET /api/sunat/preflight/{comp_id}` → valida y muestra el número **y la fecha (hoy)** que tendrá; la lista muestra «Al emitir» en la emisión de un borrador.
3. `POST /comprobantes/{id}/sunat/emitir` → asigna el siguiente número de la serie y la fecha de hoy, queda `sunat_estado: "enviando"` y envía. Aceptado (CDR 0 o ≥ 4000) → `emitido`, `estado: "emitido"` y recién ahí marca los pagos.
4. **Si se corta o SUNAT dice que ya lo tiene (1033):** consulta `/invoice/status` en el acto (`_verificar_en_sunat`). Si SUNAT lo tiene aceptado, queda emitido sin reenviar; si no se sabe, `por_verificar`: el número queda tomado (`get_ultimo_correlativo_info` lo cuenta), no se puede anular ni descartar, y el reintento pregunta a SUNAT antes de enviar. Nunca se concluye «no existe» por una respuesta ambigua.
5. `GET /comprobantes/{id}/pdf` → PDF local con `pdf_builder.py`.

**Ambiente:** lo decide el token de APISPERU, no `SUNAT_ENVIRONMENT`; ya no se guarda `sunat_ambiente`. `GET /companies` de APISPERU dice el ambiente, pero pide la cuenta (usuario y clave) y devuelve la clave SOL y el certificado: no se usa. Para saber si algo es real se consulta a SUNAT (la consulta siempre va a producción).

**Orden de compra** (`comprobantes.orden_compra`, 2026-12-15): el constructor la pide en facturas (opcional, máx. 20); va en el XML como `compra` del payload de APISPERU (Greenter → `cac:OrderReference`) y en el PDF. Una vez en SUNAT no se cambia. **Vista previa antes de emitir:** la ventana «Emitir a SUNAT» muestra el PDF (`/comprobantes/{id}/pdf?previa=1`) con el número y la fecha que tendrá al emitirlo hoy y la marca «VISTA PREVIA»; no guarda nada.

**Baja de factura** (`/comprobantes/{id}/sunat/anular`, JSON `{motivo, efecto}`): `fecGeneracion` = fecha de emisión de la factura, `fecComunicacion` = hoy, correlativo del día automático (RA-AAAAMMDD-N). SUNAT responde con un ticket (`sunat_baja`); la factura sigue vigente hasta que la consulta del ticket (en el acto y con «Consultar baja») dice aceptada. Rechazada → sigue vigente y se usa nota de crédito. Fuera de 7 días (`sunat_client.plazo_baja`) no se envía.

**Control:** `/comprobantes/numeracion` (`db.numeracion_por_serie`) muestra por serie los números que faltan y los repetidos; las de la plataforma desde el 1. En una serie de la plataforma solo cuenta lo que salió por la plataforma: lo registrado a mano con ese número va aparte («registrados a mano») y lo emitido en homologación se marca «de prueba». `/comprobantes/numeracion/serie` (`db.correlativo_de_serie`) lista cada número con su estado (vigente, anulado, dado de baja, con nota de crédito) y los que faltan.

**Un solo constructor** (`_comprobante_editor.html`, decisión del usuario 2026-12-13): crear y editar se hace en un panel dentro de Comprobantes, con la vista previa y el desglose para SOL, el DNI del destinatario, el comprador que no es socio, el descuento del socio (`/api/facturacion/precio-socio`), el vínculo con su pago (`/api/billing/find-payment`, solo para mostrarlo: el servidor lo resuelve igual), el crédito con cuotas, la fecha de pago y la edición. Guarda por `POST /comprobantes/add` y `POST /comprobantes/{id}/update` (el servidor no cambió). Se verificó que manda lo mismo que los dos constructores anteriores. Va en el bloque `fuera_del_contenido` de `base.html`: dentro de `#contenido` quedaría bajo el menú (su animación crea una capa propia). No volver a crear otra pantalla para armar comprobantes.

**Lo que debe el asociado, con un toque** (pedido del usuario, 2026-12-31; `webapp/por_facturar.py`, `GET /api/facturacion/por-facturar`): al elegir al asociado, «Qué paga» lista lo que debe de cada año con la cuota de su categoría («Cuota 2025 filial»), sus cuotas de fraccionamiento y saldos, y lo pagado sin comprobante. Cada opción trae `payment_id`, `tipo_pago` y `cuota_numero`: nada se deduce ni viene marcado. Lo que ya tiene borrador o comprobante, o un pago web por verificar, sale sin poder elegirse y dice por qué. Solo lee. Pruebas: `tests/test_por_facturar.py`.

**En el celular** (mismo pedido): el constructor ocupa la pantalla con el total y el botón fijos abajo; la vista previa y los filtros van plegados; la lista es la misma tabla en tarjetas (`tabla-tarjetas`, cada `td` con `data-c`: una columna nueva necesita el suyo en `ipidet.css`) y el menú «⋯» sube desde abajo. Registro de ventas, Importar XML y Exportar mes van al final de la lista. Toda ventana de Comprobantes usa `ventana` (R11) y va en `fuera_del_contenido`.

**Línea de un fraccionamiento:** el constructor pregunta qué cuota paga (`db.cuotas_por_facturar`); la elige la persona y queda ligada con `payment_id` + `cuota_numero`. Nunca se deduce (R8).

**Dónde se emite:** un comprobante nuevo nace en «Plataforma (SUNAT)»; el portal SOL se elige a mano (pedido del usuario, 2026-12-26). Los productos de ingreso llevan código `INGRESO` / `INGRESO-F` (`db._codigo_sunat_para_producto`): un tipo de producto nuevo que se facture necesita su código ahí.

**La tabla de la lista** (rediseño pedido por el usuario, 2026-12-15: «más ordenado y vistoso, sin restar funciones»): 10 columnas — Comprobante (N.º, tipo y dónde se emitió), Cliente (empresa o persona y **todos** sus socios, con los admitidos aún sin alta: `db.poner_postulantes`), **Emisión**, **Pago** (ordenables; `sort_by=fecha_pago`), Forma de pago (contado o crédito con cuotas pagadas y **vence** — el vencimiento solo existe al crédito —, y la OC), Monto (+IGV), Estado (documento, SUNAT y NC en una columna), **Banco** (`bancos.estado_cobro`: Conciliado con fecha y banco, Por cobrar, Fuera del banco, Sin depósito, Sin estado de cuenta; los mismos grupos que Bancos → Comprobantes y banco) y Acciones: un botón con texto según el caso (Emitir / Cobrar cuota / PDF) y el resto en el menú «⋯» agrupado (Ver y enviar · SUNAT · Corregir · Anular), fijo en pantalla para que la tabla no lo corte. Toda acción nueva de una fila va en ese menú.

**Método de pago en la lista** (pedido del usuario, 2026-12-23): la columna «Forma y método de pago» y el filtro «Método de pago» (`medio`, opciones = catálogo + valores antiguos; «Sin método») usan `db.medios_por_fk`: el `medio_pago` del comprobante o, si no tiene, el de los pagos que salda por FK (cuota o parcial por su número), con una consulta para toda la lista. `create_comprobante` guarda ese método si no lo traen; `forma_pago.fecha_y_medio` usa la misma función.

**Borradores primero** (pedido del usuario, 2026-12-23: «no lo encuentro»): un borrador no tiene número ni fecha de emisión, así que `get_comprobantes_unified` los pone siempre arriba; el filtro Estado tiene «Borradores (sin emitir)» (`estado=borradores`) y la búsqueda acepta el N.º IPIDET-…. `?ver=<id>` abre ese comprobante en el constructor (debe estar en la página). «Preparar borrador» en Pagos web lleva directo ahí (`/comprobantes?estado=borradores&ver=…`), y el pago muestra «Abrir borrador».

**Líneas completas en todo borrador** (pedido del usuario, 2026-12-23: «corregido desde raíz»): `db.completar_lineas` (lo llaman `create_comprobante` y `update_comprobante`) pone a cada línea su `producto_id` (por FK del pago que salda) y su `codigo_sunat` (por FK del producto), sin pisar lo que trae ni adivinar por nombre. Así un borrador de la página web, Cobranzas o Fraccionamientos queda igual que uno del constructor. El constructor reconoce el producto por `producto_id` (el nombre solo para documentos antiguos) y un borrador sin número abre con la fecha de hoy. `migrate_borradores_lineas.py` completó los borradores que ya existían.

**Consulta de RUC y DNI** (`webapp/consulta_documento.py`, `POST /api/facturacion/consulta`, 2026-12-23): en el constructor, el RUC de «Nueva empresa» trae razón social, dirección, estado y condición (aviso ámbar si no está ACTIVO y HABIDO), y el DNI de quien no es socio trae su nombre (si es de un socio, lo dice). Mira primero Empresas y el padrón; el RUC se recuerda 15 días (`consultas_ruc`), el DNI no se guarda. Solo propone: no pisa lo escrito y lo llenado solo se borra al cambiar el número. Servicio `dniruc.apisperu.com` con su propio token (`APISPERU_DNIRUC_TOKEN`), en la cabecera; plan gratuito de 1000 consultas al mes. No emite nada: no confundir con `/send`. También la usan **Proveedores** de Egresos (`POST /egresos/api/consulta`: nombre por RUC, o por DNI si es persona) y la **página web** (`POST /web/api/ruc`, en la página de pago y en Mis datos: razón social y dirección de la factura). En la web solo RUC, nunca DNI (serviría para averiguar nombres), con cuenta, 10 por hora por persona y 100 al día en total, para no agotar el plan que comparte con el panel; sin respuesta, se escribe a mano.

**El nombre de una boleta es el de su DNI** (pedido del usuario, 2026-12-25: salió una con los apellidos mal): `consulta_documento.revisar_nombre` compara el nombre con el oficial (SUNAT no lo pone por el DNI: imprime el que mandamos). Si es la misma persona escrita distinto, la boleta **sale sola con el nombre de su DNI** (`con_nombre_del_dni`: vista previa, revisión y emisión; la ventana lo avisa); si el DNI es de otra persona, no se emite hasta corregirlo. Sin servicio, solo advierte. En el constructor, el DNI de quien no es socio pone su nombre aunque ya hubiera otro (también al venir de Postulantes). Al dar de alta a un postulante, sus nombres y apellidos salen de su DNI (`app._nombre_oficial_de_postulante`). **Lo mismo con la factura y su RUC** (`con_razon_social_del_ruc`): sale con la razón social oficial, guardada en `comprobantes.razon_social` (lo que recibe SUNAT y lo que imprime el PDF; antes el PDF podía mostrar el nombre comercial); si el RUC es de otra empresa no se emite, y avisa si no está ACTIVO y HABIDO. Al quedar emitida, Empresas se completa con razón social oficial, dirección y RUC si faltaban; el nombre comercial no se toca. **La boleta completa la ficha** (pedido del usuario, 2026-12-25): al quedar emitida (plataforma, SOL o XML), su DNI pasa a la ficha del asociado a cuyo nombre sale (`destinatario_id`) si no lo tenía; nunca reemplaza uno ni pone el de otra persona (`consulta_documento.completar_ficha`, deja comentario en la ficha). PDF y correo muestran el nombre con que se emitió. Si el correo automático falla tras emitir, se avisa.

**La lista se actualiza sola:** tras emitir, anular, verificar o registrar un cobro, `comprobantes.html` llama a `actualizarListaComprobantes()`, que trae la página con los mismos filtros y reemplaza solo `#comprobantes-lista` (contadores, tabla y paginación); los modales quedan abiertos y Alpine inicia las filas nuevas. No usar `location.reload()` ahí. `?emitir=<id>` abre la emisión una sola vez y se quita de la dirección (antes la recarga lo volvía a abrir).

**Un pago, un comprobante:** `db.pagos_ya_facturados(items)` (por FK, R8) impide crear o emitir un comprobante para un pago o cuota que ya tiene otro comprobante o un borrador (`/comprobantes/add` → 409; emitir y preflight lo bloquean). Al importar un XML ya registrado, el borrador de ese mismo documento (sus pagos ya los cobra ese comprobante) se descarta solo (`_unir_borrador_de_duplicado`); si solo se parece, se avisa. `borradores_ya_emitidos` detecta primero por FK.

**Consulta a SUNAT:** `/invoice/status` y `/voided/status` piden `ruc` (sin él APISPERU responde 404 «Empresa no encontrada»). Código `0127` = SUNAT no tiene ese comprobante (`existe: False`); no cambia el estado de uno por verificar. El registro de ventas (`db.registro_ventas`) sale de `tributos.resumen` (R14): las notas restan y lo anulado va en cero.

### Pre-comprobantes (importación XML)

`POST /comprobantes/import-xml` — importa un XML de comprobante ya emitido externamente (ej. factura de empresa pagadora). El `xml_parser.py` extrae número, tipo, fechas, RUC, montos, la **forma de pago** (`cac:PaymentTerms` «FormaPago»: Contado, o Credito con su monto pendiente y cada «Cuota00N» con monto y vencimiento), la orden de compra (`cac:OrderReference`) y las observaciones (`cbc:Note`, sin el monto en letras). Al crédito, el comprobante se guarda con `cuotas_credito`, `fecha_vencimiento` y `estado_credito: pendiente`, y sus pagos pasan a «debe» a cargo de la empresa (`sync_comp_credito_to_payments`), igual que al registrarlo a mano (`_credito_del_xml`). Un XML duplicado no cambia el registro: si dice crédito y el registro figura al contado, el resultado lo avisa para corregirlo a mano (2026-12-15). Se crea con estado `"pre_registrado"`. Luego se completa la vinculación con los pagos editándolo en Comprobantes.

### IGV

- **De dónde sale:** línea → producto (`productos.tipo_afectacion`) → tipo de venta (`config.facturacion.afectacion_por_tipo`). La tasa está en `config.facturacion.tasa_igv`.
- **Emisión con IGV:** `config.facturacion.emitir_gravados` nace apagado. Lo habilita un administrador cuando el contador revisó una prueba: el ambiente (beta o producción) lo fija el token de APISPERU, no `SUNAT_ENVIRONMENT`. Apagado, se prepara, se imprime, se emite en SOL y se importa el XML.
- **Bloqueos de `validate_comprobante`:** IGV sin definir, líneas que no suman el total, boleta de más de S/ 700 sin DNI y factura con IGV de más de S/ 700 (posible detracción, que no se informa).
- **Respuesta de SUNAT:** código del CDR 0 o ≥ 4000 = aceptado; de 100 a 3999 = excepción o rechazo. `success` de APISPERU no significa aceptado.
- **Permiso:** toda escritura en `/comprobantes` (registrar, editar, emitir, anular) pide `billing`. Ver es libre.
- **Borradores:** un `pre_registrado` nunca marca pagos, tampoco en los backfills de arranque.
- **XML:** `LineExtensionAmount` viene sin IGV; el parser guarda la línea con IGV.
- **Nota de crédito:** repite afectación y tasa del original (`tributos.lineas_de_nota`).

### Correlativo automático

`get_ultimo_correlativo_info(serie)` — busca el último número usado en una serie (B001, F001, etc.): los que pasaron por APISPERU (también `enviando`, `error` y `por_verificar`: ese número puede existir en SUNAT) **y** los registrados (sin anulados ni borradores). `db.numero_ocupado(tipo, numero)` impide registrar o editar un comprobante con un número que ya tiene otro vigente del mismo tipo (409). `GET /api/sunat/siguiente-correlativo` devuelve el siguiente disponible. Las notas de crédito llevan numeración aparte (`get_ultimo_correlativo_emitido_nc`, series BC01 / FC01).

### Notas de crédito

Una nota es un comprobante con `tipo: "nota_credito"` y FK `doc_ref_id` al comprobante que modifica (`doc_ref_numero`, `doc_ref_tipo`), con `motivo_codigo` (catálogo 09 de SUNAT, `catalogos.MOTIVOS_NOTA_CREDITO`), `motivo`, `monto_total`, `lineas_ref` (posiciones de las líneas del original que afecta; null = todas), `efecto_pago`, `pagos_afectados[]`, `origen` (manual | sunat | xml) y, si salió por APISPERU, los campos `sunat_*`. Sus `items` son solo descriptivos (sin `payment_id`).

- **Efecto en la cobranza (`catalogos.EFECTOS_NOTA_CREDITO`), siempre lo elige el equipo:** `devolucion` (el pago vuelve a «debe», sin fecha ni comprobante), `reemplazo` (sigue pagado, sin comprobante, para emitir el correcto) o `ninguno`. Se aplica solo a los pagos de las líneas elegidas, por FK (R8), con `_desvincular_pagos`, y marca esas líneas del original con `nc_id`.
- **Altas:** `POST /comprobantes/{id}/nota-credito` con `modo` «manual» (emitida en el portal SOL, se registra con su número) o «sunat» (la plataforma la emite por APISPERU; solo si el original salió por aquí). `registrar_nota_credito` valida motivo, monto ≤ saldo y número único.
- **XML:** `xml_parser` reconoce `CreditNote` (y rechaza `DebitNote`). La nota importada queda con efecto por definir («Definir efecto» → `POST /comprobantes/{id}/nota-credito/efecto`, una sola vez); si su comprobante aún no está, se une sola al importarlo (`vincular_notas_pendientes`). Los duplicados se comparan por número **y** tipo: en la serie E001 una nota y una factura pueden tener el mismo número.
- **Quitar una nota** (`anular_nota_credito`) recalcula el original pero no restaura pagos: eso se corrige en Cobranzas.
- **Baja de factura**: ver «Flujo de emisión». Solo facturas de la plataforma; conserva el XML y aplica a los pagos el efecto elegido cuando SUNAT acepta. Una boleta se anula con nota de crédito motivo 01.

---

## 20. Zoom {#zoom}

`webapp/zoom_client.py` — Server-to-Server OAuth. Token expira cada hora y se re-obtiene automáticamente.

### Variables de entorno necesarias

`ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET`

### Funciones del cliente

```python
get_webinars(page_size=100) → list         # lista webinars de la cuenta
get_webinar(webinar_id) → dict             # detalle de un webinar
get_webinar_registrants(webinar_id) → list # registrantes (nombre, email, ¿asistió?)
```

### Integración con eventos y prospectos

- `GET /api/zoom/webinars` — devuelve webinars activos para el selector en eventos.
- `POST /eventos/{id}/sync-zoom` — sincroniza registrantes del webinar vinculado al evento; hace upsert en `publico` y marca asistencia.
- Los eventos pueden almacenar `zoom_webinar_id` y `zoom_webinar_url`.

---

### Fraccionamiento (`webapp/fraccionamiento.py`, decisiones del usuario 2026-12-20)
Plan con total fijo = `monto_a_cobrar` del pago, en 2 o 3 cuotas iguales (`config.fraccionamiento_config`: max_cuotas, min_cuotas, tipos_producto = solo la cuota anual de Lima). `crear_plan` es el único camino (panel: «Pagar en cuotas» en la ventana del pago, con vista previa; web: Mi cuenta → Cuotas → «N cuotas de S/ X», solo el período actual); `deshacer_plan` lo quita mientras ninguna cuota se haya pagado ni facturado. `add_cuota`/`add_cuotas_batch` rechazan pasar el tope o el total. Cada cuota se cobra con su comprobante, en el constructor. En la web una cuota de fraccionamiento se paga con tarjeta (decisión del usuario, 2026-12-27), depósito o transferencia (`medio_permitido_web`). WooCommerce (se retira, pero aún recibe pagos): un pago de cuota marca la siguiente cuota pendiente del mismo monto en vez de agregar otra; si no coincide, la agrega con `revisar`. **Recordatorios al socio: siempre con aprobación** (decisión del usuario, 2026-12-22: «yo manualmente tengo que aprobar el envío y poder ver qué se les enviaría»). No hay envío automático ni interruptor para encenderlo: no agregarlo. Botón «Recordatorios» → `fraccionamiento.propuestas_recordatorio()`: un correo por fraccionamiento con sus cuotas pendientes vencidas o que vencen en `config.fraccionamiento_config.dias_antes` días (editable en la misma pantalla), el correo exacto (`_correo_recordatorio`), el destinatario y cuándo se avisó cada cuota (`cuotas[].avisado_el`). Nada viene marcado; el equipo marca, ve el correo y confirma. `enviar_recordatorios(payment_ids)` envía solo esos, con el mismo contenido, marca `avisado_el` y deja constancia en `payments.recordatorios` [{fecha, usuario, email, cuotas, asunto}]. Nunca a una deuda a cargo de su empresa.

**Acuerdos de pago de varios años** (decisión del usuario, 2026-12-22; pocos casos heredados, no se crean desde pantalla): la plataforma no tiene años anteriores a 2025, así que el acuerdo se guarda en el pago del **último año que cubre** con todas sus cuotas reales (el socio ve «cuota 7 de 9»), `monto_objetivo` = total acordado y `acuerdo` = {cubre: [{periodo, monto, payment_id?}] en orden del más antiguo al más nuevo, nota, registrado_por}. Los años anteriores a la plataforma van solo como `periodo` + `monto` (sin `payment_id`). Cada otro año de la plataforma que cubre lleva `en_acuerdo` = FK al pago del acuerdo, no tiene cuotas propias, no sale aparte en Fraccionamientos ni se cobra en Mi cuenta (saldo 0) y pasa a «pagado» solo (`db._sync_acuerdo`) cuando lo cobrado alcanza su parte. El tope de cuotas (`max_cuotas`) no aplica a un acuerdo; el total sí. `fraccionamiento.descripcion_plan` da «cuotas 2023, 2024 y 2025» para correos y la página web. Los acuerdos vigentes se cargaron una vez con lo pactado por correo (script fuera del repositorio: tiene datos de socios); un año que no entra en el acuerdo se cobra aparte.

### Un pago, un recorrido (`webapp/recorrido.py`, pedido del usuario, 2026-12-31: «quiero todo, como un ecosistema… e incluso el frontend»)

Cobranzas, Fraccionamientos, «Sin comprobante», la ficha del socio y «Qué toca hoy» leen lo mismo: `recorrido.de_pagos` calcula, solo por FK, en qué paso está cada pago (**pago → comprobante → banco**), cada una de sus partes (pago completo, cuota o pago a cuenta) y qué sigue. Nada se guarda.
- **Un pago se registra en un solo lugar: el constructor de Comprobantes.** Las demás pantallas lo abren ya lleno con `por_facturar.enlace(clave, …)` → `/comprobantes?nuevo=1&cobrar=<payment_id>-<principal|cuota|parcial>[-n][,…]` (`&parte=100` = pagó solo una parte). No volver a poner formularios de «marcar pagado» ni a escribir el número a mano en otra pantalla. Por eso cobrar una cuota pide permiso de Cobranzas; armar el plan, el de Fraccionamientos.
- **Pago a cuenta:** su línea lleva `tipo_pago: "parcial"`; con `cuota_numero` liga el pago a cuenta que ya existe (no agrega otro).
- **La ventana del pago** (`_pago_modal.html`, evento `pago-abrir` {id, seccion} o `?pago=<id>`): recorrido, registrar, pagar una parte, armar o quitar cuotas, descuento y «Corregir datos a mano» (solo para arreglar, exonerar o dejar de cobrar; manda solo lo que cambió).
- **«Qué toca hoy»** (`recorrido.tablero`): cada línea abre exactamente lo que cuenta y solo se ve con permiso de esa sección. Comprobantes y banco se miran desde `recorrido.INICIO` (nov. 2026); lo anterior se ve en «Ver los anteriores», sin pedir que se corrija.
- **Mi cuenta** muestra cuánto debe, el próximo vencimiento y su plan de cuotas completo.
- Pruebas: `tests/test_recorrido.py`, `tests/test_por_facturar.py`.

## 21. Comunicaciones: un solo envío {#campanias}

Pedido del usuario (2026-12-31): «Comunicaciones y campañas deberían de ser una sola… muy poco intuitiva». Ya no hay campañas por lotes: `/comunicaciones` tiene cuatro pestañas (Nuevo envío, Enviados y programados, Plantillas, Correos que rebotan) y el envío se hace en tres pasos: a quién, mensaje, revisar y enviar.

- **Sale en segundo plano** (2026-12-31): `envios.enviar_ahora` guarda el envío en `comunicaciones_programadas` con estado `enviando` y anota cada 10 correos hasta dónde va (`avance`, `latido`). Si el servidor se reinicia a la mitad, queda `interrumpido`, con constancia de a quiénes salió, y **no se retoma solo**: se reenvía saltando a quien ya lo recibió. Un programado se toma una sola vez (`tomar_envio_programado`).
- **Un solo motor, `webapp/envios.py`:** lo usan enviar ahora, programar y ejecutar lo programado (`validar` → `armar` → `enviar`; `programar`; `ejecutar_programado`). No volver a armar correos masivos en otra parte.
- **Nadie recibe dos veces:** `sin_repetidos` quita correos repetidos y la pantalla usa `ya_recibieron` para saltar a quien ya recibió ese mensaje. Un `x-init="init()"` junto a `x-data` duplicaba el botón de enviar: Alpine ya llama solo a `init()`; nunca ponerlo.
- **Repartir en varios días** (`por_dia`): cada día es un programado con el mismo `grupo`, `parte` y `partes`; «Cancelar todos los días» = `?grupo=1`. Sirve para el límite diario de Brevo.
- Un programado conserva adjuntos, copia, formato y evento, y al salir revisa de nuevo quién puede recibirlo (retirados, `sin_avisos`, ya sin deuda). La hora que se escribe es siempre la de Perú (`fecha_peru`; la convierte el servidor, nunca el navegador: pedido del usuario, 2026-12-31) y se guarda en UTC; en pantalla, `| fecha_hora`.
- Cada envío lleva una `etiqueta` en Brevo: así se sabe cuántos lo abrieron (`marketing.lectura_de`), y `evento_id` cuando habla de un evento.
- **Sigue saliendo solo lo que una persona aprueba** (`comunicaciones.enviar`).

### Eventos de punta a punta (`webapp/evento_resumen.py`)

- Resumen: lo que falta (cada pendiente lleva a su parte), inscritos sin repetir, correos enviados sobre él (`comunicaciones.evento_id`), cobrado en la página web y gastos (`egresos.evento_id`, solo con permiso de Egresos).
- `mensaje(ev, tipo, publico)` escribe invitación, recordatorio, gracias o grabación con la ficha. Nunca el enlace de Zoom ni expositores sin confirmar; lo que falta queda en `[COMPLETAR]`, que impide enviar.
- `duplicar` no copia inscritos, expositores, flyer ni enlaces, y nace sin publicar.
- Las partes de la ficha se abren con `#resumen|datos|web|inscritos|difusion|despues` y también con `#grabacion`, `#expositores`. Una sección nueva de la ficha va dentro de una parte.

### Marketing (`webapp/marketing.py`)

Lo que muestra sirve para actuar: a quién conviene escribir (abre Comunicaciones con ese grupo), cuántos pasan de contacto a asociado, cómo llegaron, alcance, correos y eventos que trajeron gente. Sin cifras de deuda (están en Cobranzas). Pruebas: `tests/test_difusion.py`.

---

## 22. Plantillas de email guardadas {#plantillas}

Las plantillas se almacenan en MongoDB (colección interna de `comunicaciones_col` o dedicada) y se reutilizan en Comunicaciones.

```python
get_plantillas(tipo="") → list            # tipo: "socios" | "publico" | ""
create_plantilla(nombre, asunto, cuerpo, tipo) → str
update_plantilla(plantilla_id, ...)
delete_plantilla(plantilla_id)
_seed_plantillas()                         # seed inicial en startup
```

Rutas: `GET/POST /api/plantillas`, `POST /api/plantillas/{id}/update`, `POST /api/plantillas/{id}/delete`.

### Variables de las comunicaciones a socios (`webapp/variables_correo.py`)

Un solo lugar para las `{{variables}}` del envío directo y los envíos programados. Los valores salen de la base al enviar (R10): `nombre_corto`, `tratamiento`, `nombres`, `apellidos`, `numero_registro`, `periodo` (el del filtro), `monto` (lo que debe de ese período), `periodos_adeudados`, `deuda_total`, `medios_pago` (catálogo), `org_email`, `org_telefono`, `org_web`, `firmante`, `firmante_cargo`. La lista (`VARIABLES`) se muestra en la pantalla para insertarlas. La deuda se calcula con `saldo_de_pago()`: precio del producto (FK `producto_id`), lo que falta de un parcial o las cuotas pendientes de un fraccionamiento.

- **No se avisa una deuda a quien no la tiene:** si el mensaje usa `monto`, `periodos_adeudados` o `deuda_total`, el envío y la programación se rechazan cuando algún destinatario no debe (`sin_deuda`). En los programados, quien pagó después queda sin envío.
- **`[COMPLETAR: …]`** (por ejemplo la fecha límite) bloquea el envío hasta reemplazarlo; la prueba sí sale.
- La vista previa y la prueba usan los datos reales de un destinatario seleccionado.
- **«¿Cómo pagar?»** (pedido del usuario, 2026-12-31): un recuadro por forma de pago, con cada dato en su fila y el titular una sola vez (`variables_correo._cuentas_html`, también en `{{cuentas_pago}}`). Las cuentas se leen solo con `pagos.datos_cuentas()`. El marco de todo correo (`mailer._base_html`) se adapta al celular: no volver a un ancho fijo.
- **Plantillas de cobranza** (`origen: plantillas_cobranza`, `version: 2` desde `migrate_cobranza.py`): 1 cuota del nuevo período, 2 recordatorio, 3 cuota vencida, 4 último aviso (pérdida de la condición, Estatuto art. 13 b), 4B retiro del padrón (despedida: urgente, solo con las consecuencias que comunicó la Carta Circular 001 —condición de asociado, zona de asociados, tarifas, constancias, aviso a la IFA—; fecha de retiro con `[COMPLETAR]`, firma de Administración), 5 estado de cuenta (todo lo que debe), 6 propuesta de fraccionamiento y 7 gracias. Usan `{{detalle_deuda}}` y `{{como_pagar}}`: nunca montos ni cuentas escritos. Piden escribir a `{{org_email}}`, no «responder este correo», porque el pie puede decir que no se responda. Una plantilla editada por el equipo no se reemplaza.
- **Variables de deuda** (todas salen de `cobranza.cartera`, la misma cuenta que muestran Cobranzas y la ficha): `monto` (período elegido), `periodos_adeudados`, `deuda_total`, `deuda_vencida` (sin cuotas de fraccionamiento que aún no vencen), `detalle_deuda` (tabla período por período con sus cuotas vencidas y la próxima), `como_pagar` (botón «Ver y pagar mi deuda» → `/web/cuenta#cuotas` si la página web está publicada, las cuentas de IPIDET si están cargadas —si no, pide escribir— y cómo enviar la constancia) y `enlace_pago`. Un mensaje que usa una variable de deuda es de cobranza (`VARS_DE_DEUDA`).

### Cobranza (`webapp/cobranza.py`, decisión del usuario 2026-12-22: «repotenciar las cobranzas, cobrar todo lo que nos deben»)

- **Cartera** (`cartera(member_ids)`): por socio, cada período con saldo (`saldo_de_pago`), lo **exigible** (cuota completa o cuotas de fraccionamiento vencidas) y lo que aún no vence. Tres consultas para toda la lista. La usan las variables de los correos, los segmentos, la ficha del socio («Debe S/ X», con «Enviar estado de cuenta») y `/api/cobranza/socio/{id}`.
- **Comunicaciones → modo «Cobranza»**: tablero (por cobrar, vencido, por período), segmentos (`SEGMENTOS`: todos, deben **solo** la cuota del período de trabajo, deben la cuota del período de trabajo con o sin años anteriores, años anteriores, dos años o más) con su plantilla sugerida, «no repetir a quien recibió una cobranza hace menos de N días» (por defecto 7; cuenta también los recordatorios aprobados en Fraccionamientos, `payments.recordatorios`) y monto mínimo. **Nunca se le escribe** (y se cuenta en pantalla): deuda a cargo de su empresa, pago web por verificar, fraccionamiento al día (sus cuotas se recuerdan en Fraccionamientos), sin correo habilitado o excluido de comunicaciones. La lista de destinatarios muestra lo vencido, los períodos y la última cobranza de cada uno, con «Ver el correo que recibiría» (vista previa con sus datos reales). Enlaces: Cobranzas → «Escribir a los que deben» (`/comunicaciones?modo=cobranza`), `?segmento=` y `?plantilla=<key>`.
- **Datos por completar**: cada `[COMPLETAR: …]` distinto del asunto y del mensaje aparece como un campo («fecha …» = calendario, se escribe «15 de enero de 2027»); «Aplicar» lo reemplaza en todo el correo. Mientras quede uno, no se envía.
- **Vista previa siempre con datos reales**: sin destinatarios elegidos usa un socio real con deuda (`app._socio_de_ejemplo`, el que más debe) y lo dice; también muestra el asunto ya reemplazado. Nunca etiquetas «variable» en modo socios.
- **Resultados**: cada envío de cobranza (`es_de_cobranza`: modo Cobranza, variables de deuda o plantilla de cobranza) queda con `comunicaciones.cobranza: True` y `deuda_al_enviar` {member_id: deuda} (`save_comunicacion_log`). El tablero muestra de los últimos envíos cuántos ya pagaron y cuánto se recuperó (los envíos antiguos sin foto solo cuentan quién ya no debe el período del filtro).
- **Sin envío automático**: el antiguo `scheduler.run_scheduler` (recordatorio de cuota cada N horas con `SCHEDULER_ENABLED`) se eliminó; las variables `SCHEDULER_*` de `config/settings.py` ya no se usan. Todo aviso de cobro lo aprueba una persona (Comunicaciones, programados o Fraccionamientos). No volver a agregar envíos automáticos de cobranza.
- **Pendiente del equipo**: cargar las cuentas de IPIDET (IPIDET y consejo → Cuentas, o Sitio web → Medios de pago) para que `{{como_pagar}}` y la página web muestren dónde depositar.

---

## 23. Constancias de membresía {#constancias}

`webapp/constancia.py` — genera constancias en PDF (fpdf2) que acreditan la membresía activa del socio.

- `POST /members/{id}/constancia/enviar` — genera el PDF y lo envía por email al socio, **siempre con copia** a `catalogos.copia_constancias()` (el correo de IPIDET y consejo, hoy administracion@; decisión del usuario, 2026-12-14). Sin ese correo no se envía.
- **Un solo camino:** `constancia.generar_de_socio(member_id, tratamiento)` arma el PDF con la fecha de hoy; lo usan el panel (para enviarlo) y la página web (Mi cuenta → Constancias: `POST /web/api/constancia` → `/web/constancia/{senor|senora}.pdf`, solo socios activos). **No hay historial de constancias** (decisión del usuario, 2026-11-29): no se guardan ni se listan.

---

## 24. IA Tareas {#ia-tareas}

Lista de tareas internas para el agente IA. Visible en `/pendientes` (misma pantalla) o vía API.

```python
get_ia_tareas(solo_pendientes=False) → list
create_ia_tarea(texto) → str
update_ia_tarea(tarea_id, texto, estado, ...)
toggle_ia_tarea_stand_by(tarea_id)   # alterna estado stand-by
delete_ia_tarea(tarea_id)
```

Rutas: `GET /api/ia-tareas`, `POST /ia-tareas/add`, `POST /ia-tareas/{id}/estado`, `POST /ia-tareas/{id}/update`, `POST /ia-tareas/{id}/stand-by`, `POST /ia-tareas/{id}/delete`.

### Pregúntale a la IA (Inicio, `webapp/asistente.py`, pedido del usuario, 2026-12-26)

Caja de chat en el Inicio para el equipo directivo (`_asistente.html`; `GET` y `POST /api/asistente`). Usa la API de pago
(modelo del agente de correos, ≈ US$ 0,001 por pregunta): es la excepción que pidió el usuario a «la API solo para correos».
- **Solo lee.** Reutiliza `agente_consultas.HERRAMIENTAS_LECTURA` y suma resúmenes propios (caja, cobranza, egresos, ventas,
  socios, eventos, postulantes). Nunca envía ni cambia nada, ni muestra DNI.
- **Cada quien recibe solo lo de sus secciones:** `PERMISO` (herramienta → secciones). Una herramienta nueva entra ahí; si
  falta permiso, la IA lo dice en vez de responder a medias.
- **Quién la ve:** administradores, quien ocupa hoy un cargo del consejo (automático en `auth.acceso`, se pierde con el cargo)
  y quien tenga la sección `asistente` en Usuarios. Además necesita ver el Inicio.
- Topes en `config.asistente_config` (40 preguntas al día por persona, 150 en total). Pruebas: `tests/test_asistente.py`.

---

## 25. Alianzas {#alianzas}

`/alianzas` propone instituciones para posibles alianzas y sustenta cada una: por qué es importante y por qué sería estratégica.

### Las búsquedas no usan la API

Por decisión del usuario, las búsquedas de alianzas y ponentes **no corren en el servidor ni usan `ANTHROPIC_API_KEY`**. Se hacen en momentos puntuales, desde Claude Code en la computadora del equipo, con la suscripción. La API queda solo para el agente de correos. No vuelvas a agregar búsquedas automáticas ni botones que llamen a la API.

- **Comandos:** `/buscar-alianzas [enfoque]` y `/buscar-ponentes [evento]`, en `.claude/skills/`. Tienen las instrucciones de búsqueda y el formato JSON del resultado.
- **Puente con la plataforma:** `investigacion.py contexto …` entrega lo que se debe buscar, con datos de la base. `investigacion.py importar … --probar` valida y luego guarda. Los archivos de resultados van a `investigaciones/`, que no se sube al repositorio.
- **Verificación (`webapp/investigacion_ia.py`):** cada fuente se descarga y debe mencionar a la institución o persona; lo que no pasa se descarta con su motivo. No relajar esta regla: es lo que evita enlaces o datos inventados.
- **El equipo manda:** `guardar_propuesta_alianza` nunca pisa etapa, responsable ni notas, y no vuelve a proponer una institución descartada. El análisis solo se reescribe mientras sigue «Por revisar».
- **Socios vinculados:** se calculan al mostrar la lista cruzando el nombre o las siglas con `members.centro_trabajo`. La búsqueda nunca recibe datos de socios.
- **Datos, no código (R10):** perfil, criterios y máximo por búsqueda viven en `config.alianzas_config`; los tipos, en el catálogo `tipos_institucion`; las etapas, en `catalogos.ESTADOS_ALIANZA`.

Colección `alianzas`: `nombre`, `clave` (única), `siglas`, `tipo`, `ambito`, `pais`, `web`, `dominio`, `que_hace`, `por_que_importante`, `por_que_estrategica`, `como_colaborar[]`, `primer_paso`, `riesgos`, `afinidad`, `impacto`, `viabilidad`, `puntaje`, `fuentes[{titulo, url}]`, `novedades[{fecha, texto, corrida_id}]`, `origen`, `estado`, `responsable`, `fecha_seguimiento`, `notas`, `created_at`, `updated_at`.

---

## 26. Ponentes {#ponentes}

`/ponentes` es el directorio de posibles ponentes. La búsqueda (`/buscar-ponentes`, ver sección 25) prioriza a profesionales de **otras instituciones**; los socios se detectan aparte.

- **Para un evento o por temas:** `/buscar-ponentes <ID o parte del título>` busca para ese evento; sin argumento, usa los temas prioritarios, los eventos próximos y la asistencia real de los anteriores. El botón del evento solo copia el comando.
- **Reglas de IPIDET (definidas por el usuario el 2026-11-06, editables en `config.ponentes_config.politica`):** la IA busca y propone; el contacto lo hace siempre una persona de IPIDET. Se busca aunque falte poco para el evento. No se pagan honorarios. La modalidad depende del evento (casi siempre virtual). Se incluye a funcionarios públicos y a profesionales de grandes firmas; el equipo decide a quién contactar.
- **Duplicados:** `ponentes_ia._posible_duplicado` detiene a quien parece una ficha existente escrita distinto. Si es la misma persona, se importa con el nombre exacto de esa ficha; si es otra, con `"es_otra_persona": true`.
- **Personas, reglas más estrictas (`webapp/ponentes_ia.py`):** solo información profesional pública. Se borran correos y teléfonos; cada fuente debe nombrar a la persona con al menos dos partes de su nombre. Un LinkedIn se guarda solo si una fuente verificada enlaza ese perfil, y el perfil institucional solo si se pudo abrir y lo nombra.
- **Eventos:** cada expositor guarda `ponente_id`. Al agregar un expositor en un evento se crea o reutiliza su ficha (`registrar_ponente_desde_evento`), y al confirmarlo la ficha pasa a «Confirmado». La ficha muestra en qué eventos expuso y cuánta gente asistió, con datos de `zoom_registrants`.
- **Cruces con socios:** se calculan al mostrar la lista: «Posible socio» si el nombre coincide, y socios que trabajan en su institución. La institución se compara por su núcleo, sin forma legal, más el nombre comercial y la razón social de `/empresas` (`db._socios_de_institucion`). Para que una firma con varias formas de escribirse coincida, como «PwC» y «PricewaterhouseCoopers», su razón social debe estar cargada en `/empresas`. Son coincidencias de texto: hay que confirmarlas.
- **Prioridad de la IA:** se muestra como alta, media o baja; el número no sirve para comparar búsquedas.
- **Nacionales e internacionales:** cada búsqueda cumple `minimo_nacionales` y `minimo_internacionales` (`config.ponentes_config`), mira primero `paises_prioritarios` e `instituciones_referencia` (editables en «Qué busca la IA») y equilibra con la cobertura actual por `ambito` (nacional = Perú, regional = América Latina, internacional = resto u organismos). `/buscar-ponentes … solo internacionales` busca un solo frente.
- **Datos, no código (R10):** público, temas y máximo por búsqueda están en `config.ponentes_config`; las etapas, en `catalogos.ESTADOS_PONENTE`.

Colección `ponentes`: `nombre`, `clave` (única), `cargo`, `institucion`, `pais`, `ambito`, `temas[]`, `por_que_relevante`, `trayectoria`, `charlas_posibles[]`, `canal_contacto`, `linkedin`, `perfil_url`, `es_funcionario_publico`, `consideraciones`, `relevancia`, `prestigio`, `viabilidad`, `puntaje`, `fuentes[]`, `sugerencias[{evento_id, evento_titulo, motivo, fecha}]`, `novedades[]`, `origen` (`busqueda`, `evento`, `manual`), `estado`, `responsable`, `fecha_seguimiento`, `notas`.

---

## 27. Postulantes {#postulantes}

`/postulantes` sigue el proceso de admisión de quienes quieren asociarse. **No son socios y no se mezclan con el padrón:** viven en la colección `postulantes`, unidos por `prospecto_id` a su ficha en Público (la única con sus datos personales). `crear_postulacion` rechaza a quien tiene un correo de socio, y el socio solo se crea con «Dar de alta como socio» (`alta_postulante_como_socio`), que exige la etapa «Aprobado».

- **Etapas** (`catalogos.ETAPAS_POSTULANTE`, lógica): consulta → documentos → evaluación → aprobado → socio; cierres: desistió y no admitido (piden motivo). «socio» nunca se elige a mano. Una persona tiene como máximo una postulación abierta; si vuelve tras cerrarse, se abre otra.
- **Requisitos:** catálogo editable `requisitos_admision` en `/configuracion` (R10); en cada ficha se marcan (`requisitos.{id}` = {hecho, fecha, usuario, nota}). `nota` es el sustento («CV enviado el 04/12», quién firmó la solicitud); marcar sin `nota` la conserva. La lista muestra una viñeta por requisito (✓ cumplido / ○ falta, `req_detalle`) y filtra «Le falta» (`falta` = id o «alguno»). El Excel (`/postulantes/export`, mismos filtros) trae una columna por requisito con su sustento, «Le falta» y la última comunicación.
- **Lista simple, una pestaña por paso** (pedido del usuario, 2026-12-25: «demasiado lleno de información… más legible y útil»): Consultaron · Reúnen requisitos · En evaluación · Aprobados · Ya son socios, y «Cerradas» junto al buscador (`app._PESTANAS_POSTULANTES`); abre en el paso más avanzado que tenga a alguien y buscar mira todo el proceso. Cada pestaña muestra solo lo que sirve en ese paso: los requisitos como botones con su nombre (clic marca o desmarca, conserva el sustento) en requisitos y evaluación; cuota de ingreso y primera cuota anual en aprobados, partidos en «Listos para dar de alta», «Pago en curso» y «Aún no pagan» (`_grupos_postulantes`). «Consultas por responder» va aparte de las ya atendidas. Cada persona muestra de qué trata su último correo (`correo_resumen`, de la cola). El botón verde es solo lo que toca ya (responder, emitir, dar de alta); «Facturar» va en blanco porque se usa cuando la persona paga. «Qué toca hoy» (`db.ACCIONES_POSTULANTE`) solo muestra lo que tiene a alguien; «sin respuesta» no cuenta las consultas sueltas. Se elige a varios para pasarlos de etapa (`POST /postulantes/etapa`; nunca «socio») o registrar un solo comprobante por todos.
- **Arriba, primero para la dirección y luego para quien opera** (pedido del usuario, 2026-12-29: «poco vistosa… qué enseñan las tarjetas y qué deberían enseñar»): 1) cómo va la convocatoria (`app._resumen_admision`): admitidos, cuántos ya son socios, pagaron una parte o aún no pagan, lo cobrado frente a lo esperado, interesados y el cronograma en una línea; 2) «Qué toca hoy», el **único** lugar de lo pendiente: acciones y avisos de fechas (`convocatorias.resumen`), y cada línea abre exactamente a las personas que cuenta (`etapa=reuniendo` = consulta + documentos). Incluye aprobados sin DNI y sin convocatoria, y crear la próxima si ninguna recibe postulaciones. Varios elegidos pueden pasar a otra convocatoria. La pantalla lee las postulaciones una sola vez.
- **La ficha dice qué sigue:** pasos Consulta → Requisitos → Evaluación → Pago y alta → Socio y una tarjeta con el siguiente paso y su botón. Lo demás (requisitos ya cumplidos, «Editar proceso», cronograma) va plegado. No volver a llenarla.
- **Documentos en Drive** (decisión del usuario, 2026-12-07): `postulantes.documentos_url` = enlace https a la carpeta del postulante (se pega en «Gestión» de la ficha). Carpeta madre de 2026: «Admisión 2026 — Documentos de postulantes» en el Drive de administracion@. La plataforma no guarda los archivos.
- **Última comunicación** (`db._ultima_comunicacion`): la más reciente entre `postulantes.ultima_comunicacion` {fecha, de: postulante|ipidet, asunto} (lo deja la revisión de buzones, `migrate_postulantes_correos.py`) y el último correo de esa persona en la cola leído por su estado (respondido → IPIDET; pendiente → «Te toca responder»; descartado → escribió la persona sin pedir respuesta). A igual fecha manda la revisión, salvo que la cola diga que ya se respondió. Si IPIDET escribió último y pasaron más de 7 días, sale «Sin respuesta».
- **Un solo ciclo para la cola y Postulantes** (pedido del usuario, 2026-12-29): la misma llamada a Claude que arma el borrador devuelve `postulacion` {novedad, requisitos_enviados}. `agente_correo._novedad_de_postulante` → `db.anotar_novedad_postulante` guarda la frase en `postulantes.novedades` [{fecha, correo_id, texto}] (se ve en la lista y en la ficha) y deja «a medias» el requisito adjuntado («falta revisarlo»). Exige remitente verificado y postulación abierta. **Nunca** marca un requisito como cumplido, cambia la etapa, aprueba ni toca pagos: eso lo hace una persona. `agente_correo._anotar_enviados` lee las cabeceras de «Enviados» de los dos buzones (Para, CC y copia oculta; `GmailClient.enviados`, hasta dónde leyó en `enviados_uid`) y actualiza la última comunicación también con lo que inicia el equipo desde Gmail; una pregunta pendiente en la cola sigue «Espera respuesta» aunque después reciba un correo para todos. Pruebas: `tests/test_postulantes_correos.py`.
- **Datos editables en la ficha** (pedido del usuario, 2026-12-29): «Editar» en Datos (`POST /postulantes/{id}/datos`) guarda en su ficha de Público DNI, nombre, celular, profesión, empresa y ciudad. El DNI pone el nombre oficial y de ahí sale la boleta; el de otra persona o de un socio se rechaza.
- **Una persona, varios correos** (2026-12-29): `publico.emails_alternos` y `publico.misma_persona_que` (FK de la ficha repetida a la buena). Se busca siempre con `db.ficha_publico_de(email)`, nunca `publico.find_one({"email": …})`: lo usan la cola, la página web (Mi cuenta, pago de ingreso, solicitud) y Público. Los agrega el equipo en la ficha del postulante («Usa otro correo», o «¿Es la misma persona?» si hay otra postulación con ese nombre; el nombre solo la muestra, no une) → `db.agregar_correo_alterno`: no borra nada, cierra la postulación repetida y pasa a la ficha buena sus datos, etiquetas y eventos. «Hacer principal» elige a cuál se le escribe (comprobantes y avisos) y «Quitar» deshace el vínculo (`cambiar_correo_alterno`). La búsqueda, el historial, el Excel y el agente miran todos sus correos; la ficha repetida no se lista en Público ni recibe envíos. Un correo agregado da acceso a esa postulación en la web: solo con sustento. Al darle de alta pasan a su ficha de socio.
- **Cronograma (convocatorias, `webapp/convocatorias.py`, decisión del usuario 2026-11-29: «siempre será así»):** cada año hay una convocatoria (colección `convocatorias`: `nombre`, `anio`, `hitos[{tipo, nombre, desde, hasta, nota}]`, `publicada`, `correos_envio[]` (hasta 3), `periodo_cuota` (cuota anual que pagan los admitidos), `fecha_ingreso` (con la que entran al padrón; decisión del usuario, 2026-12-29: 31 de diciembre), `nota_web`). Los tipos de fase son lógica (`TIPOS_HITO`: recepcion —su última fecha es la fecha límite—, entrevistas, asamblea, resultados, ceremonia, otro); nombres y fechas se editan en `/postulantes/convocatorias`, y «Crear la del año siguiente» copia la anterior un año después, sin publicar. Cada postulación guarda `convocatoria_id` (al abrirse, `para_nueva_postulacion`: la que recibe postulaciones o, fuera de plazo, la siguiente que exista; si no hay, vacío) y `entrevista_fecha` / `entrevista_hora`. `alertas()` cruza fechas y etapas (fecha límite cerca, pasó el límite y siguen reuniendo requisitos, entrevistas sin hora, Asamblea sin decisión, admitidos sin alta) y se muestran arriba de `/postulantes`. Nunca toca pagos. La publicada (una por año) sale en Admisión de la página web y es fuente autorizada del agente (`convocatoria:<id>`, `como_fuente`).
- **Seguimiento:** responsable, próximo paso y fecha. El menú muestra cuántas tienen el seguimiento vencido o para hoy (`catalogos.get_postulantes_por_atender`; sin responsable ya no cuenta, 2026-12-07).
- **Entradas:** correo de admisión (automático, `agente_correo.matricular`), «Pasar a Postulantes» en la cola o en Público, estado «postulante» en Público o en el Excel de importación, y «Nuevo postulante».
- **Público refleja la postulación** (`_sync_estado_publico`): abierta → «postulante»; alta → «convertido»; cerrada → «interesado». El antiguo campo `publico.postulacion` ya no se usa (`migrate_postulantes.py` lo pasa a la colección).
- **Línea de tiempo:** `historial` y `notas` de la postulación más los correos de la persona en la cola (`agente_db.correos_de_remitente`).
- La ruta `/postulantes` usa su propio permiso `postulantes` (en Usuarios; ver sección 14).
- **Cuota de ingreso** (decisiones del usuario, 2026-11-29 y 2026-12-24: **ordinario S/ 780, filial S/ 50**, solo para los nuevos socios): productos de tipo `cuota_ingreso` (ordinario) y `cuota_ingreso_filial` (exonerados; `db.INGRESO_POR_CATEGORIA`). No son cuotas anuales: no entran a Cobranzas, a los períodos de cobro, a los precios de la web ni al portal, y nunca saldan pagos. La categoría sale de la `sede` de la postulación («Categoría al ingresar»: lima → ordinario, provincia → filial). `ordenes.detalle_ingreso` = cuota de ingreso de su categoría + cuota anual de su categoría del período `convocatorias.periodo_cuota`. **El pago se registra solo en Comprobantes** (decisión del usuario, 2026-12-25: «por qué desde acá tenemos que registrar algún pago si tenemos Comprobantes») o lo paga el admitido en Mi cuenta (`ordenes.pagar_ingreso`, que deja su borrador). No volver a poner un formulario de pago en Postulantes. «Registrar pago» abre `/comprobantes?nuevo=1&postulante=<id>[,<id>…]` con sus datos y lo que le falta (`app._precarga_ingreso`; uno = boleta, varios = factura de su empresa). **Llave:** `comprobantes.items[].postulante_id`; la conservan guardar y editar, y `db.validar_lineas_de_ingreso` exige postulación aprobada (o ya socio), producto de su categoría y que ese concepto no tenga otro comprobante. La postulación **lee** el pago de ahí (`db.pagos_de_ingreso`: emitido, borrador, credito, sin_comprobante): si se anula, deja de contar; nada se copia (solo el pago web confirmado queda además en `postulantes.pago_ingreso`). **Ingreso y cuota anual pueden pagarse por separado, cada uno con su comprobante** (`/comprobantes?nuevo=1&postulante=…&pago=ingreso|anual`; en Mi cuenta, «Pagar todo» o «Pagar solo la cuota de ingreso»: `pago_ingreso.items[]` guarda fecha, medio y solicitud de cada concepto); la web cobra solo lo que falta y `ordenes.cerrar_ingreso_pagado` anula su solicitud sin pagar. Uno ya registrado sin dueño se une desde la ficha («Es el suyo», `db.vincular_ingreso`; lo elige una persona). El **alta** (`alta_postulante_como_socio`) exige **las dos cuotas con su comprobante emitido** (decisión del usuario, 2026-12-29; `db.falta_para_alta`, única regla: un borrador no basta, una factura al crédito emitida sí; `sin_pago=1` = lo decidió IPIDET; queda anotado lo que faltaba), guarda categoría, DNI y primera cuota, y `_unir_comprobantes_de_ingreso` pone `member_id` y el `payment_id` de la cuota anual (R8): emitido → pagada; borrador → «debe» hasta emitirse; al crédito → a cargo de la empresa; no pagada → «debe». `tests/test_cuota_ingreso.py`.
- **En la página web:** quien no es socio ve en Mi cuenta su postulación (etapa explicada, entrevista y próxima fecha: `convocatorias.de_la_persona`). Admisión muestra primero el cronograma; el botón dice «Quiero asociarme» hasta la fecha límite, «Avísame en la próxima convocatoria» después y «Ver mi postulación» si ya tiene una abierta.

- **Postulación 100 % en línea** (`webapp/sitio/admision.py`, decisión del usuario 2026-12-14: «que todo se gestione desde la web», sin Drive). En `/web/postulacion` hay **un solo formulario** (pedido del usuario: sin campos repetidos entre solicitud y CV): datos personales (tipo y número de documento, fecha de nacimiento obligatoria) y profesión (`admision.SOLICITUD` → `postulantes.web.solicitud`; profesión y universidad salen de los catálogos `profesiones_admision` y `universidades` con «Otra»), más el **CV** (colección `cv`, uno por persona, también para socios: `titular` = `member:<id>` o `publico:<id>`; filas `seccion__N__campo`). El centro de trabajo es la experiencia «actual» (`trabajo_actual`); otros títulos y membresías son filas del CV. Lo vacío se propone desde Mis datos (`propuesta`) y al guardar se devuelve a la cuenta. **No se suben documentos** (decisión del usuario, 2026-12-14). El tipo de asociado (sede) lo decide el equipo en el panel. «Guardar avance» y «Enviar» van en el mismo formulario; si falta algo, el servidor devuelve todos los campos (`ErroresEnvio` → `campos`) y la página los marca en rojo. Al **enviar** se congela con copia del CV (`web.cv_enviado`) y `web.huella` (SHA-256).
- **Firmas digitales de proponentes** (`postulantes.proponentes[]`: id, member_id, estado invitado|firmado|rechazado|retirado, por postulante|equipo, firma {fecha, ip, cuenta, huella, declaracion}). El postulante busca asociados por nombre (`buscar_avales`: solo nombre y año de ingreso, al menos dos palabras, solo quienes hoy pueden firmar) o pide ayuda (`web.pide_proponentes`) y el equipo invita desde la ficha. El asociado recibe un correo y firma en `/web/firmas/{id}` (ve la solicitud sin DNI, domicilio ni celular). `puede_avalar` se revisa al invitar y al firmar, contra el padrón: activo, antigüedad mínima y sin deudas de años anteriores (`config.admision_web`, editable en Postulantes → Convocatorias). Una firma solo cuenta si su huella es la de la solicitud vigente (si el equipo la devuelve para corregir y cambia, hay que volver a firmar). Mi cuenta del asociado → «Firmas»: pendientes y personas que avaló con su etapa.
- **El documento se pide una vez, al crear la cuenta** (decisión del usuario, 2026-12-25; `webapp/sitio/identidad.py`): en «Completa tu cuenta» el DNI llena nombres y apellidos (`/web/api/dni`), que no se editan; el servidor los consulta de nuevo al guardar. Otro documento o consulta sin respuesta = se escriben y quedan `verificado: false`. Se guarda en `web_cuentas.documento` {tipo, numero, verificado}, llega a Público y lo leen, sin volver a escribirlo, la solicitud, la boleta (`identidad.para_boleta`) y el alta. **Lo anterior convive:** las cuentas y socios sin documento siguen igual, sin bloqueos; al agregarlo en Mis datos pasa por la misma comprobación y, si es socio, completa su ficha. Un documento por cuenta, salvo los correos de una misma ficha de socio o de postulante (`publico.emails_alternos`): cada correo tiene su cuenta, con el mismo DNI, la misma deuda y un solo pago (`ordenes._postulaciones_de`). El DNI nunca da acceso de socio: si es de un socio con otro correo, solo se avisa al equipo. Sitio web → Cuentas: «Corregir documento». `/web/api/dni` muestra el nombre de un DNI: exige correo verificado, cuenta sin documento y topes (6 por cuenta, 20 por conexión y 80 en total al día); no abrirla más.
- **«Actualiza tus datos»** (pedido del usuario, 2026-12-25): aviso en Mi cuenta → Resumen mientras falte el DNI o el celular en la ficha del socio, o el documento en la cuenta de quien no lo es (`rutas._datos_por_completar`). No bloquea nada y desaparece solo.
- **Todo socio nuevo entra al padrón con su documento** (misma decisión): `db.create_member` lo exige (`documento_de_socio`) y no admite repetidos; vale para «Nuevo socio», el alta de postulantes y «Convertir a socio». Los socios antiguos pueden no tenerlo; al escribirlo en su ficha, el panel dice de quién es (`/members/consulta-dni`).
- **Nombre según su DNI desde la postulación** (para cuentas sin documento comprobado; pedido del usuario, 2026-12-25): al enviar, `admision.nombre_segun_dni` pone en la solicitud los nombres y apellidos oficiales (antes de la huella que firman los proponentes) y los lleva a su cuenta y a su ficha de Público, de donde salen su comprobante y su alta. DNI de otra persona = no se envía, sin decir de quién es. Otro documento o servicio sin respuesta = se envía y el panel muestra «Nombre sin comprobar». Topes: 8 envíos al día por cuenta y 100 consultas al día en total.
- **Requisitos solos** (`admision.sincronizar`, usuario «web»): solicitud, CV y firmas; el título queda «a medias» con lo declarado para que el equipo lo confirme. Nunca toca lo que marcó una persona; la etapa solo avanza (enviada → documentos; solicitud + CV + firmas → evaluación).
- **Panel:** la ficha muestra «Expediente en la página web» (`_expediente_web.html`: firmas, invitar asociados, devolver para corregir) y `/postulantes/{id}/expediente` arma la hoja para imprimir o guardar en PDF con las firmas digitales.

Colección `postulantes`: `prospecto_id`, `etapa`, `etapa_desde`, `tipo_socio`, `origen` (`catalogos.ORIGENES_POSTULANTE`), `responsable`, `proxima_accion`, `fecha_seguimiento`, `requisitos{id: {hecho, fecha, usuario}}`, `notas[{texto, usuario, fecha}]`, `correo_ids[]`, `historial[{fecha, accion, usuario, detalle}]`, `member_id`, `motivo_cierre`, `created_at`, `updated_at`.

**Ojo en templates:** `base.html` define `p` (permisos) a nivel de plantilla; no uses `p` como variable de una página (la ficha usa `pos` y `pe`).

---

## 28. IPIDET y consejo directivo {#organizacion}

`/organizacion` (módulo `webapp/organizacion.py`, permiso `organizacion`) reúne los datos de la institución:

- **Datos fiscales** (`catalogos.CAMPOS_FISCALES`: RUC, razón social, nombre comercial, dirección fiscal, distrito, provincia, departamento, ubigeo) en `config.organizacion`. `catalogos.get_datos_fiscales()` es la única fuente del emisor para el PDF (`pdf_builder`) y SUNAT (`sunat_client._ipidet_company`): base de datos y, si está vacío, las variables `IPIDET_*` de Render. **El RUC siempre es el de Render** porque está atado al token de APISPERU; si el de la base difiere, la página lo avisa.
- **Contacto y redes** (`CAMPOS_ORGANIZACION`): email, web, teléfono, ciudad, firmante, LinkedIn, Instagram, Facebook, YouTube. `set_organizacion` guarda solo los campos que recibe.
- **Logo y firma**: bytes en `config.organizacion_logo` / `organizacion_firma` (`catalogos.get_imagen_org`). Si no hay, se usan `static/logo.png` y `mockup_assets/firma_presidenta.png`. El logo es público (`/org/logo`, va en correos); la firma solo con sesión (`/organizacion/firma`). Los usan `constancia.py`, `pdf_builder.py` y `mailer.logo_inline_att()`.
- **Foto de perfil** (`webapp/fotos.py`): la sube el equipo en la ficha del socio o el socio en «Mi cuenta» de la web; o se trae de LinkedIn pegando el enlace de la **imagen** (solo `media.licdn.com`, sin redirecciones). LinkedIn no deja leer perfiles automáticamente y el enlace caduca, por eso se descarga y se guarda. Toda imagen se redibuja como JPEG cuadrado (sin metadatos). Privada: en el panel con sesión; en la web, el socio ve la suya y el público solo la de quien está hoy en el consejo (`/web/consejo/{member_id}/foto`).
- **Cuentas de IPIDET**: sección en `/organizacion` y en Sitio web → Medios de pago; es una sola lista (`config.sitio_metodos_pago`, `webapp/sitio/pagos.py`, parcial `_cuentas_ipidet.html`). La usan la web para cobrar, la variable `{{cuentas_pago}}` de los correos (`pagos.texto_cuentas`) y el agente como contexto de apoyo (nunca fuente autorizada: un número de cuenta siempre pasa por revisión). La cambia quien tiene la acción `sitio.cuentas_pago` (sección 14).
- **Consejo directivo**: colección `consejo_directivo` (`member_id`, `cargo`, `desde`, `hasta`, `notas`). Unida al padrón por `member_id` (R8): nombre, título, contacto y estado de pago del período salen de `members` y `payments` al mostrar. Vigente = `desde ≤ hoy` y sin `hasta` o `hasta ≥ hoy`. Cerrar un cargo (`/terminar`) lo pasa a «Gestiones anteriores»; eliminar es solo para errores. «Firmante» copia nombre y cargo al firmante de constancias. Los cargos son el catálogo `cargos_consejo` (repetible: «Vocal» tres veces = tres plazas; por defecto, los de ipidet.org). La pantalla muestra una fila por plaza, libre u ocupada, en el orden del catálogo; quien tiene un cargo fuera del catálogo va al final. La ficha del socio muestra sus cargos (`organizacion.cargos_de_socio`).

---

## 29. Sitio público y mockups {#web}

La web propia vive en `webapp/sitio/` y se sirve en **`/web`** del mismo servicio de Render. Es independiente de WordPress, que **no se toca** hasta que el usuario lo sustituya. Niubiz queda para después (decisiones del usuario, 2026-11-22).

| Módulo | Qué hace |
|---|---|
| `config.py` + `inicial.json` | Contenido y ajustes (`config.sitio_config`). El JSON solo vale mientras la clave no se guarde; se edita en `/sitio` |
| `cuentas.py` | Código de 6 dígitos al correo, sesión propia, quién es socio |
| `eventos.py` | Qué se publica, precios, estado de inscripción y permisos de grabaciones |
| `ordenes.py` | `web_ordenes`: inscripciones y pagos; único camino para confirmar un cobro |
| `pagos.py` | Medios manuales (`config.sitio_metodos_pago`) y `PASARELAS` (estructura para Niubiz) |
| `rutas.py` / `panel.py` | Páginas y API de `/web` / administración en `/sitio` y en la ficha del evento |

**Publicación:** `publicada` nace en False. Así, `/web` y `/api/web/*` solo responden a una sesión del panel (vista previa). La publica un administrador en `/sitio`, nunca un script ni un agente.

**Quién es quién** (se calcula en cada visita, `cuentas.de_cuenta`):

| | Condición | Acceso |
|---|---|---|
| Visitante | sin cuenta | lo público |
| Registrado | cualquiera que verificó su correo y aceptó los términos; entra a Público | limitado |
| Socio | su correo está en la ficha de **un solo** socio con `estado: "activo"`, no inhabilitado y sin `origen: "portal"` | completo, aunque deba cuotas |

**Grabaciones:** salen de los eventos (`link_grabacion` + `grabacion_titulo` y `grabaciones_extra`). Se editan en la sección «Grabación» de la ficha (`POST /eventos/{id}/grabacion`): una fila por parte con título y enlace; la ficha y la sección Web ya no las tocan. `eventos.acceso()` es la única puerta. Niveles: público, registrados, inscritos, socios, oculta; sin nivel = socios. Se programan con `grabacion_desde` y `grabacion_apertura {fecha, nivel}`. El socio activo ve todas salvo ocultas y futuras. El enlace y la miniatura de YouTube nunca llegan a quien no tiene permiso, tampoco por el agente de correos (`agente_contexto._enlaces_evento`). Un video «no listado» sí puede reenviarlo quien ya lo vio: es un límite de YouTube.

**Eventos de pago:** `inscripcion_web`, `cobro`, `precio_socio`, `precio_publico` en la ficha; `precio` (texto) se deriva. Orden: por_pagar → en_revision → confirmada (u observada / anulada). Una reserva sin pago informado retiene el cupo 48 h. Al confirmar, el socio entra a `inscritos` y toda persona a Público. Se ve en Ingresos, en la ficha del socio y en Mi cuenta.

**Biblioteca** (`sitio/biblioteca.py`, Sitio web → Biblioteca, `/web/biblioteca`): `titulo`, `tipo` (catálogo `tipos_biblioteca`), `autores`, `fecha`, `descripcion`, `parrafos` (texto del artículo), `portada_id`, `archivo_url` (PDF o Drive), `acceso` (publico | registrados | socios), `publicado`, `destacado`, `origen`. Como las grabaciones: el texto y el enlace del archivo solo llegan a quien puede verlos (`biblioteca.puede`). El agente la consulta con `buscar_biblioteca`.

**Imágenes** (`sitio/imagenes.py`): se redibujan como JPEG sin metadatos y se sirven en `/web/img/{id}.jpg` con caché larga (`immutable`; `_asegurar` respeta esa caché). Un flyer puede ser `/web/img/…` o un enlace https. Los eventos guardan sus fotos en `fotos_ids`.

**Traído de WordPress** (`migrate_wordpress.py`, solo lee la API pública): eventos pasados con `origen.wp_id`, fecha leída del texto (`origen.fecha_exacta`), flyer, fotos del portafolio y grabaciones; la biblioteca (revistas, artículos, libros de la página privada y PDF de la biblioteca de medios). Lo institucional entra sin publicar. Nunca trae facturas ni datos de personas (`NO_TRAER`). Los PDF siguen enlazados a WordPress o Drive: pasarlos a Drive antes de apagar WordPress. La página Eventos muestra el archivo completo (`agenda(todos=True)`); el inicio, los últimos 18 meses.

**Cuentas de empresa** (`sitio/empresas.py`, decisión del usuario, 2026-11-28): una empresa es un grupo de sociedades (`companies.grupo`); cada socio se liga a una sociedad con `members.empresa_id` (ficha de la empresa `/empresas/{id}` o ficha del socio; nunca se deduce: las sugerencias por centro de trabajo o pagos se confirman a mano). Quien tiene su correo en `companies.accesos_web` entra a `/web/empresa` y ve de los socios del grupo: nombre, DNI, N.º, sociedad, si está al día, lo que debe y su asistencia a eventos (24 meses); nada más. Elige qué cuotas pagar: `ordenes.pagar_empresa` crea UNA orden `tipo: "empresa"` con `items` [{clave, payment_id, cuota_numero, member_id, socio, monto}], factura a la sociedad elegida. Ninguna cuota está en dos órdenes activas (`claves_en_curso`, índice `items.clave`; el socio tampoco puede pagar lo que paga su empresa). `confirmar` exige el monto completo, revisa todas las cuotas y recién las aplica (R3), con `empresa_pagadora`. El borrador tiene una línea por cuota con su `payment_id` (R8). Cualquier usuario de la empresa ve sus solicitudes.

**Niubiz** (`sitio/niubiz.py`): formulario de pago web, mismo comercio que WordPress; direcciones del complemento oficial. En la página de pago es un medio más («Tarjeta»): el navegador pide la sesión (`/api/ordenes/{id}/niubiz`, con los datos del comprobante), abre la ventana de Niubiz y manda el `transactionToken` a `/api/ordenes/{id}/niubiz/autorizar`; Niubiz también puede avisar por formulario a `/web/pagos/niubiz/{id}/{compra}` (la única ruta POST de la web que acepta otro origen: solo confirma si nuestro servidor obtiene la autorización). Aprobado = `STATUS: "Authorized"` en `dataMap`; entonces `ordenes.confirmar`. Una autorización por compra (`pasarela.estado` iniciada → autorizando). Números de compra desde 9 000 000 (`config.niubiz_compras`). Solo la página de pago lleva la CSP con los dominios de Niubiz (`x-csp-niubiz`). Nunca se ve ni guarda la tarjeta: solo la enmascarada. Credenciales solo en Render; probar primero con `NIUBIZ_AMBIENTE=sandbox` y credenciales de prueba de Niubiz.

**Yape, Plin y transferencia** (`sitio/pagos.py`, tipos `yape`, `plin`, `deposito`, `billetera` y `recaudacion` = cuenta recaudadora: `convenio` es la empresa que se busca en «Empresas varias», `servicio` el nombre de la cuenta, y quien paga se identifica con su DNI o, para factura, su RUC; la página se lo muestra listo para copiar; 2026-12-29): las cuentas se cargan en IPIDET y consejo o en Sitio web → Medios de pago (solo un admin), con QR opcional (`qr_id`, imagen en `web_imagenes`). Sin ninguna cuenta activa la página de pago pide escribir al equipo. Quien paga ve número, CCI y QR con botón «Copiar», paga fuera de la web e informa fecha, operación y constancia (`ordenes.informar_pago`, firma de bytes, 4 MB) → `en_revision` y aviso al equipo. El menú del panel tiene «Pagos web» con el contador de pagos por verificar; se confirma solo marcando «Vi el abono en el banco» (`ordenes.confirmar`, R3). Al abrir Mi cuenta, `ordenes.cerrar_cuotas_ya_pagadas` cierra las solicitudes de cuotas por pagar que el equipo ya registró como pagadas por otro lado; Mi cuenta → Cuotas muestra el comprobante de cada período (`db.detalle_comprobantes_de_pagos`).

**Pagos web en el panel** (pedido del usuario, 2026-12-23: «no tengo cómo ver el pago… quiero enterarme siempre»): el menú «Pagos web» abre `/sitio/pagos` con pestañas (`vista`): **Recibidos** (confirmados con monto, también los que Niubiz confirma solo con tarjeta), **Por verificar** (depósitos informados; es el contador del menú), **Sin comprobante** y Todos, más lo recibido en el mes. Cada pago recibido muestra la tarjeta, el ID de operación y la autorización de Niubiz, su comprobante (el de la orden o, por FK, el del pago en Cobranzas; si no hay, «Sin comprobante» y «Preparar borrador»), si ya está en el banco (`bancos.marcar_en_banco(…, "orden")`) y «Ver en Cobranzas». **Enterarse siempre:** los correos a la persona de pago confirmado, pago por verificar e inscripción pagada van con copia a `catalogos.copia_comprobantes()` (`avisos.correo(…, copia=True)`), además del aviso por Telegram.

**Al informar un depósito, la constancia y el N.º de operación son obligatorios** (decisión del usuario, 2026-12-29; `ordenes.informar_pago`; con tarjeta no se piden). La imagen se guarda redibujada (1800 px, sin metadatos); un PDF, tal cual. **La dirección fiscal no se pide en la página web**: la completa la plataforma si ya la conoce (`consulta_documento.direccion_de_ruc`). Idea a futuro, aún no aprobada: leer de la imagen de la constancia el banco, el monto y la operación.

**Datos para comprobantes (SUNAT):** cada cuenta guarda `web_cuentas.facturacion` {tipo (boleta|factura preferida), ruc, razon_social, direccion, dni (solo si no es socio: el del socio sale de su ficha)} desde Mis datos (`POST /web/api/mis-datos`, `cuentas.validar_facturacion` + `guardar_facturacion`) o al pagar con «Guardar estos datos para mis próximos pagos». Se proponen en la página de pago y el equipo los ve en la ficha del socio. El RUC se valida con el dígito verificador (`ordenes.ruc_valido`) también al pagar. **El DNI es obligatorio en toda boleta pagada en la web** (decisión del usuario, 2026-12-23), aunque SUNAT lo pida solo desde S/ 700: `ordenes._facturacion` lo exige y la página lo marca `required`. `web.js` (`comprobante()`) oculta **y desactiva** los campos del comprobante no elegido, para que un obligatorio de la boleta no bloquee una factura.

**Cuotas desde la web:** el monto lo pone el servidor. `ordenes.confirmar()` usa `update_payment`, `update_cuota` y `add_pago_parcial` (R3).

**IGV del evento:** `tipo_afectacion` en la ficha (obligatorio si es de pago; sin elegir toma el de Configuración → Facturación). La orden lo congela con su tasa al inscribirse y el borrador lo hereda (R14). Los precios de la ficha son finales.

**Facturación:** lo pagado en la página web se emite **por la plataforma**, nunca por SOL (decisión del usuario, 2026-12-23): sus borradores nacen con `origen_emision: "plataforma"` y la empresa del RUC queda registrada. **Todo pago confirmado deja su borrador solo** (`ordenes.borrador_automatico`, al final de `confirmar`: tarjeta de Niubiz y depósitos que el equipo confirma); **nunca se emite solo**: se revisa y se emite desde Comprobantes. Si el pago ya tiene comprobante (`db.pagos_ya_facturados`) no se prepara otro y el pago queda «Sin comprobante». Un depósito hecho fuera de la página web no pasa por aquí: se registra en Cobranzas o se ve al conciliar en Bancos. `migrate_borradores_web.py` preparó los de pagos anteriores. **Medio de pago del catálogo:** lo pagado en la página web queda con el medio del catálogo `medios_pago` según su forma de pago (`pagos.medio_de_catalogo`: tarjeta → el que dice «Niubiz», depósito → «Transferencia…», Yape, Plin), nunca con un texto fijo ni el nombre de la cuenta; así Cobranzas, Comprobantes y Bancos usan el mismo nombre. `migrate_medios_web.py` pasó a «Niubiz» lo guardado como «Niubiz (tarjeta)». En el constructor, la lista de medios es una sola (`opcionesMedio`: catálogo + el valor guardado si no está) con `:selected`, para que el valor se vea desde la primera apertura. «Preparar borrador» crea un `pre_registrado` con `orden_id` y, si es evento, `evento_id` (nunca se cruza con cuotas). **La web nunca emite a SUNAT** (sección 19).

**Avisos:** quien no los autorizó al registrarse queda con `publico.sin_avisos` y sale de los envíos a Público.

**Velocidad de la web pública** (2026-12-22): Cloudflare ya comprime (Brotli); lo lento eran las consultas. Lo que ve un visitante sin cuenta sale de `rutas._guardado` (portada, Nosotros, listas de eventos, grabaciones y biblioteca, consejo, convocatoria): se recalcula en segundo plano pasado un minuto, así nadie espera, y `rutas.precalentar()` lo deja listo al arrancar. Quien tiene sesión del panel lo ve siempre al día (`_al_paso`). `organizacion.consejo(con_panel=False)` omite las cuentas del panel de cada directivo (la web no las usa). Las tarjetas usan `| chica` (`imagenes.url_chica` → `/web/img/{id}.jpg?w=640`, miniatura en memoria). Eventos, grabaciones y biblioteca muestran de a 12 con «Ver más» (`filtros()` de `web.js`; sin JavaScript se ve todo).
**Celular en la web:** eventos de la portada deslizables a lo ancho (`rejilla--deslizable`), filtros en una fila deslizable (`filtros__pastillas`, en computadora `display: contents`), en la ficha del evento la fecha e «Inscribirme» van bajo la imagen, y Mi cuenta muestra todas las pestañas como botones. Ingresar usa `acceso__beneficios`: **no reutilices `.beneficios`**, que la portada define como rejilla de 4 columnas (así se rompió Ingresar en computadora). El menú pasa al cajón por debajo de 1120 px.
**CSP:** `script-src 'self'`. En las plantillas del sitio no va ningún `<script>` en línea ni atributo `on*`; la interacción vive en `estatico/web.js`. El `?v=` de `plantillas/base.html` es la huella del archivo (`v_estatico`, ver «Velocidad» en la sección 16): cambia sola.

**Dominio propio** (`webapp/dominio.py`, decisión del usuario, 2026-12-27: `ipidet.org` abre la página propia y WordPress queda como archivo de documentos en `archivo.ipidet.org`): middleware que decide por el Host. En el dominio propio (`organizacion.web`) solo vive la página web: `/` → `/web`, las direcciones de WordPress → su página equivalente (`_ANTIGUAS`, o la ficha exacta por `origen.wp_link`), `/wp-content/…` → `archivo_url`, más `/robots.txt` y `/sitemap.xml`; el panel y los webhooks siguen solo en la dirección de Render, que **no se desactiva**. **Interruptor:** los enlaces `…onrender.com/web/…` ya enviados pasan al dominio propio solo cuando `url_base` (Sitio web → Contenido) es la del dominio propio; volver a la de Render lo apaga. Redirecciones siempre 302. Todo enlace a la página web en un correo sale de `url_base` (`variables_correo.enlace_pago`), nunca de `mailer._url_publica()`, que es para imágenes y logo. Pruebas: `tests/test_dominio.py`.

**API anterior** (`webapp/web_publica.py`, `/api/web/`): `sitio`, `contacto` y `suscribir`. Sigue la misma publicación. No devuelve correos, teléfonos, DNI, pagos ni el conteo real de socios: la cifra que se muestra la escribe el equipo (`cifra_socios`).

**Contenido (`/sitio/contenido`):** las listas y tablas se editan por filas (una celda por columna: `clave__0`, `clave__1`…; los nombres de columna salen de la etiqueta en `config.GRUPOS`). Los textos legales son `parrafos` (un texto). No vuelvas a pedir datos separados con «|» o «uno por línea» en un solo campo.

**Tipo de evento:** campo `tipo_evento` de la ficha, del catálogo `tipos_evento` (/configuracion). La página web arma el filtro de Eventos con los tipos que tienen eventos (`sitio.eventos.filtros_de`); sin tipo = «Otros». Nunca se deduce del título.

**Novedades:** los comunicados del inicio están en el primer grupo de `/sitio/contenido`. La Agenda sale de Eventos (con flyer o «Mostrar en la página web»).

**Socio = su ficha** (`sitio/perfil_socio.py`, decisión del usuario, 2026-11-29): para un socio, «Mis datos» lee y escribe su ficha del padrón (`members`), la misma del panel; no hay copias en `web_cuentas` (`cuentas.de_cuenta` toma nombre, celular, centro de trabajo y ubicación de la ficha). Edita: DNI, sexo (`members.sexo` F|M), fecha de nacimiento, celular, LinkedIn, centro de trabajo y un correo alternativo (`emails` con `origen: "web"`, reemplazable; nunca uno que ya esté en otra ficha, porque dejaría al otro socio sin reconocer). El nombre lo cambia el equipo. Cada cambio queda como comentario en la ficha. La ficha del socio en el panel muestra sus cuentas de la página web y, si no lo reconoce como socio, por qué. El sexo elige el «el señor / la señora» de la constancia.

**Directorio de asociados** (`sitio/directorio.py`, `/web/directorio`, decisión del usuario 2026-12-14): solo lo ven socios activos con su cuenta. Cada socio decide en Mi cuenta → Mis datos si aparece (`members.directorio.visible`, por defecto no) y **qué se muestra, dato por dato** (`members.directorio.mostrar`: foto, profesión, centro de trabajo, ciudad, año de ingreso, especialidades y resumen, CV, correo, celular, LinkedIn; `directorio.CAMPOS`). El nombre siempre se ve; la búsqueda solo mira lo que muestra. «Ver cómo me ven» abre su perfil aunque aún no aparezca. Nunca DNI, fecha de nacimiento ni pagos.

**Quién ingresó a la página web** (`webapp/conexion_web.py`, pedido del usuario, 2026-12-30): una cuenta en `web_cuentas` solo existe si la persona entró con el código de su correo, así que tenerla = haber ingresado; `ultima_visita` se anota a lo más cada 6 h (`cuentas.anotar_visita`). Es el filtro `ingreso_web` (nunca | ingreso | sin_completar) del padrón, su Excel y Comunicaciones. Para invitar: `/comunicaciones?ingreso_web=nunca&plantilla=invitacion_web` (plantilla de `migrate_invitacion_web.py`, con `{{enlace_web}}` y `{{correo_ingreso}}`); el envío lo aprueba el equipo. Pruebas: `tests/test_ficha_socio.py`.

**Pestañas de Mi cuenta** (2026-12-24): «Mis datos» va segunda (ahí están los datos personales y, enseguida, el directorio) y la barra se parte en filas: ninguna pestaña puede quedar cortada (en computadora «Mis datos» no se veía). «Mis eventos» agrupa en Próximos, «Eventos a los que asististe» y «Te inscribiste, sin asistencia registrada» (`rutas._grupos_eventos`); la asistencia sale solo por llave (`rutas._asistio`: `member_id`, o el correo en Zoom). «Mis datos» tiene **un solo botón** «Guardar mis datos» (pedido del usuario): `POST /web/api/mis-datos` valida todo y recién guarda ficha, directorio, comprobantes y CV (la pestaña «Mi CV» se fusionó aquí, 2026-12-24; el LinkedIn del socio se escribe una vez y vive en su ficha); «Miembro desde» y el N.º se ven sin poder editarlos (igual la profesión y la ubicación). **Una sola ficha, panel y página web** (pedido del usuario: «tiene que estar integrado»): `perfil_socio.actualizar` solo valida y escribe lo que el socio cambió, así un dato antiguo del panel no se altera ni bloquea el guardado; la ficha del panel muestra su directorio y su CV. `/web/directorio` tiene el botón que lleva a `/cuenta#directorio-pref`; la foto se guarda sola al elegirla. No agregar otro botón de guardar por sección. Pruebas: `tests/test_mi_cuenta.py`.

**Registro:** la web empuja a crear la cuenta gratis («Regístrate gratis» en la cabecera, el inicio, Admisión e `/web/ingresar?nueva=1`).

**Páginas de registro sencillo** (`sitio/registro.py`, pedido del usuario, 2026-12-26: «poca fricción»): `/web/registro` (general, siempre existe) y `/web/registro/<dirección>`, una por campaña o evento, que se arman en Sitio web → Páginas de registro (acción `sitio.contenido`).
- Piden solo nombre, apellido, correo y celular, con la autorización marcada por la persona (`registro.CONSENTIMIENTO`). Entran a Público por `web_publica._ficha_publico` (nunca pisa datos) con la etiqueta de la página. **No es una cuenta:** no verifica el correo, no abre sesión ni pide DNI; la cuenta se ofrece al terminar. No agregar más campos.
- La respuesta es igual si el correo ya estaba. El tope por conexión es alto (60 por hora) porque en un evento muchos comparten red al escanear el QR.
- `web_registros`: persona + página, primera fecha y canal (`?de=whatsapp|linkedin|correo|qr|web`). El panel muestra visitas (sin robots ni el equipo), registros y canales, y da los enlaces y el QR.
- «Invitar por correo a Público» solo abre Comunicaciones con una plantilla redactada (`origen: registro:<dirección>`): el envío lo aprueba el equipo.
- Pruebas: `tests/test_registro.py`.

**Página vendedora** (pedido del usuario, 2026-12-20: «tiene que ser vendedora»):
- **Lo que vende sale de la base** (`sitio/vitrina.py`, caché como los catálogos): cifras del inicio y Nosotros (años, `cifra_socios`, profesionales en eventos los últimos 12 meses = asistentes de Zoom + inscritos marcados, `eventos.asistentes_de`, y N.º de la última revista, `biblioteca.numero_revista`; `cfg.cifras` solo agrega; la comunidad se describe sin cifras ni porcentajes: decisión del usuario, 2026-12-20, «sé más reservado»), foto de portada (`portada_foto` o la primera foto del evento más reciente) y fotos recientes. Los textos son de `/sitio/contenido` → «Portada y beneficios»: `portada_titulo`, `lema`, `beneficios` (el ícono se elige por palabras del título, `icono_beneficio`), `testimonios` (solo con autorización), `ifa_titulo`/`ifa_texto` (sección «Nuestra red internacional»: ILADT, del que IPIDET forma parte, IFA e IFA Perú; tono sobrio) y `enlaces_interes` (logos en `estatico/img/enlaces/`, traídos de ipidet.org). Nosotros tiene `hitos`.
- **Imágenes prediseñadas** (`sitio/portadas.py`): todo evento y publicación sin imagen propia tiene una portada SVG 16:9 armada con su título, tipo, fecha y expositores o autores (`/web/portada/evento/{id}.svg`, `/web/portada/biblioteca/{id}.svg`; solo de lo que la web muestra; caché larga con `?v=` = huella de los datos). El equipo la reemplaza en la ficha del evento («Imagen en la página web» → `portada_web_id`, `POST /eventos/{id}/imagen-web`) o con la portada de la publicación. El flyer se ve completo en la ficha del evento, nunca recortado en una tarjeta. `portadas.titulo_legible` pasa a tipo título lo escrito todo en mayúsculas (conserva siglas de `_SIGLAS` y números romanos).
- **Artículo** (`biblioteca_item.html`): campos `autor_cargo`, `fuente_nombre`, `fuente_url` (crédito «Publicado originalmente en …»: decisión del usuario, se muestran completos con crédito) y `descripcion` como resumen. `biblioteca.bloques` arma subtítulos («## »; los de más de 95 caracteres son preguntas de entrevista), listas («- », «Término: texto» en negrita) e índice; `minutos_de_lectura`, compartir (LinkedIn, WhatsApp, copiar), «Cómo citar», invitación final y `relacionados`. `migrate_web_vendedora.py` limpió los artículos traídos de WordPress (texto original en `parrafos_original`).
- **«Para ti»** en Mi cuenta (`rutas._para_ti`): próximo evento, grabaciones que ya puede ver, la revista y su año en IPIDET; invita a exponer o publicar.
- Plantillas de Comunicaciones para Público (`origen: web_vendedora`): gracias por asistir, invitación a asociarse y próximo conversatorio, con `[COMPLETAR]`.

**Revisión de un asociado (2026-12-23):**
- **Próximos y realizados, separados** (inicio y Eventos): `proximos_eventos` (una fila por evento, con «Inscribirme» según `eventos.estado_inscripcion`) y las tarjetas de lo realizado, con «Con grabación». Sin próximos, invita al boletín. Nunca «Último evento».
- **Asistencia:** un evento muestra cuántos asistieron solo desde `asistentes_minimo` (Contenido; 100). Única puerta: `eventos.asistentes_a_mostrar`. El inicio muestra el acumulado de 12 meses redondeado hacia abajo («+400 asistentes»: son asistencias, no personas distintas).
- **Logos:** solo de las redes propias (`vitrina.REDES_PROPIAS`: ILADT, IFA, IFA Perú). SUNAT, Tribunal Fiscal, OCDE y OMC van como enlace de texto con aviso de que no hay alianza ni respaldo.
- **Vista previa al compartir** (Open Graph, `sitio/compartir.py`): JPEG 1200 × 630 dibujado con las tipografías de `sitio/fuentes/` (`/web/compartir/…jpg`; WhatsApp no acepta SVG) o la imagen propia del evento o la publicación. Las direcciones completas salen de `url_base` (Contenido): si la página cambia de dominio, actualizarla.
- **Boletín:** exige marcar la autorización (Ley 29733) y guarda `publico.consentimiento_boletin` {fecha, texto, origen}. El texto está en `web_publica.TEXTO_CONSENTIMIENTO` y en `_macros.html`: deben ser iguales (hay prueba).
- **Cuota y requisitos en el inicio:** precios de Productos y `requisitos_resumen` (Contenido). El monto de la cuota de ingreso no se publica.
- Los buscadores de Eventos, Grabaciones y Biblioteca ignoran tildes y buscan también por expositor o descripción. Testimonios: del segundo en adelante salen en su propia fila del inicio.

**Menú:** a un socio activo no se le muestra Admisión (ni «Quiero asociarme» en la portada): ve Mi cuenta. A visitantes y cuentas que no son socias, sí.

**Nombres:** «página web» es el sitio público; «panel de administración» es la plataforma interna (así lo pide el usuario).

**Mockups** (`mockup_*.html` en la raíz): referencia de diseño, no son la web. Se generan con `python mockup_assets/generar_mockups.py`; no editar los HTML a mano. Cambiar la web no cambia los mockups, ni al revés.

---

## 30. Egresos {#egresos}

`/egresos` (módulo `webapp/egresos.py`, permiso `egresos`) reemplaza la hoja «INGRESOS Y EGRESOS». Decisiones del usuario (2026-11-28):

- **Flujo:** el administrador registra → el tesorero aprueba → el administrador paga en BCP Telecrédito (fuera de la plataforma) y lo marca pagado con fecha, **N.º de operación del banco (obligatorio)**, cuenta de IPIDET, medio y comisión si el banco la cobró en el mismo cargo. El tesorero puede observar (vuelve a «Por aprobar» con el motivo). Quien registra no aprueba su propio egreso; cambiar el monto o la retención de algo aprobado lo devuelve a aprobación; todo se edita, también lo pagado (pedido del usuario, 2026-12-13; solo lo anulado no): si cambia lo que se paga de un egreso que está en un pago, el total del pago se recalcula y su conciliación con el banco vuelve a pendiente; si estaba conciliado suelto, Bancos lo marca «por revisar». Anular lo pagado pide la acción `egresos.anular_pagado` (sección 14).
- **Aprobación del tesorero: apagada** (decisión del usuario, 2026-12-13: «por el momento, quita eso de la aprobación del tesorero»). Es el ajuste `config.egresos_config.aprobacion_tesorero` (Egresos → Configuración, solo admin): apagado, `egresos.pagables()` = registrado y aprobado, lo registrado se muestra «Por pagar» (`estados()`), no hay pestaña «Por aprobar» ni botones de aprobar/observar, y un cambio de monto no vuelve a aprobación. Encendido, vuelve todo lo de abajo. Ningún dato se reescribe al cambiarlo.
- **Quién aprueba (si se enciende):** quien ocupe HOY el cargo de tesorero en el consejo (`organizacion.quien_ocupa`, cargo en `config.egresos_config.cargo_aprobador`, por defecto «Tesorero»). La persona cambia cada cierto tiempo: se consulta en cada aprobación y nunca se guarda una lista. Aprueba con un usuario del panel cuyo correo esté en su ficha de socio (la pantalla avisa si le falta usuario o acceso a Finanzas). Cada aprobación guarda `aprobado_por_nombre`, `aprobado_cargo` y `aprobado_member_id` de ese día. Cargo vacante = aprueba un admin.
- **Archivos:** enlaces al Drive (`archivos`). No se suben archivos ni XML, no se registra desde la cola de correos y no hay Telegram (lo pidió el usuario).
- **Montos:** `monto` siempre en soles (en dólares: `monto_original` × `tipo_cambio`); `retencion` es un campo y se paga `monto - retencion`.
- **Reembolsos:** `reembolsar_a_id` = FK a `proveedores` (decisión del usuario, 2026-12-13: «que esté ligado a proveedores»). La persona se elige o se registra desde el egreso (buscador «Reembolsar a» + modal con tipo «Persona», DNI o RUC, cuenta y CCI); su nombre y cuenta se leen del proveedor al mostrar, nunca se copian. Los proveedores tienen `tipo` (empresa | persona). **Vista «Reembolsos»** (`/egresos/reembolsos`, `egresos.reembolsos`, pedido del usuario, 2026-12-31): cada transferencia (pago de egresos) con los gastos que devolvió, su operación y si está en el banco; aparte, por persona, lo que falta reembolsar (se registra ahí mismo, por `/egresos/pagar`) y lo pagado sin N.º de operación. Filtros persona, situación, mes y búsqueda, con su Excel. `migrate_reembolsos_proveedores.py` pasó el texto libre anterior a este vínculo.
- **Para revisar:** `observaciones` (sin proveedor en factura o recibo, sin número, comprobante repetido del mismo proveedor, dólares que no cuadran). Nunca impiden guardar.
- Catálogos `categorias_egreso`, `tipos_comprobante_egreso` y `etiquetas_egreso` (Configuración).
- **Excel = lo que muestra la lista** (`egresos_excel.py`): los dos reciben sus filtros de `egresos.filtros_lista`, y el botón envía el mismo formulario de filtros. Un filtro nuevo entra ahí y en ese formulario (hay prueba).
- **Etiquetas** (`egresos.etiquetas[]`, pedido del usuario, 2026-12-31: «Cargado en la plataforma»): un clic en la fila o en la ficha, o a los elegidos (`POST /egresos/etiquetar`). Solo son una marca: no cambian estado, pago ni conciliación. Filtro `etiqueta` = nombre o `sin:<nombre>`. Pruebas: `tests/test_egresos.py`.
- **Importado de la hoja** (`migrate_egresos_hoja.py`): N.º = ID de la hoja; REALIZADO → pagado, PENDIENTE → por pagar, EN REVISIÓN → por aprobar; la diferencia entre monto y pagado en soles es retención; categoría y proveedores recurrentes asignados por palabras del concepto (`categoria_auto`, `proveedor_auto`: se muestran como «auto» para revisar). `archivo_referencia` guarda el nombre del archivo para enlazarlo al Drive.
- **Cargar gastos sin fricción** (pedido del usuario, 2026-12-07: «es un martirio cargar los gastos»): el formulario valida mientras se escribe (concepto, fecha, montos, retención ≤ monto, CCI de 20 dígitos, enlaces https) y avisa sin bloquear (falta el número o el proveedor de una factura, número con formato raro, comprobante repetido del mismo proveedor —`/egresos/api/comprobante-repetido`—, tipo de cambio extraño, fecha futura). Guarda sin recargar; tras registrar, «Registrar otro» conserva fecha, categoría, evento, moneda, tipo de comprobante y a quién reembolsar. «Reembolsar a» sugiere los nombres ya usados, para que los reembolsos de una persona se junten.
- **Proveedores:** se buscan por nombre o RUC dentro del egreso y se crean o editan ahí mismo (modal `_proveedor_modal.html`, también en la lista de proveedores). RUC con dígito verificador (`sitio.ordenes.ruc_valido`) y sin repetir (`/egresos/api/ruc`), cuenta de 6 a 20 dígitos, CCI de 20. **Un egreso guarda solo `proveedor_id`**: nombre, RUC y cuentas se leen del proveedor al mostrar (lista, ficha, Excel, Bancos), así que corregir un proveedor corrige todos sus egresos. Nunca copiar datos del proveedor al egreso.
- Lista: los contadores de las pestañas y los resúmenes salen de una sola consulta (`$facet`).
- **Pago de egresos** (`egresos.pagos_col` = `egresos_pagos`, decisión del usuario 2026-12-13: «lo que liga es el número de operación, porque ese será el que usaremos también en los cierres»): marcar pagados crea UN pago por operación del banco con `numero`, `fecha`, `operacion` (+ `operacion_n` normalizada, única entre vigentes), `egreso_ids`, `total` (suma de lo que se paga, neto de retención), `comision` (incluida en el mismo cargo), `beneficiario`, `cuenta_origen`, `medio_pago`, `origen` (egresos | banco). Cada egreso guarda `pago_id`. `crear_pago` valida: operación obligatoria, un solo beneficiario (una transferencia va a una cuenta: varios gastos a una persona sí; a dos personas, dos pagos) y egreso sin otro pago. **Si la operación ya es un pago vigente, los egresos se suman a ese pago** (`_sumar_a_pago`, pedido del usuario 2026-12-13: un reembolso de varios gastos se registra egreso por egreso con la misma operación): solo si todos sus egresos de hoy van al mismo beneficiario; toman la fecha del pago, el total se recalcula y, si estaba conciliado, vuelve a pendiente. Mientras se escribe la operación, el campo (`_egresos_operacion.html`, `GET /egresos/api/operacion`) avisa a qué pago se sumará. **«Es un reembolso a»** (`campo_reembolso`, en «Registrar el pago», «Guardar operación», el pago con varios elegidos y «Editar» del pago; pedido del usuario 2026-12-14): la persona elegida queda en «Reembolsar a» de los egresos que se pagan **y de los que ya tiene esa operación** (`aplicar_reembolso`); así los gastos de distintos proveedores que reembolsas a una persona van en un solo pago. Es explícito (nunca se deduce) y no pisa un egreso que ya se reembolsa a otra persona. La lista muestra en cada pagado «Op. N.º · n egresos» (`resumen_pagos`, una consulta) y buscar encuentra por operación.
- **Orden por fecha de pago** (decisión del usuario, 2026-12-13: «la fecha que debe ordenar todo es la fecha de pago»): lista, Excel, filtro de mes y resúmenes por mes usan `fecha_pago` y, si aún no se paga, `fecha_documento` (`_FECHA_ORDEN`, `_ordenados`). Anular un egreso lo saca de su pago (`quitar_de_pago`). **El pago se corrige** en la ficha de cualquiera de sus egresos (recuadro «Pago N.º …» → «Editar»: fecha, operación, comisión, cuenta, medio; `editar_pago`, `POST /egresos/pagos/{id}/editar`) y llega a todos sus egresos; «Sacar este egreso del pago» (`POST /egresos/{id}/quitar-del-pago`) lo deja pagado sin operación. Si el pago estaba conciliado y cambia la operación, la comisión o sus egresos, esa conciliación vuelve a pendiente (`_soltar_del_banco`) para ligarla de nuevo. Falta confirmar con una constancia que el N.º de Telecrédito sea el mismo del estado de cuenta.
- **N.º de operación en la ficha:** al pagar (formulario «Registrar el pago») y, en un egreso que ya figura pagado sin pago de egresos (los importados de la hoja), «Guardar operación» (`POST /egresos/{id}/operacion` → `crear_pago`, sin cambiar el estado). En la lista, «Pago con N.º de operación…» lo hace con varios elegidos a la vez: los por pagar pasan a pagados y los pagados sin operación la reciben sin cambiar su estado (todos en un solo pago de egresos, un solo beneficiario).
- **Eliminar** (lista: papelera por fila y «Eliminar» para los elegidos; `POST /egresos/{id}/eliminar` y `/egresos/eliminar`): solo lo registrado por error. Lo pagado, lo que está en un pago de egresos o lo conciliado con el banco se anula, no se borra (`motivo_no_eliminar`). Guarda copia en `egresos_eliminados`.
- **Nombre propuesto del documento** (`nombre_documento`, mismo cálculo en la ficha con `nombreDoc`), con la costumbre del equipo: `DD.MM.AAAA_EG-082_RH E001-153_<proveedor o persona o concepto>`; en cada fila con «Copiar».
- **Documento al Drive** (`webapp/drive.py`, `POST /egresos/{id}/documento`; decisión del usuario: el archivo no se guarda en la plataforma, sí en el Drive): se valida por firma de bytes (PDF, JPG, PNG, XML, ZIP, DOCX, XLSX; 15 MB) y se sube con el nombre propuesto a «IPIDET — Documentos de egresos / AAAA / MM Mes» (carpetas que crea la propia plataforma, permiso `drive.file`); en el egreso queda solo el enlace (`archivos`). Al registrar un egreso nuevo con un documento elegido, se sube y luego se vuelve a la lista. Se conecta una vez con `python conectar_drive.py` (variables `GOOGLE_DRIVE_*`); sin ellas la ficha lo dice.
- **Al registrar un egreso nuevo** se vuelve a la lista de egresos con el aviso (pedido del usuario, 2026-12-13). La ficha de un egreso tiene también «Registrar egreso» arriba (2026-12-14).
- **Pago al registrar** (pedido del usuario, 2026-12-14): el formulario nuevo tiene «Ya está pagado: registrar el pago ahora» (fecha, operación, comisión, cuenta, medio). Al guardar se crea el egreso y su pago con `crear_pago` en el mismo paso; si el pago falla (p. ej. otra persona en esa operación), el egreso queda registrado y se abre su ficha con el motivo. Solo sin aprobación del tesorero.
- **«Buscar en el banco»** junto al N.º de operación (`campo_operacion`, `GET /egresos/api/movimientos?fecha=&monto=`): lista los cargos de los estados de cuenta cargados de 4 días antes a 4 después de la fecha de pago, primero el monto exacto, con su pago de egresos si ya lo es. Un clic copia la operación. Solo lista: quien registra elige (nunca se liga solo). Si ese mes no está cargado, lo dice.
- Pendiente: gastos fijos que se crean solos cada mes y reportes por evento. Telecrédito no (decisión del usuario). La conciliación con el banco está en la sección 31: la lista muestra «En el banco» o «Sin conciliar» en cada pagado.

---

## 31. Bancos y conciliación {#bancos}

`/bancos` (módulo `webapp/bancos.py`, lector `webapp/bancos_bcp.py`, permiso `bancos`). Decisión del usuario (2026-12-07): cada mes se sube el estado de cuenta del banco (PDF del BCP) y cada movimiento se liga a lo que ya está en la plataforma, para cuadrar la caja. Debe verse bien y ser útil (tarjetas, gráficos, sugerencias de un clic).

- **Carga** (`bancos.cargar`): `bancos_bcp.leer` valida el resumen del mes (A+B+C−D−E+F−G=H), que los movimientos sumen lo del resumen y el saldo corrido saldo por saldo; si algo no cuadra no se carga nada. El mismo PDF dos veces se rechaza (`huella`), un período ya cubierto también, y un movimiento repetido no se duplica (`clave`). Avisa si el saldo anterior no es el final del mes previo cargado. El PDF no se guarda (opcional: enlace a Drive en `archivo_url`).
- **Colecciones:** `bancos_estados` (cuenta, período, resumen, totales) y `bancos_movimientos` (fecha, descripción, operación, monto ±, saldo, `conciliacion` {estado, origen manual|automatico|regla, vinculos [{tipo, id, numero, monto, etiqueta}], categoria, diferencia, nota}, `claves`).
- **Conciliar = ligar por FK (R8)** a `pago`, `cuota`, `parcial` (de `payments`), `comprobante`, `orden` (web), `egreso` o `pago_egreso` (pago de egresos, que reserva sus egresos; un egreso que está en un pago no se liga suelto); o clasificar con el catálogo `categorias_movimiento_banco` (Configuración). Si lo ligado no suma lo del banco, la diferencia lleva categoría (p. ej. comisión de Niubiz). **Nunca cambia el estado de pagos ni egresos (R3).**
- **Lectura en bloque** (2026-12-23): la pantalla del mes y `auto_conciliar` ponen un `bancos_lote.Lote` en `cache["lote"]`: cada colección se lee una vez (de ~450 consultas y 40 s a ~22 y 3 s). `_candidatos` tiene dos caminos que deben dar lo mismo: la base y `_candidatos_del_lote`; si cambias un filtro, cámbialo en los dos (`tests/test_bancos_lote.py` los compara). `conciliar` valida siempre contra la base, sin lote, y tras ligar algo se empieza un lote nuevo. Las cargas de archivos corren en un hilo aparte y de a una (`_CANDADO_CARGA`).
- **Un registro se concilia una sola vez:** `claves` con índice único disperso; un comprobante o pedido web reserva también las claves de los pagos que salda (no se cuenta dos veces el mismo dinero). Sin vínculos no se guarda `claves`.
- **Solo por llaves exactas, nunca adivinando** (decisión del usuario, 2026-12-13: «tienen que estar ligados con algún campo en específico. No adivinar nada»). `auto_conciliar` liga solo (origen «llave», insignia «Por llave») cuando hay llave: el **N.º de operación del banco** guardado en el pago, la cuota, el pago parcial (campo `operacion` en Cobranzas), el pedido web o el pago de egresos, y el monto cuadra al céntimo (`_por_llave`, `_por_operacion_ingresos`; `bancos_bcp.normal_operacion` compara sin ceros a la izquierda); o el depósito de Niubiz con todas sus ventas por su ID de operación y un solo depósito posible (`bancos_niubiz.depositos_posibles`). Nada por DNI más monto, cercanía de fechas ni «monto único»: eso lo decide una persona. Las sugerencias (`_puntaje`, `_combinaciones`: DNI, cuenta destino, mismo dueño, fechas) solo ordenan la lista para quien concilia. **Al ligar a mano** (o «Está bien» en algo ligado antes) `_completar_desde_banco` copia del banco el N.º de operación y la fecha que le falten al registro (nunca el estado), y varios egresos sueltos ligados a un cargo forman su pago de egresos (la diferencia con categoría queda como su comisión): así la próxima vez hay llave. Un cargo sin egreso trae «Registrar egreso» (`/egresos/nuevo?monto=&fecha=&concepto=&notas=`).
- **Cruce abono ↔ comprobante** (`webapp/cruce.py`, pedido del usuario 2026-12-29: «las sugerencias casi ninguna coincidió»): un solo motor para los dos lados. Compara lo que el banco dice de quien paga (DNI o RUC tras «EFECTIVO», nombre cortado tras «DE …», N.º de la factura escrito por el cliente, mismo depositante de antes) con cada comprobante o cuota por cruzar, sin límite de fechas, y muestra las razones («Coincide: …»). **Ordena, nunca liga solo.**
  - `sugerencias` de un abono: `fuerte` = se sabe quién pagó (o es el único con ese monto y esa fecha de pago); si solo coincide el monto, que se repite para todos, se muestra como lista plegada y no como sugerencia. Lo pagado con tarjeta no se sugiere en otros abonos.
  - «Buscar comprobante» (`buscar_en_bancos`) abre ya con lo que falta cruzar y busca por asociado, empresa, RUC, DNI, N.º, concepto o monto, sin tildes; lo ya cruzado sale al final con su abono. Después van los pagos y pedidos sin comprobante (`_sin_comprobante`).
  - **Un vínculo puede llevar `monto` y `cuota`** (`bancos._conciliar_por_partes`): una factura en dos depósitos, una cuota al crédito o varios comprobantes en un abono se ligan desde Bancos y forman su depósito.
  - En Comprobantes, «Ligar con el banco» (`_deposito_ingreso.html`, `abonos_para`) busca en todos los abonos cargados por N.º de operación, texto, monto o fecha (dd/mm); se elige y se liga en el acto (`movimiento_id`). Si falta otra parte, la ventana sigue abierta. «Cobrar cuota» lleva a esa misma ventana: el N.º de operación se escribe en un solo lugar.
  - **N.º de operación de la constancia** (decisión del usuario, 2026-12-29: primero ve la constancia y registra el comprobante; el banco lo revisa días después): se anota en el constructor, sección Pago («Pagó en más de un depósito» = una fila por operación con su monto y fecha), y se guarda en `comprobantes.constancias` [{operacion, operacion_n, monto, fecha}] (`ingresos.limpiar_constancias`). **No es un depósito** (puede ser el N.º del banco de quien pagó): es una llave que espera. `bancos._por_constancia` liga solo si lo anotado con esa operación suma el abono al céntimo, a lo más 45 días, y no hay dos abonos iguales; corre al cargar el banco y, si el abono ya estaba, al emitir, editar o importar el XML (`ingresos.ligar_constancias`; nunca con un borrador). Un depósito que pagó varios comprobantes = la misma operación anotada en cada uno (avisa, no impide). Al crédito no se anota: se liga cuando el banco lo muestre. La lista dice «Op. … · por ver en el banco» y se busca por ese número.
  - **Banco de origen** (pedido del usuario, 2026-12-29): `comprobantes.banco_origen` (catálogo `bancos`), en la misma sección Pago. Una transferencia de otro banco no dice quién pagó, pero sí desde dónde («TRANSF.BCO.BBVA», «BCO.SCOT»): `cruce.mismo_banco` lo compara por sus cuatro primeras letras, sube el que coincide, baja el que contradice y, si es el único de ese monto en fechas cercanas, es sugerencia firme. **No es una llave: no liga solo.** Llega a los pagos que salda donde falte (`db._banco_origen_a_pagos`). Al crédito no se pide.
  - Pruebas: `tests/test_cruce.py`.
- **Quién hizo cada abono: «Pagos recibidos» de Telecrédito** (`webapp/bancos_ordenantes.py`, colección `bancos_ordenantes`; pedido del usuario, 2026-12-29). Telecrédito tiene tres pestañas, cada una con su Excel: Pago a proveedores (nombre, RUC, N.º de factura), Transferencias (nombre) e Interbancarias (nombre, banco y N.º de operación del banco de origen). Se suben en Bancos → «Actualizar el banco durante el mes», juntos con los movimientos y el reporte de Niubiz, en cualquier orden (`bancos._cargar_archivos` reconoce cada uno por su contenido).
  - Cada fila se une a **su** abono (`bancos_movimientos.ordenante`): por operación o N.º de documento, o por día (±3), monto y descripción, solo si no cabe otra posibilidad; con dos iguales no elige. Si el banco se carga después, se une entonces (`bancos_ordenantes.unir`).
  - El motor de cruce lo usa (`cruce.quien_paga`, `_nombre_completo_coincide`): un nombre identifica y sugiere, **no liga solo**. Llaves nuevas que sí ligan: la operación del banco de origen anotada de la constancia (`cruce.operaciones_de`) y N.º de factura + RUC + monto exacto a la vez (`bancos._por_documento`).
  - «BCO.INTEABONO» no es Interbank: es un abono interbancario de proveedores, sin decir el banco. Las ventas con Amex las deposita «COMPANIA DE SERVICIOS CONEXOS EXPRESSNET»; la regla «abono neto» EXPRESSNET (medio «American Express») reconoce ese nombre y propone las ventas de esa marca por depositar (`tarjetas.grupo_de_otra_red`): se propone, no se liga sola, y con dos posibilidades no elige. No hace falta el reporte «Mis ventas» de Niubiz: la página web guarda la marca de cada tarjeta.
- **El DNI del depósito completa la ficha** (decisión del usuario, 2026-12-29: casi ningún socio lo tenía): al ligar un abono con DNI a un comprobante de un asociado sin DNI, `bancos.dni_del_deposito` consulta de quién es y, solo si es la misma persona, **pregunta** antes de guardarlo. En lo ya ligado, botón «¿Es el DNI de …?». Nunca reemplaza un DNI; si es de otro, `dni_de_otro` y no vuelve a preguntar. Pide permiso para editar Socios. Pruebas: `tests/test_ordenantes.py`.
- **Comprobantes y banco** (`/bancos/comprobantes`, `control_comprobantes`; pedido del usuario 2026-12-14: «que no queden al aire, tienen que conversar»): cada comprobante vigente del año queda en un solo grupo (`GRUPOS_COBRO`): **en el banco** (él, su pago o su pedido web conciliado: `marcar_en_banco`), **por cobrar** (crédito con cuotas pendientes o marcado `comprobantes.cobro_pendiente` = «aún no se cobra»), **cobrado fuera del banco** (`comprobantes.cobro_fuera_banco` {motivo del catálogo `motivos_cobro_fuera_banco`, nota, usuario, fecha}), **sin depósito** (su mes tiene estado de cuenta y no está en el banco: hay que ligarlo o explicarlo; meta: cero) y **sin estado de cuenta** (falta cargar ese mes). La fecha es la de cobro (`fecha_pago`, la última cuota cobrada o la emisión). Las marcas nunca tocan pagos (R3) y se quitan con «Quitar».
- **Un abono = varias ventas con tarjeta:** en «Ligar» (buscar a mano) el botón «Ventas con tarjeta cerca de esta fecha» (`ventas_con_tarjeta`, `GET /bancos/movimientos/{id}/tarjeta`) lista los pagos con tarjeta sin conciliar de los 20 días anteriores (medios de las reglas «abono neto»). Se marcan los que forman el abono y la diferencia va como comisión. Solo lista: no liga solo.
- **Un cargo = un pago de egresos con todos sus egresos:** bajo el movimiento (conciliado o sugerido) se listan los egresos del pago con su monto y enlace (`_egresos_del_pago`); el enlace del pago abre en Egresos todos los de esa operación.
- **Excel para contabilidad** (`webapp/bancos_excel.py`, botón «Descargar para contabilidad»; pedido del usuario 2026-12-14: «lo ven personas: detallado, vistoso, legible, sin saturar»): hojas Resumen (saldos con fórmulas y diferencia que debe ser cero, composición, avance, índice con enlaces), Ingresos y Egresos (cada movimiento del banco en verde y debajo, agrupables, sus documentos: comprobante o pago con cliente y RUC/DNI; egreso con proveedor, RUC, documento, **nombre del documento** (el mismo `nombre_documento` propuesto en la plataforma, para cruzar con la carpeta de archivos), categoría y reembolso; columna de comisión o diferencia), Gastos bancarios, Pendientes (ámbar), Extracto del banco (con columna «Tipo»: Ingreso, Egreso, Gasto bancario, Otro abono o Por conciliar, según cómo se concilió — `tipo_movimiento` —, y subtotales por tipo) y No están en el banco. Arial, fechas reales, montos `#,##0.00`, totales con SUMA, encabezado fijo, filtros, A4. Trae lo ligado en pocas consultas (`_Precarga`). Verificado abriéndolo en Excel: 0 errores y saldo calculado = saldo del banco. 
- **Reglas** (`config.bancos_config.reglas`, editables en Bancos): «la descripción contiene X» → categoría (comisiones, ITF, envío de estado de cuenta, mantenimiento) o «abono neto» (Niubiz: busca pagos con esos medios —varios separados por comas: Niubiz, PAGO WEB, WooCommerce— y deja la diferencia como comisión).
- **Avisos de abono de Niubiz** (`webapp/bancos_niubiz.py`, colección `bancos_avisos`, pantalla `/bancos/niubiz`; decisión del usuario 2026-12-07: «no duplicar esfuerzos» con la cola de correos). Cada depósito de Niubiz trae un correo «Tus ventas ya fueron abonadas» con ventas, comisión, IGV de la comisión, cargo anterior y total abonado. `leer_aviso` lo lee sin IA (formato fijo) y solo lo acepta si cuadra al céntimo. Un solo registro por fecha y monto (`clave`), llegue por donde llegue:
  - **Cola de correos:** `agente_correo.procesar_mensaje` → `bancos_niubiz.desde_la_cola` lo registra al llegar y deja el correo «ignorado» con el resumen y `correos.niubiz_aviso` (enlace «Abono de Niubiz en Bancos» en la cola). Sin borrador, sin Telegram.
  - **Lo que no pasó por la cola:** `revisar_correo` busca en los dos buzones (`GmailClient.buscar`, búsqueda de Gmail): una vez al día desde el ciclo del agente (`revisar_si_toca`; la primera vez trae todo), al cargar un estado de cuenta y con «Revisar el correo» en `/bancos/niubiz`. Si el correo está en la cola, se le une.
  - **Al conciliar:** un abono con regla «neto» busca su aviso (`aviso_de`: mismo monto abonado, de 3 días antes a 2 después, sin usar por otro movimiento). Con aviso, las ventas se buscan por el monto exacto del aviso (`_sugerencias_con_aviso`, cerca del día anterior al abono) y la diferencia queda desglosada en `conciliacion.aviso.desglose`; si una sola venta o combinación cuadra, se liga sola («automatico», para revisar). Sin ventas que sumen el aviso, la pantalla lo dice y manda a Pedidos de WordPress o Cobranzas. Sin aviso, sigue el cálculo con comisión variable.
  - **Niubiz no avisa por correo todos los depósitos** (verificado 2026-12-07: en ene.–feb. hubo 13 ventas con tarjeta y un solo correo de abono). La fuente completa es el reporte del portal (siguiente punto); el correo queda como respaldo.
- **Reporte de Niubiz en Línea** (decisión del usuario 2026-12-07: desglosar cada depósito venta por venta). En `/bancos/niubiz` se sube el Excel (o CSV) «Mis depósitos — detalle» (`bancos_niubiz.leer_reporte` / `cargar_reporte`); se puede subir cualquier tramo, también repetido. Cada fila va a `bancos_niubiz_ops` (clave: `venta|<ID operación>`; cargos por contenido y orden; «Saldo deudor al …» aparte). `_depositos` rehace cada depósito en orden de fecha arrastrando la deuda (el mantenimiento mensual, sin ventas, queda como deuda y se descuenta del siguiente depósito; un «Saldo deudor» del reporte manda) y lo guarda en `bancos_avisos` con `fuente: "niubiz_portal"`, `detalle` (cada venta) y `desglose` (comisión, IGV, costo por transacción, deuda descontada). Si el mismo depósito llegó por correo, el aviso del correo queda `reemplazado_por` y le pasa su correo y su movimiento del banco. Verificado: las sumas por tramo cuadran al céntimo con el «Total depositado» del portal.
  - **Cada venta con su registro, solo por llaves** (`bancos._registros_de_venta`): 1) página web propia: el pedido cuya pasarela guarda ese ID Operación (`web_ordenes.pasarela.transaccion` = `TRANSACTION_ID` de Niubiz); 2) WordPress, mientras exista (se dejará de usar: todo desarrollo nuevo va a la página web propia): `enlazar_pedidos_wc` une la venta al pedido cuyo «Transaction ID» (nota que escribe el complemento de Niubiz, `transaction_id_de_pedido`) es el ID Operación, y el pago es el marcado `WC#<pedido>`; si ese pago tiene comprobante por el mismo monto, se liga el comprobante (lo que entró: así una venta de 780 no se lee como el pago de 350 del producto). `reenlazar()` lo rehace todo. Verificado el 2026-12-13: las 78 ventas de 2026 tienen su pedido por Transaction ID. Las ventas sin llave muestran qué corregir (`pista_venta`). Las ventas con Amex no están en el reporte de Niubiz (las liquida otra entidad).
- **Sincronizado:** al abrir un mes, `_revisar_vinculos` marca «por revisar» lo ligado que luego se anuló, dejó de estar pagado o cambió de monto. Los módulos muestran su estado con `marcar_en_banco` (Egresos y Comprobantes: «En el banco dd/mm»).
- **Cuadre** (pantalla del mes y Excel): saldos del banco, % conciliado, saldo día a día, cuadre por grupo (ingresos por tipo, egresos, categorías) y «En la plataforma, pero no en el banco» (`fuera_del_banco`: pagos, cuotas, parciales, pedidos web y egresos pagados del período sin conciliar en ningún estado cargado).
- Colores de los gráficos (validados con el script de dataviz): abonos `#33703b`, cargos `#3d6fc4`. Rojo no: es error o deuda (R11).

- **Varios años y operaciones repetidas** (pedido del usuario, 2027-01-01: «quiero agregar movimientos del 2025»):
  - **La misma operación = los mismos últimos 6 dígitos en fechas cercanas** (`bancos_bcp.fechas_cercanas`, 45 días; 120 al ligar con el banco, donde también coincide el monto). Con varios años cargados los 6 dígitos se repiten: nunca buscar por `operacion_n` sin la fecha. Un depósito se busca con `ingresos.vigente_de(op_n, fecha)` y un pago de egresos con `egresos.pago_de(op_n, fecha)`. Si el número existe pero en otra época, la pantalla lo avisa (`otra_fecha`) por si la fecha está mal escrita.
  - **Control de duplicados** (`webapp/duplicados.py`, `GET /bancos/duplicados`, en Bancos y en Salud): movimientos del banco repetidos, operación en dos depósitos o dos pagos, operación ligada a otra cosa en Bancos o que suma más que el banco, la misma constancia en varios comprobantes, pagos web o cobros, y comprobantes depositados de más. Solo lee; lo que un solo abono cubre completo no se marca.
  - **Estados de cuenta por año** (`bancos.por_anio`): el gráfico de la cuenta se elige entre «Últimos 12 meses», cada año y «Comparar años» (`datos_comparar`: ingresos y egresos de dos años, mes a mes; los totales suman solo los meses completos cargados en ambos); cada año con sus 12 meses (cargado o «Falta»), totales y tabla. `bancos.continuidad` avisa si falta un mes o los saldos no siguen; se calcula al mostrar, así se cargan en cualquier orden. «Subir estados de cuenta» acepta hasta 12 PDF juntos (`_subir_estados`); uno malo no detiene a los demás.
  - Un abono de más de 120 días antes del comprobante no se sugiere (`cruce._muy_anterior`): es otro pago de la misma persona. Los pendientes de la cuenta y del Inicio son del año que se mira.
  - Pruebas: `tests/test_operaciones_duplicadas.py`.
- **Movimientos previos** (decisión del usuario, 2026-12-20): durante el mes se suben las descargas «Últimos movimientos» del BCP en Excel (`bancos_bcp.leer_movimientos`, `bancos.cargar_movimientos`, `POST /bancos/movimientos`), del rango que sea. Entran a su mes como un estado `previo: True` (huella `previo:<cuenta>:<periodo>`, `cargas_previas`) con movimientos `previo: True`; la llave es fecha + descripción + monto + N.º de operación + cuántas veces aparece ese día (clave `previo|…|n`, índice único (cuenta, clave)): lo repetido de otra descarga no se duplica y un día descargado a medias se completa. **En enero el BCP descarga los movimientos de diciembre con el año nuevo** («31/12/2027»; 2027-01-01): `bancos_bcp.fecha_real` devuelve al año anterior toda fecha futura, también en «Pagos recibidos», y el aviso de carga lo dice. **El BCP puede cambiarle la fecha a un movimiento ya mostrado** (feriados y fines de semana; 2026-12-29: tres del 24 pasaron al 26 y se contaron dos veces): `_con_otra_fecha` lo reconoce por operación completa + descripción + monto a no más de `DIAS_CORRIDO` días, si la descarga ya no lo trae en su fecha anterior, y le cambia la fecha sin perder su conciliación (`fechas_anteriores`); `_par_previo` hace lo mismo con el PDF. Lo que una descarga posterior ya no trae se avisa en la pantalla del mes (`ya_no_estan`), nunca se borra solo. `migrate_movimientos_corridos.py` une los duplicados anteriores; `tests/test_movimientos_corridos.py`. Un mes que ya tiene estado de cuenta no se toca. El Excel no trae saldo por movimiento: se calcula desde el saldo final del mes anterior y se compara con el saldo contable que mostraba el banco al descargar (`resumen.diferencia_con_banco`). Se concilian igual que los demás. Al subir el PDF del mes, `cargar` convierte ese estado en el oficial y cada línea confirma su previo (`_par_previo`: fecha, monto y descripción; si hay varios iguales, la misma operación; si la descripción cambió, fecha + monto + la misma operación por sus últimos 6, solo si es una; `tests/test_previo_a_estado.py`) conservando su conciliación y el N.º de operación completo del Excel; lo nuevo entra pendiente y lo que solo estaba en un previo queda `no_en_estado` (nunca se borra solo). **N.º de operación:** la descarga trae 7 dígitos y el PDF los últimos 6 (verificado con agosto 2026): `normal_operacion` compara los últimos 6. Cada archivo trae su cuenta en la cabecera: una segunda cuenta funciona igual.
- **Depósitos de ingresos** (`webapp/ingresos.py`, colección `ingresos_depositos`; decisión del usuario 2026-12-20): el N.º de operación de un ingreso se escribe **solo en Comprobantes** (menú «⋯» o columna Banco → «Ligar con el banco»). Un depósito = una operación del banco con `partes` [{comprobante_id, cuota, monto}], `total`, `comision` y `abono` = total − comisión, igual que el pago de egresos. **Varios comprobantes en un depósito** (Niubiz junta ventas, menos comisión) y **un comprobante en varios depósitos** (paga en partes; al crédito, por cuota). Si la operación ya es un depósito vigente, se suma a él. La operación debe tener números (`operacion_valida`: el estado de cuenta a veces trae textos como «SUC»). Cobranzas muestra la operación leyéndola del comprobante de cada pago; su campo propio queda solo para pagos sin comprobante. En Bancos: registro `deposito` (monto = total; la comisión es la diferencia con su categoría, la de la regla del abono); `_por_llave` lo liga solo si operación y total − comisión cuadran; un comprobante (o su pago) que está en un depósito ya no se liga suelto. Ligar a mano comprobantes (o pagos con comprobante, por FK) a un abono forma su depósito (`deposito_desde_banco`), también lo ligado por llave. Cambiar un depósito conciliado devuelve su conciliación a pendiente. **Una factura en dos depósitos** (2026-12-23): en Comprobantes se registra cada operación con su monto («Monto de este comprobante en el depósito»; no deja pasar de lo que vale); en Bancos cada abono se liga solo a su depósito por llave. Desde Bancos también se liga por partes, indicando cuánto (`cruce`). `marcar_en_banco` la da «en el banco» solo cuando todos sus depósitos están conciliados y ya se depositó todo (al crédito, por cuota), con la fecha del último (`tests/test_deposito_partido.py`). **Registrar o corregir un depósito en Comprobantes lo liga en el acto** con su abono si ya está en Bancos (`bancos.ligar_operacion`, solo por llave: operación y monto exactos), y `ingresos._cabe_en_el_banco` no deja que un depósito pase de lo que entró al banco con esa operación (así no se suma por error a la operación de otro cliente). **Quitar en Bancos** la conciliación de un abono anula el depósito que se formó al ligarlo, si nadie lo cambió después (`ingresos.deshacer_de_banco`); antes quedaba vivo y sus comprobantes seguían «depositados». Comprobantes encuentra un comprobante por el N.º de operación de su depósito (`get_comprobantes_unified`, últimos 6 dígitos); en Bancos el depósito muestra sus números de comprobante y enlaza directo al comprobante si es uno solo. El Excel de contabilidad trae la columna «N.º de operación» y el de la conciliación desglosa el depósito por comprobante. `migrate_depositos_ingresos.py` formó los depósitos de lo ya conciliado.

- **Ligar en Bancos cobra la factura al crédito** (decisión del usuario, 2026-12-29: «tiene todo que funcionar como un ecosistema»; antes seguía el botón «Cobrar cuota»): al conciliar un abono con su depósito, su factura o sus pagos, `bancos.cobrar_creditos` marca cobradas las cuotas que el banco cubre completas, con la fecha del abono (`cuotas_credito[].por_banco`), y `db.cobrar_segun_banco` pone la factura en «cobrado» y sus pagos en «pagado» (R3, por FK). Quitar la conciliación la devuelve a pendiente; lo cobrado a mano no se toca. Un pago en partes queda cobrado cuando las partes conciliadas suman la cuota. `migrate_creditos_segun_banco.py` puso al día lo anterior; `tests/test_credito_banco.py`.

- **Ventas con tarjeta, una por una** (`webapp/tarjetas.py`, arriba en `/bancos/niubiz`; pedido del usuario, 2026-12-26: «un cruce más rápido, efectivo y preciso»). `ventas` junta, sin guardar nada, los pedidos web autorizados por Niubiz (con su ID, tarjeta y hora) y lo cobrado con tarjeta en Cobranzas, desde `INICIO` (nov. 2026: solo hacia adelante), y calcula su estado: `por_abonar` (con la fecha esperada; `atrasada` solo si el banco está cargado hasta entonces), `abonada` (Niubiz ya la depositó, falta conciliar) o `conciliada`.
  - **Con el reporte del portal** se liga solo, por el ID de cada venta: `pasarela.transaccion`, `WC#…` o, en un cobro registrado a mano, el ID completo escrito en su «N.º de operación». Si a una venta le falta el ID y hay un único cobro de ese día y monto, se propone; no se liga sola.
  - **Con solo el correo** (o sin aviso), `grupo_de` compara el abono con el grupo COMPLETO de ventas por depositar de los últimos días seguidos, nunca con una combinación escogida (así fallaba con 7 ventas iguales). Es una propuesta de un clic, no una llave: `auto_conciliar` no la liga. Amex y Diners no entran (las deposita otra entidad).
  - Al conciliar un pedido web se forma su depósito de ingresos con su comprobante emitido (`_comprobante_de` acepta `orden`) y el depósito reserva también la clave del pedido, para que Pagos web diga «En el banco». Si el reporte llega después y sus ID no son los de las ventas ligadas, la lista marca «No coincide con el reporte».
  - **Un solo lugar para subir** (pedido del usuario, 2026-12-26: «conciliar de manera sencilla»): arriba en `/bancos/niubiz` se eligen el Excel del BCP y el de Niubiz, juntos o por separado; `bancos.cargar_archivos` reconoce cada uno por su contenido, los lee todos antes de guardar y carga primero el banco. No volver a separar los pasos en dos pantallas.
  - La fecha de depósito de Niubiz es posterior a la del banco: al cargar el reporte se revisan los meses con 5 días de margen.
  - La página de WordPress se apaga pronto: no agregar nada para ella. A un cobro con tarjeta registrado a mano se le escribe su ID de Niubiz (15 dígitos, en «Mis ventas» de Niubiz en Línea) en «N.º de operación».
  - Pruebas: `tests/test_tarjetas.py`.

### Lo aprendido de Niubiz y del banco (2026-12-07)

Datos de un caso real, para no volver a descubrirlos. Los montos de ejemplo son inventados (repositorio público).

- **Correo de abono** (`contacto@contactoniubiz.pe`, asunto «Tus ventas ya fueron abonadas», a administración): tabla Importe ventas / Comisión total / IGV Aplicado / Cargo anterior / Total Abonado, «correspondientes al día de ayer» o «al fin de semana». Ya guardado por `parsear`, el texto queda pegado («Importe ventas780.00», «Cargo anterior**- 0.60»): los patrones de `bancos_niubiz._CAMPOS` toleran eso. La fecha del correo puede ser un día antes de la fecha de depósito que muestra el portal (por eso `aviso_de` mira de 3 días antes a 2 después).
- **Niubiz en Línea** (`niubizenlinea.com.pe`, sesión del equipo; nunca escribir su contraseña): «Mis depósitos» (resumen por depósito) y su detalle; «Mis ventas». Cada consulta abarca como máximo ~62 días y la tabla muestra 50 filas. «Descargar reportes» → «Descargar detalle» → EXCEL baja el archivo directo (a veces con un par de segundos de retraso; no pasa por la «Bandeja de procesamiento»). Columnas del Excel: RUC, Cód. Comercio, Fecha y Hora de Operación, Fecha de depósito, Producto («Niubiz Pago Web»), Tipo de Operación, Tarjeta (enmascarada; solo se guardan los 4 últimos), Tipo y Marca de Tarjeta, Importe, Comisión Total, Comisión Niubiz, IGV (solo sobre la parte de Niubiz), Suma Depositada, ID Operación, Código de autorización, Tipo de Abono; también la cuenta del banco pagador (no se guarda). Cargos que aparecen: «Costo por trx liquidada Com Electrónico» (~0,50 + IGV por día con ventas), «Uso del Sist CE otras marcas», «Mantenimiento Pago Web MN» (60 + IGV al mes, el día 25). IPIDET tiene 4 códigos de comercio; en 2026 solo uno tuvo movimientos.
- **La fecha de depósito del portal** puede ser uno o dos días después del abono en el banco y del correo (por eso se busca de 3 días antes a 3 después).
- **Pedidos de WordPress:** todas las ventas con tarjeta de 2026 (78) tienen su pedido, unido por el Transaction ID de la nota del pedido (= ID Operación del reporte). Muchos pagos de Cobranzas de esos pedidos no tienen fecha ni medio de pago, ni la marca `WC#`: sin esa marca no se liga solo (se vincula el pedido en Pedidos de WordPress). «Pronto Pago» se cobra a 750 cuando el producto vale 780: si no se registra el descuento, el pago no cuadra.
- **La «Comisión total» del correo suma dos cosas del portal:** la comisión de la venta y el «costo por transacción liquidada» (céntimos, con su IGV). El IGV del correo también suma los dos.
- **«Cargo anterior» / «Deuda inicial»** es una deuda con Niubiz (mensualidad u otros) que Niubiz descuenta del siguiente abono. La cobradora (Aval Perú, «REQUERIMIENTO DE PAGO NIUBIZ») puede seguir reclamándola después de descontada: antes de pagarla, mirar «Deuda pendiente» en Mis depósitos.
- **Ventas de «otras marcas» (no Visa) no están en «Mis depósitos» de Niubiz** (verificado el 2026-12-14): pasan por la pasarela de Niubiz, que solo cobra «Uso del Sist CE otras marcas» (uno por venta), pero las deposita otra entidad, aparte y con otra descripción en el banco (p. ej. un código numérico seguido de «COMPAN…» en vez de «DE COMPANIA PERUANA DE»), juntando varias ventas y con una comisión mayor. Se concilian con «Ventas con tarjeta cerca de esta fecha»; para que salgan sugerencias, crear una regla «abono neto» con el texto de ese depósito.
- **Medios de pago con tarjeta en Cobranzas:** «Niubiz», «PAGO WEB» y «WooCommerce» (pedidos de WordPress, `pagado_por: WC#…`). Por eso la regla «neto» admite varios medios.
- **Egresos importados de la hoja:** casi todos están «pagado» sin `fecha_pago` (solo `fecha_documento`). Antes de concluir que un cargo del banco no tiene egreso, buscarlo por fecha de documento (así pasó con dos líneas de Entel que sí estaban registradas).
- **Reembolsos en grupo:** IPIDET reembolsa en una sola transferencia varios gastos a quien pagó por la institución (`reembolsar_a_id`). Un cargo del banco = un pago de egresos con todos los gastos de esa persona y un solo N.º de operación (el beneficiario es el proveedor de la persona: `egresos.beneficiario`).
- **Buzón de administración en local:** el `.env` local no tiene `GMAIL_ADDRESS_2`; solo Render lee administracion@. Para revisar ese buzón desde Claude Code se usa el conector de Gmail.

---

## 32. Salud del ecosistema y pruebas {#salud}

**`/salud` → Servicios** (`webapp/servicios.py`, pedido del usuario, 2026-12-31): estado de todo lo que usa la plataforma: Render, MongoDB (espacio), página web y su certificado, dominio (vencimiento, por RDAP), Brevo (cupo), buzones, Claude (gasto), Telegram, SUNAT, RUC y DNI, Niubiz, Zoom, Drive, tareas automáticas y archivo de WordPress.
- Solo lee, en paralelo y con caché; un servicio que no responde sale «Revisar» y no tumba la pantalla. Nunca muestra claves. **APISPERU no se consulta** (ni `/companies`): lo de SUNAT sale de nuestros comprobantes.
- Sin `RENDER_API_KEY` la tarjeta de Render muestra solo lo que sabe el propio servidor. En local, el `.env` puede tener la clave de otra cuenta de Brevo.
- Un servicio nuevo lleva su tarjeta ahí.

**`/salud?vista=registros`** (`webapp/salud.py`, permiso `salud`, 2026-12-23): registros a los que les falta la llave que los une con otro módulo (R16): pagos con empresa o comprobante escritos sin vínculo, pagos sin fecha, cuotas facturadas sin su pago, facturas sin empresa, líneas sin producto, pagos web sin comprobante, empresas por revisar, socios sin vincular a la empresa que pagó su cuota, banco sin conciliar, egresos sin operación o proveedor, socios sin correo habilitado, correos en dos fichas, socios activos sin categoría guardada, retirados sin fecha ni motivo, socios activos con una cuota en «baja», deudas con la cuota que no corresponde a su categoría, cobros anteriores a su primera cuota y cobros que no cuadran con su fecha de ingreso.
- **Solo lee.** No corrige ni sugiere a quién corresponde: enlaza a la pantalla donde se completa. No agregar botones de «corregir todo».
- Mira desde el primer día del mes anterior (lo pasado no se corrige); `?desde=` cambia la fecha.
- Cada revisión declara la sección donde se corrige y solo la ve quien la tiene. Un vínculo nuevo entre módulos lleva su revisión en `salud.revisar`.

**Pruebas** (`tests/`, `unittest`): `tests/__init__.py` levanta un MongoDB local en una carpeta temporal, reemplaza `config.mongo_client` y bloquea internet, así que nunca tocan Atlas, SUNAT ni correos. Todo módulo de prueba importa `tests` antes que `webapp`. Datos inventados. Correrlas antes de publicar un cambio en pagos, comprobantes, empresas o Bancos.
