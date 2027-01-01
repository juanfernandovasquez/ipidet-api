"""Envíos masivos de Comunicaciones: un solo motor para «enviar ahora», «programar» y «repartir en varios días»,
para socios y para Público. Antes había cuatro caminos (enviar, lotes, campañas y programados) y cada uno olvidaba algo:
lo programado perdía los adjuntos y la copia, y un socio repetido en la lista recibía el correo dos veces.

Aquí se arma cada correo, se quita a quien no corresponde y se deja el registro. Nunca decide enviar: eso lo aprueba una
persona en Comunicaciones (`comunicaciones.enviar`).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from html import escape

import webapp.db as pdb
import webapp.mailer as mailer
from webapp import bucle, trabajos, variables_correo as vcorreo

log = logging.getLogger(__name__)

MAX_DESTINATARIOS = 1000
MAX_ADJUNTOS = 8 * 1024 * 1024   # en base64; lo programado se guarda en la base hasta que sale (tope de un documento: 16 MB)
MAX_DIAS = 30
PASO = 10                        # cada cuántos correos se anota hasta quién va


def sin_repetidos(destinatarios: list[dict]) -> list[dict]:
    """Cada persona una sola vez. La llave es correo + socio: dos socios que comparten un correo reciben cada uno el suyo."""
    vistos, salida = set(), []
    for d in destinatarios or []:
        email = (d.get("email") or "").strip()
        clave = (email.lower(), d.get("member_id") or "")
        if not email or clave in vistos:
            continue
        vistos.add(clave)
        salida.append({**d, "email": email})
    return salida


def es_publico(datos: dict) -> bool:
    return (datos.get("filtros") or {}).get("modo") == "publico" or bool(datos.get("publico"))


def _periodo(filtros: dict | None) -> str | None:
    return ((filtros or {}).get("periodo") or "").strip() or None


def quienes_reciben(destinatarios: list[dict], publico: bool) -> tuple[list[dict], dict]:
    """Quita a quien ya no corresponde al momento de enviar: retirados del padrón, correos rebotados y quien no autorizó avisos."""
    lista = sin_repetidos(destinatarios)
    fuera = {"repetidos": len([d for d in destinatarios or [] if d.get("email")]) - len(lista)}
    if publico:
        emails = [d["email"] for d in lista]
        rebotados, sin_avisos = pdb.emails_publico_rebotados(emails), pdb.emails_publico_sin_avisos(emails)
        quedan = [d for d in lista if d["email"].lower() not in rebotados | sin_avisos]
    else:
        retirados = pdb.retirados_de([d.get("member_id", "") for d in lista])
        quedan = [d for d in lista if d.get("member_id") not in retirados or not d.get("member_id")]
    fuera["no_corresponde"] = len(lista) - len(quedan)
    return quedan, fuera


def revisar(asunto: str, cuerpo: str, destinatarios: list[dict], periodo: str | None) -> tuple[dict, str]:
    """(valores por socio, error). Bloquea [COMPLETAR] pendientes y avisos de deuda a quien no debe."""
    if vcorreo.falta_completar(asunto, cuerpo):
        return {}, "El mensaje todavía tiene un [COMPLETAR: …]. Reemplázalo por el dato antes de enviar."
    from config import catalogos
    valores = vcorreo.contexto([d.get("member_id", "") for d in destinatarios], periodo)
    malos = vcorreo.sin_deuda(destinatarios, valores, asunto, cuerpo)
    if malos:
        per = periodo or catalogos.get_periodo_actual()
        nombres = ", ".join(d.get("nombre", "") for d in malos[:5]) + (f" y {len(malos) - 5} más" if len(malos) > 5 else "")
        que = f"la cuota {per}" if "monto" in vcorreo.usadas(asunto, cuerpo) else "nada"
        return valores, (f"El mensaje habla de una deuda, pero {len(malos)} destinatario(s) no deben {que}: "
                         f"{nombres}. Quítalos o filtra por estado «Debe».")
    return valores, ""


def validar(datos: dict) -> tuple[list[dict], dict, str]:
    """(destinatarios, quiénes quedaron fuera, error) de lo que manda la pantalla."""
    asunto, cuerpo = (datos.get("asunto") or "").strip(), (datos.get("cuerpo") or "").strip()
    if not asunto or not cuerpo:
        return [], {}, "Asunto y mensaje son obligatorios."
    if not datos.get("destinatarios"):
        return [], {}, "No hay destinatarios seleccionados."
    if sum(len(a.get("data_b64") or "") for a in datos.get("attachments") or []) > MAX_ADJUNTOS:
        return [], {}, "Los adjuntos pesan demasiado (máximo 6 MB en total). Súbelos al Drive y pon el enlace en el mensaje."
    if sum(len(a.get("data_b64") or "") for clave in ("attachments", "imagenesInline") for a in datos.get(clave) or []) > 2 * MAX_ADJUNTOS - 2_000_000:
        return [], {}, "Las imágenes del mensaje pesan demasiado. Usa imágenes más pequeñas."
    publico = es_publico(datos)
    lista, fuera = quienes_reciben(datos["destinatarios"], publico)
    if not lista:
        return [], fuera, "Ninguno de los destinatarios puede recibirlo (correo rebotado, sin autorización o retirado del padrón)."
    if len(lista) > MAX_DESTINATARIOS:
        return [], fuera, f"Son {len(lista)} destinatarios y el máximo por envío es {MAX_DESTINATARIOS}. Usa filtros más específicos."
    return lista, fuera, revisar(asunto, cuerpo, lista, _periodo(datos.get("filtros")))[1]


def _evento_de(datos: dict) -> str:
    """El evento del que habla el mensaje (no el del filtro): lo manda la pantalla cuando el texto salió de un evento."""
    valor = str(datos.get("evento_id") or "")
    return valor if pdb.ObjectId.is_valid(valor) else ""


def etiqueta_nueva() -> str:
    """Marca del envío en Brevo: con ella se le pregunta después cuántos lo abrieron (webapp/marketing.py)."""
    return "ipidet-" + secrets.token_hex(5)


def armar(datos: dict, destinatarios: list[dict], valores: dict) -> tuple[list[dict], list[dict]]:
    """(mensajes, adjuntos) listos para `mailer.send_bulk`. Misma forma ahora o programado."""
    asunto, cuerpo, publico = datos["asunto"].strip(), datos["cuerpo"].strip(), es_publico(datos)
    corporativa, disclaimer = datos.get("plantilla_corporativa", True), datos.get("disclaimer", True)
    inline = datos.get("imagenesInline") or []
    copias = {}
    if datos.get("cc_secundario") and not publico:
        # Los correos secundarios se leen al enviar: la lista del navegador puede estar desactualizada.
        mids = [d["member_id"] for d in destinatarios if d.get("member_id")]
        copias = {m["member_id"]: [e["email"] for e in m.get("emails") or [] if e.get("estado") == "habilitado" and e.get("email")]
                  for m in pdb.members_col.find({"member_id": {"$in": mids}}, {"member_id": 1, "emails": 1})}
    mensajes, inline_atts = [], []
    for d in destinatarios:
        nombre = d.get("nombre") or ""
        v = {"nombre": nombre} if publico else valores.get(d.get("member_id") or "")
        # En Público el nombre lo escribió un tercero: en el cuerpo (HTML) va como texto.
        html = mailer._render_body(vcorreo.sustituir(cuerpo, {**d, "nombre": escape(nombre)}, {"nombre": escape(nombre)} if publico else v))
        html = f'<div style="color:#475569;line-height:1.7">{html}</div>'
        if inline:
            html, inline_atts = mailer.imagenes_en_texto(html, inline)
        html = (mailer._base_html(html, disclaimer=disclaimer) if corporativa else
                f'<!DOCTYPE html><html><body style="margin:0;padding:0;font-family:Arial,sans-serif">{html}</body></html>')
        m = {"to": d["email"], "nombre": d.get("nombre", ""), "subject": vcorreo.sustituir(asunto, d, v), "html_body": html}
        cc = [e for e in copias.get(d.get("member_id"), []) if e.lower() != d["email"].lower()]
        if cc:
            m["cc"] = cc
        mensajes.append(m)
    logo = mailer.logo_inline_att() if corporativa else None
    return mensajes, ([logo] if logo else []) + list(datos.get("attachments") or []) + list(inline_atts or [])


async def enviar(datos: dict, destinatarios: list[dict], usuario: str, campania: str = "", avance=None) -> dict:
    """Envía y deja el registro (historial, ficha de Público y foto de la deuda si es de cobranza)."""
    filtros, publico = datos.get("filtros") or {}, es_publico(datos)


    def preparar():
        valores = {} if publico else vcorreo.contexto([d.get("member_id", "") for d in destinatarios], _periodo(filtros))
        return armar(datos, destinatarios, valores)

    mensajes, adjuntos = await asyncio.to_thread(preparar)
    etiqueta = etiqueta_nueva()
    enviados, fallidos, errores, detalle = await mailer.send_bulk(mensajes, attachments=adjuntos or None, etiqueta=etiqueta, avance=avance)

    def registrar():
        asunto, plantilla = datos["asunto"].strip(), datos.get("plantilla") or "libre"
        fallaron = {f.get("email") for f in detalle}
        if publico:
            for d in destinatarios:
                if d.get("_id") and d["email"] not in fallaron:
                    try:
                        pdb.log_comunicacion_prospecto(d["_id"], asunto, plantilla_nombre=plantilla)
                    except Exception as e:   # noqa: BLE001 — el correo ya salió: el registro general sigue
                        print(f"[envios] historial de Público: {e}")
        pdb.save_comunicacion_log(asunto, plantilla, {**filtros, "modo": "publico"} if publico else filtros, destinatarios, usuario,
                                  detalle, campania=campania, cuerpo=datos["cuerpo"].strip(), etiqueta=etiqueta, evento_id=_evento_de(datos))

    if enviados:
        await asyncio.to_thread(registrar)
    return {"enviados": enviados, "fallidos": fallidos, "errores": errores or [], "fallidos_detalle": detalle}


_FECHA = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$")


def _guardar(datos: dict, destinatarios: list[dict], usuario: str, cuando: str, **extra) -> str:
    return pdb.create_envio_programado(
        asunto=datos["asunto"], cuerpo=datos["cuerpo"], filtros=datos.get("filtros") or {}, destinatarios=destinatarios, fecha_envio=cuando,
        disclaimer=datos.get("disclaimer", True), imagenes_inline=datos.get("imagenesInline") or None,
        extra={"publico": es_publico(datos), "plantilla": datos.get("plantilla") or "libre", "usuario": usuario,
               "plantilla_corporativa": datos.get("plantilla_corporativa", True), "cc_secundario": bool(datos.get("cc_secundario")),
               "attachments": datos.get("attachments") or [], "evento_id": _evento_de(datos), **extra})


def programar(datos: dict, destinatarios: list[dict], usuario: str) -> list[dict]:
    """Deja el envío para `fecha_peru`, siempre hora de Perú (se guarda en UTC). Con `por_dia`, lo reparte: la misma hora en días seguidos, en orden de la lista."""
    fecha = (datos.get("fecha_peru") or "").strip()
    if not _FECHA.match(fecha):
        raise ValueError("Elige la fecha y la hora del envío.")
    inicio = datetime.fromisoformat(fecha) + timedelta(hours=5)   # Perú (UTC−5) → UTC; no depende del equipo de quien programa
    if inicio < datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10):
        raise ValueError("Esa fecha ya pasó. Elige una que esté por venir.")
    try:
        por_dia = int(datos.get("por_dia") or 0)
    except (TypeError, ValueError):
        por_dia = 0
    tandas = [destinatarios[i:i + por_dia] for i in range(0, len(destinatarios), por_dia)] if por_dia > 0 else [destinatarios]
    if len(tandas) > MAX_DIAS:
        raise ValueError(f"Serían {len(tandas)} días de envíos. Sube la cantidad por día (máximo {MAX_DIAS} días).")
    grupo, salida = secrets.token_hex(6), []
    for n, tanda in enumerate(tandas):
        cuando = (inicio + timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S")
        eid = _guardar(datos, tanda, usuario, cuando, grupo=grupo, parte=n + 1, partes=len(tandas))
        salida.append({"id": eid, "fecha_envio": cuando, "destinatarios": len(tanda)})
    return salida


def enviar_ahora(datos: dict, destinatarios: list[dict], usuario: str) -> bool:
    """Deja el envío guardado y lo hace salir en segundo plano: quien lo aprobó sigue trabajando y se entera al terminar. Queda
    en «Enviados y programados» desde el primer momento, así que si el servidor se reinicia se sabe hasta quién llegó.
    False si ese mismo envío ya está saliendo."""
    asunto = datos["asunto"].strip()
    huella = hashlib.sha1("|".join([asunto, *sorted(d["email"].lower() for d in destinatarios)]).encode()).hexdigest()
    t, es_nuevo = trabajos.nuevo(f"Enviando «{asunto[:60]}»", usuario, clave="envio:" + huella,
                                 enlace="/comunicaciones/enviados", total=len(destinatarios))
    if not es_nuevo:
        return False
    try:
        eid = _guardar(datos, destinatarios, usuario, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                       estado="enviando", latido=datetime.now(timezone.utc))
    except Exception:
        t.terminar("No se pudo guardar el envío: no salió ningún correo.", error=True)
        raise
    envio = {**pdb._clean(pdb.programados_col.find_one({"_id": pdb.ObjectId(eid)}))}
    bucle.lanzar(ejecutar(envio, t))
    return True


async def ejecutar(envio: dict, t: trabajos.Trabajo | None = None) -> dict:
    """Hace salir un envío ya reservado y anota cómo terminó. Nunca lanza: lo que falle queda en el envío y a la vista."""
    eid = envio["_id"]
    try:
        r = await ejecutar_programado(envio, t)
        estado = "fallido" if r.get("error") else "enviado"
    except Exception as e:   # noqa: BLE001
        log.exception("envío %s", eid)
        r, estado = {"enviados": 0, "fallidos": 0, "error": str(e)[:300]}, "fallido"
    if t:
        n = r["enviados"]
        t.terminar(r.get("error") or r.get("nota") or f"«{envio.get('asunto', '')[:60]}» llegó a {n} persona{'' if n == 1 else 's'}."
                   + (f" {r['fallidos']} no salieron." if r["fallidos"] else ""), error=bool(r.get("error")))
    await asyncio.to_thread(pdb.update_envio_programado_estado, eid, estado, r)
    return r


def cerrar_interrumpidos() -> int:
    """Un envío que se cortó porque el servidor se reinició no se retoma solo (alguien podría recibirlo dos veces): se registra
    a quiénes les salió y se avisa. Para completarlo, «Reusar» en Enviados omite a quienes ya lo recibieron."""
    cortados = pdb.envios_interrumpidos()
    for e in cortados:
        todos = e.get("destinatarios") or []
        salieron = todos[:int(e.get("avance") or 0)]
        if salieron:
            pdb.save_comunicacion_log(e.get("asunto", ""), e.get("plantilla") or "libre", e.get("filtros") or {}, salieron, e.get("usuario") or "",
                                      cuerpo=e.get("cuerpo", ""), evento_id=e.get("evento_id") or "")
        pdb.update_envio_programado_estado(e["_id"], "interrumpido", resultado={
            "enviados": len(salieron), "fallidos": 0, "error": f"el servidor se reinició a la mitad y salió a {len(salieron)} de {len(todos)}"
            + (". Para completarlo sin repetir, ábrelo abajo en Enviados y vuelve a usarlo" if salieron else ". Vuelve a enviarlo")})
    return len(cortados)


async def ejecutar_programado(envio: dict, t: trabajos.Trabajo | None = None) -> dict:
    """Vuelve a revisar a quién le corresponde (pagó, se retiró, rebotó) y envía."""
    datos = {**envio, "imagenesInline": envio.get("imagenes_inline") or []}
    publico = es_publico(datos)


    def a_quienes():
        lista, _ = quienes_reciben(envio.get("destinatarios") or [], publico)
        if not publico and lista:
            valores = vcorreo.contexto([d.get("member_id", "") for d in lista], _periodo(envio.get("filtros")))
            pagaron = {id(d) for d in vcorreo.sin_deuda(lista, valores, envio.get("asunto", ""), envio.get("cuerpo", ""))}
            lista = [d for d in lista if id(d) not in pagaron]   # quien pagó desde que se programó ya no recibe un aviso de deuda
        if lista and envio.get("_id"):
            pdb.avance_envio_programado(envio["_id"], 0, lista)
        return lista

    lista = await asyncio.to_thread(a_quienes)
    if not lista:
        return {"enviados": 0, "fallidos": 0, "nota": "Ya no le correspondía a nadie."}

    def avance(n: int) -> None:
        if t:
            t.avanzar(n)
        if n % PASO == 0 and envio.get("_id"):   # se anota el tramo ANTES de enviarlo: ante un corte, mejor omitir a alguien que repetirle
            try:
                pdb.avance_envio_programado(envio["_id"], min(n + PASO, len(lista)))
            except Exception as e:   # noqa: BLE001 — el envío sigue aunque la base no responda un momento
                log.warning("avance del envío: %s", e)

    campania = envio["asunto"] if (envio.get("partes") or 1) > 1 else ""
    r = await enviar(datos, lista, envio.get("usuario") or "programado", campania=campania, avance=avance)
    return {k: r[k] for k in ("enviados", "fallidos")} | ({"error": r["errores"][0]} if r["errores"] and not r["enviados"] else {})
