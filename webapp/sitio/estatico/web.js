/* Sitio público de IPIDET: interacción. Sin dependencias y sin innerHTML con datos (CSP: solo scripts propios). */
(() => {
  "use strict";
  const $ = (s, c = document) => c.querySelector(s);
  const $$ = (s, c = document) => Array.from(c.querySelectorAll(s));
  const quieto = matchMedia("(prefers-reduced-motion: reduce)").matches;

  function menu() {
    const cajon = $(".cajon"), abrir = $(".boton-menu");
    if (!cajon || !abrir) return;
    const poner = (abierto) => {
      cajon.classList.toggle("abierto", abierto);
      abrir.setAttribute("aria-expanded", String(abierto));
      document.body.style.overflow = abierto ? "hidden" : "";
      if (abierto) setTimeout(() => $(".cajon__panel a", cajon)?.focus(), 50);
    };
    abrir.addEventListener("click", () => poner(true));
    $$("[data-cerrar-menu]", cajon).forEach((b) => b.addEventListener("click", () => poner(false)));
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && cajon.classList.contains("abierto")) { poner(false); abrir.focus(); }
    });
  }

  function cabecera() {
    const cab = $(".cabecera"), arriba = $(".arriba");
    const mover = () => {
      cab?.classList.toggle("con-sombra", scrollY > 8);
      arriba?.classList.toggle("visible", scrollY > 700);
    };
    addEventListener("scroll", mover, { passive: true });
    mover();
    arriba?.addEventListener("click", () => scrollTo({ top: 0, behavior: quieto ? "auto" : "smooth" }));
  }

  function contar(el) {
    if (el.dataset.contado) return;
    el.dataset.contado = "1";
    const fin = Number(el.dataset.contar), t0 = performance.now();
    if (quieto || !fin) return;
    const paso = (t) => {
      const p = Math.max(0, Math.min(1, (t - t0) / 1300));
      el.textContent = Math.round(fin * (1 - (1 - p) ** 3)).toLocaleString("es-PE");
      if (p < 1) requestAnimationFrame(paso);
    };
    requestAnimationFrame(paso);
  }

  function aparecer() {
    $$("[data-escalonar]").forEach((g) => [...g.children].forEach((h, i) => {
      h.classList.add("aparece");
      h.style.setProperty("--retardo", `${Math.min(i, 8) * 70}ms`);
    }));
    const todos = $$(".aparece");
    if (!("IntersectionObserver" in window)) { todos.forEach((e) => e.classList.add("visto")); return; }
    const ojo = new IntersectionObserver((es) => es.forEach((e) => {
      if (!e.isIntersecting) return;
      e.target.classList.add("visto");
      ojo.unobserve(e.target);
      $$("[data-contar]", e.target).forEach(contar);
    }), { threshold: 0.01 });
    todos.forEach((e) => ojo.observe(e));
  }

  function filtros() {
    const lista = $("[data-filtrable]");
    if (!lista) return;
    // De a PAGINA tarjetas: el archivo de eventos o la biblioteca completos medían decenas de miles de píxeles
    // en el celular y cargaban cientos de imágenes. Las ocultas no se descargan (loading="lazy" + hidden).
    const PAGINA = 12;
    let filtro = "todos", palabras = [], mostrar = PAGINA;
    // «tributacion» encuentra «tributación», y varias palabras en cualquier orden
    const llano = (t) => t.toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "");
    const textos = new Map([...lista.children].map((x) => [x, llano(x.dataset.texto || "")]));
    const caja = document.createElement("div");
    caja.className = "acciones acciones--centro";
    caja.innerHTML = '<button class="btn btn--borde" type="button"></button>';
    const mas = caja.firstChild;
    lista.after(caja);
    const aplicar = () => {
      let n = 0;
      [...lista.children].forEach((x) => {
        const ok = (filtro === "todos" || (x.dataset.clases || "").split(" ").includes(filtro))
          && palabras.every((p) => textos.get(x).includes(p));
        if (ok) n++;
        x.hidden = !ok || n > mostrar;
        if (!x.hidden) x.classList.add("visto");
      });
      const vacio = $("[data-sin-resultados]");
      if (vacio) vacio.hidden = n > 0;
      caja.hidden = n <= mostrar;
      mas.textContent = `Ver más (${n - mostrar} más)`;
    };
    mas.addEventListener("click", () => { mostrar += PAGINA; aplicar(); });
    $$("[data-filtro]").forEach((b) => b.addEventListener("click", () => {
      filtro = b.dataset.filtro;
      mostrar = PAGINA;
      $$("[data-filtro]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
      aplicar();
    }));
    $("[data-buscar]")?.addEventListener("input", (e) => { palabras = llano(e.target.value).split(/\s+/).filter(Boolean); mostrar = PAGINA; aplicar(); });
    aplicar();
  }

  function sede() {
    $$("[data-sede]").forEach((b) => b.addEventListener("click", () => {
      $$("[data-sede]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
      $$("[data-de-sede]").forEach((x) => { x.hidden = x.dataset.deSede !== b.dataset.sede; });
    }));
  }

  function pestanas() {
    const tabs = $$("[role='tab']");
    if (!tabs.length) return;
    const activar = (t, anotar = true) => {
      tabs.forEach((x) => {
        const sel = x === t;
        x.setAttribute("aria-selected", String(sel));
        x.tabIndex = sel ? 0 : -1;
        const panel = document.getElementById(x.getAttribute("aria-controls"));
        if (panel) panel.hidden = !sel;
      });
      if (anotar) history.replaceState(null, "", `#${t.id.slice(2)}`);
    };
    tabs.forEach((t, i) => {
      t.addEventListener("click", () => activar(t));
      t.addEventListener("keydown", (e) => {
        const d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
        if (d) { const n = tabs[(i + d + tabs.length) % tabs.length]; n.focus(); activar(n); }
      });
    });
    $$("[data-ir-pestana]").forEach((b) => b.addEventListener("click", () => {
      const t = tabs.find((x) => x.getAttribute("aria-controls") === b.dataset.irPestana);
      if (t) activar(t);
      if (b.dataset.irA) document.getElementById(b.dataset.irA)?.scrollIntoView({ behavior: quieto ? "auto" : "smooth", block: "start" });
    }));
    const inicial = tabs.find((x) => `#${x.id.slice(2)}` === location.hash);
    if (inicial) { activar(inicial, false); return; }
    // Un enlace a una parte de una pestaña (p. ej. /cuenta#directorio-pref): abre su pestaña y baja hasta ahí.
    const parte = location.hash && document.getElementById(location.hash.slice(1));
    const suya = parte && tabs.find((x) => x.getAttribute("aria-controls") === parte.closest("[role='tabpanel']")?.id);
    if (suya) { activar(suya, false); requestAnimationFrame(() => parte.scrollIntoView({ block: "start" })); }
  }

  function linea() {
    const pista = $("#pista");
    if (!pista) return;
    pista.scrollLeft = pista.scrollWidth;
    $$("[data-mover]").forEach((b) => b.addEventListener("click", () => {
      pista.scrollBy({ left: Number(b.dataset.mover) * 450, behavior: quieto ? "auto" : "smooth" });
    }));
  }

  /* ── Envíos ───────────────────────────────────────────────────────────── */
  function decir(zona, texto, tipo) {
    if (!zona) return;
    zona.textContent = texto;
    zona.classList.remove("ok", "error");
    if (tipo) zona.classList.add(tipo);
  }
  // Solo se navega dentro del sitio, aunque una respuesta diga otra cosa.
  const irA = (ruta) => {
    if (!/^\/web(\/|\?|#|$)/.test(ruta || "")) return false;
    const destino = new URL(ruta, location.href);
    if (destino.pathname === location.pathname && destino.search === location.search) {
      // Misma página (solo cambia el ancla): hay que recargarla para ver lo nuevo.
      if (destino.hash) location.hash = destino.hash;
      location.reload();
    } else location.assign(ruta);
    return true;
  };

  async function enviar(url, cuerpo) {
    const opciones = { method: "POST", credentials: "same-origin" };
    if (cuerpo instanceof FormData) opciones.body = cuerpo;
    else { opciones.headers = { "Content-Type": "application/json" }; opciones.body = JSON.stringify(cuerpo || {}); }
    let r;
    try { r = await fetch(url, opciones); } catch (_) { throw new Error("No pudimos conectar. Revisa tu conexión e inténtalo de nuevo."); }
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.ok === false) {
      const err = new Error(j.error || "No pudimos completar el pedido. Vuelve a intentarlo.");
      err.campos = j.campos || null;
      throw err;
    }
    return j;
  }

  /* Pago con tarjeta: el formulario y la tarjeta son de Niubiz; aquí solo se abre su ventana y se avisa el resultado. */
  function cargarScript(src) {
    return new Promise((ok, mal) => {
      if (!/^https:\/\/static-content(-qas)?\.vnforapps\.com\//.test(src)) { mal(new Error("Pasarela no válida.")); return; }
      if (window.VisanetCheckout) { ok(); return; }
      const s = document.createElement("script");
      s.src = src; s.onload = () => ok(); s.onerror = () => mal(new Error("No se pudo abrir Niubiz. Revisa tu conexión."));
      document.head.appendChild(s);
    });
  }

  async function pagarConTarjeta(form, zona, boton) {
    const datos = Object.fromEntries(new FormData(form).entries());
    delete datos.archivo;
    const s = await enviar(form.dataset.niubiz, datos);
    await cargarScript(s.script);
    window.VisanetCheckout.configure({
      sessiontoken: s.sessiontoken, channel: "web", merchantid: s.merchantid, purchasenumber: s.purchasenumber,
      amount: s.amount, expirationminutes: "20", timeouturl: s.timeouturl, merchantlogo: s.logo,
      formbuttoncolor: "#1f5135", showamount: "true", action: s.accion,
      complete: async (r) => {
        decir(zona, "Confirmando tu pago con Niubiz…");
        try {
          const j = await enviar(s.autorizar, { transactionToken: (r && (r.transactionToken || r.token)) || "", purchasenumber: s.purchasenumber });
          decir(zona, j.mensaje || "Pago confirmado.", "ok");
          setTimeout(() => { if (!irA(j.ir)) location.reload(); }, 900);
        } catch (err) { decir(zona, err.message, "error"); boton.disabled = false; }
      },
    });
    window.VisanetCheckout.open();
  }

  function medioDePago() {
    const form = $("form[data-niubiz]");
    if (!form) return;
    const poner = () => {
      const tarjeta = (form.elements.metodo_id && form.elements.metodo_id.value) === "niubiz";
      $$("[data-solo-manual]", form).forEach((x) => {
        x.hidden = tarjeta;
        $$("[data-manual]", x).forEach((c) => { c.disabled = tarjeta; });   // con tarjeta no hay constancia que adjuntar
      });
      $$("[data-solo-tarjeta]", form).forEach((x) => { x.hidden = !tarjeta; });
    };
    form.addEventListener("change", (e) => { if (e.target.name === "metodo_id") poner(); });
    poner();
  }

  function formularios() {
    $$("form[data-json], form[data-multipart]").forEach((form) => form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const zona = $(".estado-form", form), boton = $("button[type='submit']", form);
      if (form.dataset.niubiz && form.elements.metodo_id && form.elements.metodo_id.value === "niubiz") {
        decir(zona, "");
        boton.disabled = true;
        try { await pagarConTarjeta(form, zona, boton); } catch (err) { decir(zona, err.message, "error"); boton.disabled = false; }
        return;
      }
      if (!form.checkValidity()) {
        const mal = $(":invalid", form);
        mal?.focus();
        decir(zona, mal?.dataset.falta || "Revisa los campos obligatorios.", "error");
        return;
      }
      let cuerpo;
      if (form.dataset.multipart) cuerpo = new FormData(form);
      else {
        cuerpo = Object.fromEntries(new FormData(form).entries());
        $$("input[type='checkbox']", form).forEach((c) => { cuerpo[c.name] = c.checked; });
        // El botón que se pulsó (p. ej. «Guardar avance» o «Enviar») viaja con su nombre y valor.
        if (e.submitter && e.submitter.name) cuerpo[e.submitter.name] = e.submitter.value;
      }
      limpiarErrores(form);
      decir(zona, "");
      if (boton) boton.disabled = true;
      try {
        const j = await enviar(form.dataset.multipart || form.dataset.json, cuerpo);
        if (form.dataset.paso === "correo") { pedirCodigo(j.reto, cuerpo.email); return; }
        if (!("sinIr" in form.dataset) && j.ir && irA(j.ir)) return;
        if ("limpiar" in form.dataset) form.reset();
        if (form.dataset.foto) {   // la foto nueva se ve en el acto, sin recargar (no se pierde lo escrito arriba)
          const vista = $(".foto-perfil__vista", form), img = document.createElement("img");
          img.src = `${form.dataset.foto}?v=${Date.now()}`;
          img.alt = "Tu foto de perfil";
          vista.replaceChildren(img);
          form.reset();
        }
        decir(zona, form.dataset.ok || j.mensaje || "Listo.", "ok");
      } catch (err) {
        decir(zona, err.message, "error");
        if (err.campos) marcarErrores(form, err.campos);
      } finally {
        if (boton) boton.disabled = false;
      }
    }));
    // Un archivo que se guarda solo al elegirlo (la foto de perfil).
    $$("input[data-al-elegir]").forEach((c) => c.addEventListener("change", () => { if (c.files.length) c.form.requestSubmit(); }));
  }

  /* Errores por campo: el servidor dice qué falta y cada campo se marca en rojo con su mensaje. */
  function limpiarErrores(form) {
    $$(".con-error", form).forEach((x) => x.classList.remove("con-error"));
    $$(".error-campo", form).forEach((x) => x.remove());
  }
  function marcarErrores(form, campos) {
    let primero = null;
    Object.entries(campos).forEach(([nombre, texto]) => {
      const caja = form.querySelector(`[data-campo="${CSS.escape(nombre)}"]`) || form.elements[nombre]?.closest("div");
      if (!caja) return;
      caja.classList.add("con-error");
      const aviso = document.createElement("span");
      aviso.className = "error-campo";
      aviso.textContent = texto;
      caja.appendChild(aviso);
      primero = primero || caja;
    });
    if (primero) {
      primero.scrollIntoView({ behavior: quieto ? "auto" : "smooth", block: "center" });
      $("input, select, textarea", primero)?.focus({ preventScroll: true });
    }
  }
  function errores() {
    // Al corregir un campo marcado, deja de estar en rojo.
    document.addEventListener("input", (e) => {
      const caja = e.target.closest(".con-error");
      if (caja && e.target.value) { caja.classList.remove("con-error"); $(".error-campo", caja)?.remove(); }
    });
    // Una casilla que habilita un grupo (p. ej. «Aparecer en el directorio» → qué mostrar).
    $$("[data-activa-grupo]").forEach((c) => c.addEventListener("change", () => {
      const grupo = document.getElementById(c.dataset.activaGrupo);
      if (grupo) grupo.disabled = !c.checked;
    }));
    // «Otra»: aparece la casilla para escribirla.
    $$("select[data-con-otra]").forEach((sel) => {
      const otro = sel.form && $(`[data-otro-de="${CSS.escape(sel.name)}"]`, sel.form);
      if (!otro) return;
      const poner = () => { otro.hidden = sel.value !== "Otra"; if (!otro.hidden && document.activeElement === sel) otro.focus(); };
      sel.addEventListener("change", poner);
    });
  }

  function pedirCodigo(reto, correo) {
    const uno = $("[data-paso='correo']"), dos = $("[data-paso='codigo']");
    uno.hidden = true;
    dos.hidden = false;
    dos.elements.reto.value = reto;
    dos.elements.codigo.value = "";
    $("[data-correo]", dos).textContent = correo;
    decir($(".estado-form", dos), "");
    dos.elements.codigo.focus();
  }

  function acceso() {
    $("[data-otro-correo]")?.addEventListener("click", () => {
      $("[data-paso='codigo']").hidden = true;
      const uno = $("[data-paso='correo']");
      uno.hidden = false;
      uno.elements.email.focus();
    });
  }

  function botones() {
    $$("button[data-post]").forEach((b) => {
      let seguro = !b.dataset.confirmar;
      const original = b.textContent;
      b.addEventListener("click", async () => {
        if (!seguro) {
          seguro = true;
          b.textContent = b.dataset.confirmar;
          setTimeout(() => { seguro = false; b.textContent = original; }, 5000);
          return;
        }
        let zona = null;
        for (let caja = b.parentElement; caja && !zona && caja.id !== "contenido"; caja = caja.parentElement) zona = $(".estado-form", caja);
        let cuerpo = b.dataset.payment ? { payment_id: b.dataset.payment, cuota_numero: b.dataset.cuota } : {};
        if (b.dataset.cuerpo) { try { cuerpo = JSON.parse(b.dataset.cuerpo); } catch (_) { cuerpo = {}; } }
        b.disabled = true;
        try {
          const j = await enviar(b.dataset.post, cuerpo);
          if (j.ir) {
            // Una acción que termina en la misma página la vuelve a cargar.
            const destino = new URL(j.ir, location.href);
            if (destino.pathname === location.pathname && destino.origin === location.origin) {
              if (destino.hash) location.hash = destino.hash;
              location.reload();
            } else irA(j.ir);
            return;
          }
          decir(zona, j.mensaje || "Listo.", "ok");
        } catch (err) {
          decir(zona, err.message, "error");
        } finally {
          b.disabled = false;
        }
      });
    });
  }

  /* Factura: con el RUC se llena la razón social. Lo que la persona escribió no se toca; lo demás
     se cambia al cambiar el RUC, para que nunca quede el nombre de otra empresa. */
  function buscarRuc() {
    $$("[data-ruc]").forEach((ruc) => {
      const f = ruc.form, aviso = $("[data-ruc-aviso]", f);
      const campos = [f.elements.razon_social];
      const manual = new Map();
      let ultimo = ruc.value.trim();
      campos.forEach((c) => c.addEventListener("input", () => manual.set(c, Boolean(c.value.trim()))));
      ruc.addEventListener("input", async () => {
        const n = ruc.value.replace(/\D/g, "");
        if (n === ultimo) return;
        ultimo = n;
        const inicial = n === ruc.defaultValue.trim();
        campos.forEach((c) => { if (!manual.get(c)) c.value = inicial ? c.defaultValue : ""; });
        aviso.textContent = "";
        if (n.length !== 11 || inicial) return;
        aviso.textContent = "Buscando en SUNAT…";
        let d = {};
        try { d = await enviar(ruc.dataset.ruc, { ruc: n }); } catch (_) { /* se escribe a mano */ }
        if (ultimo !== n) return;
        if (!d.encontrado) { aviso.textContent = "No pudimos traer los datos: revisa el RUC o escríbelos."; return; }
        if (!manual.get(campos[0]) && d.razon_social) campos[0].value = d.razon_social;
        aviso.textContent = d.alerta ? `SUNAT lo muestra como ${d.alerta}. Verifica que sea el RUC correcto.` : "Datos de SUNAT. Revísalos.";
      });
    });
  }

  /* Documento → nombres y apellidos. Con DNI los trae la consulta y no se editan; con otro documento, o si la consulta
     no responde, se escriben. El servidor vuelve a comprobarlo al guardar. */
  function buscarDni() {
    $$("[data-dni]").forEach((num) => {
      const f = num.form, tipo = f.elements.tipo_documento, aviso = $("[data-dni-aviso]", f);
      const campos = [f.elements.nombre, f.elements.apellido];
      const previos = campos.map((c) => c.value);          // una cuenta anterior conserva su nombre hasta comprobarlo
      let ultimo = "", llenado = false;
      const abrir = (si) => campos.forEach((c) => { c.readOnly = !si; });
      const revisar = async () => {
        const dni = tipo.value === "dni", n = num.value.trim();
        num.inputMode = dni ? "numeric" : "text";
        const clave = `${tipo.value}:${n}`;
        if (clave === ultimo) return;
        ultimo = clave;
        if (llenado) { campos.forEach((c, i) => { c.value = previos[i]; }); llenado = false; }
        if (!dni) { abrir(true); aviso.textContent = "Escribe tu nombre como figura en tu documento."; return; }
        abrir(!num.required);
        aviso.textContent = "Con tu DNI llenamos tus nombres y apellidos.";
        if (!/^[0-9]{8}$/.test(n)) return;
        aviso.textContent = "Buscando…";
        let d = {};
        try { d = await enviar(num.dataset.dni, { dni: n }); } catch (_) { /* se escribe a mano */ }
        if (ultimo !== clave) return;
        if (!d.encontrado) { abrir(true); aviso.textContent = "No pudimos traer tu nombre: escríbelo como figura en tu DNI."; return; }
        limpiarErrores(f);
        campos[0].value = d.nombre; campos[1].value = d.apellido;
        llenado = true; abrir(false);
        aviso.textContent = "¿Eres tú? Si no, revisa el número.";
      };
      num.addEventListener("input", revisar);
      tipo.addEventListener("change", revisar);
      revisar();
    });
  }

  function comprobante() {
    $$("[data-comprobante]").forEach((sel) => {
      const aplicar = () => $$("[data-solo]", sel.form).forEach((x) => {
        x.hidden = x.dataset.solo !== sel.value;
        $$("input, select, textarea", x).forEach((c) => { c.disabled = x.hidden; });
      });
      sel.addEventListener("change", aplicar);
      aplicar();
    });
  }

  function empresa() {
    const form = $("form[data-empresa]");
    if (!form) return;
    const filas = $$(".socio-fila:not(.socio-fila--cabeza)", form);
    const boton = $("button[type='submit']", form), zona = $(".estado-form", form);
    const sel = $("[data-filtro-sociedad]", form), deuda = $("[data-filtro-deuda]", form), busca = $("[data-buscar-socio]", form);
    const total = () => {
      const marcadas = $$("input[name='clave']:checked", form);
      const suma = marcadas.reduce((a, c) => a + Number(c.dataset.monto || 0), 0);
      $("[data-cuenta]", form).textContent = String(marcadas.length);
      $("[data-total]", form).textContent = "S/ " + suma.toLocaleString("es-PE", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      boton.disabled = marcadas.length === 0;
    };
    const filtrar = () => {
      const s = sel ? sel.value : "", d = deuda.value, t = (busca.value || "").trim().toLowerCase();
      let n = 0;
      filas.forEach((f) => {
        const ok = (!s || f.dataset.sociedad === s) && (!d || f.dataset.deuda === d) && (!t || f.dataset.texto.includes(t));
        f.hidden = !ok;
        if (ok) n++;
      });
      $("[data-sin-socios]").hidden = n > 0;
    };
    [sel, deuda].forEach((x) => x?.addEventListener("change", filtrar));
    busca?.addEventListener("input", filtrar);
    form.addEventListener("change", (e) => { if (e.target.name === "clave") total(); });
    $("[data-todos]", form)?.addEventListener("change", (e) => {
      filas.filter((f) => !f.hidden).forEach((f) => $$("input[name='clave']:not(:disabled)", f).forEach((c) => { c.checked = e.target.checked; }));
      total();
    });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const claves = $$("input[name='clave']:checked", form).map((c) => c.value);
      if (!claves.length) return;
      boton.disabled = true;
      decir(zona, "");
      try {
        const j = await enviar(form.dataset.empresa, { claves, sociedad_id: form.elements.sociedad_id.value });
        if (j.ir && irA(j.ir)) return;
      } catch (err) {
        decir(zona, err.message, "error");
      }
      boton.disabled = false;
    });
    total();
  }

  /* Fotos de un evento: visor en la misma página (flechas, teclado, deslizar y Esc). */
  function galeria() {
    const enlaces = $$(".galeria a");
    if (!enlaces.length) return;
    const fotos = enlaces.map((a) => ({ src: a.getAttribute("href"), alt: $("img", a)?.alt || "" }));
    let actual = 0, x0 = null, origen = null;
    const caja = document.createElement("div");
    caja.className = "visor";
    caja.hidden = true;
    caja.setAttribute("role", "dialog");
    caja.setAttribute("aria-modal", "true");
    caja.setAttribute("aria-label", "Fotos del evento");
    const img = document.createElement("img");
    const cuenta = document.createElement("p");
    cuenta.className = "visor__cuenta";
    const boton = (clase, texto, etiqueta, accion) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = clase; b.textContent = texto; b.setAttribute("aria-label", etiqueta);
      b.addEventListener("click", (e) => { e.stopPropagation(); accion(); });
      return b;
    };
    const cerrar = () => { caja.hidden = true; document.body.style.overflow = ""; origen?.focus(); };
    const mostrar = (i) => {
      actual = (i + fotos.length) % fotos.length;
      img.src = fotos[actual].src;
      img.alt = fotos[actual].alt;
      cuenta.textContent = `${actual + 1} de ${fotos.length}`;
      const sig = new Image(); sig.src = fotos[(actual + 1) % fotos.length].src;   // la siguiente ya cargada
    };
    const cerrarBtn = boton("visor__cerrar", "×", "Cerrar", cerrar);
    caja.append(img, cuenta, cerrarBtn);
    if (fotos.length > 1) {
      caja.append(boton("visor__flecha visor__flecha--izq", "‹", "Foto anterior", () => mostrar(actual - 1)),
                  boton("visor__flecha visor__flecha--der", "›", "Foto siguiente", () => mostrar(actual + 1)));
    }
    caja.addEventListener("click", (e) => { if (e.target === caja) cerrar(); });
    caja.addEventListener("touchstart", (e) => { x0 = e.touches[0].clientX; }, { passive: true });
    caja.addEventListener("touchend", (e) => {
      if (x0 === null) return;
      const dx = e.changedTouches[0].clientX - x0;
      if (Math.abs(dx) > 40) mostrar(actual + (dx < 0 ? 1 : -1));
      x0 = null;
    });
    document.addEventListener("keydown", (e) => {
      if (caja.hidden) return;
      if (e.key === "Escape") cerrar();
      else if (e.key === "ArrowRight") mostrar(actual + 1);
      else if (e.key === "ArrowLeft") mostrar(actual - 1);
    });
    document.body.appendChild(caja);
    enlaces.forEach((a, i) => a.addEventListener("click", (e) => {
      e.preventDefault();
      origen = a;
      mostrar(i);
      caja.hidden = false;
      document.body.style.overflow = "hidden";
      cerrarBtn.focus();
    }));
  }

  /* Filas del CV: «Agregar» copia la plantilla con el siguiente número; ✕ quita la fila. */
  function filas() {
    $$("[data-agregar-fila]").forEach((b) => b.addEventListener("click", () => {
      const caja = $("[data-filas]", b.parentElement);
      const plantilla = $("template[data-plantilla]", caja);
      if (!caja || !plantilla) return;
      const n = Number(caja.dataset.siguiente || 0);
      caja.dataset.siguiente = String(n + 1);
      const tmp = document.createElement("div");
      tmp.innerHTML = plantilla.innerHTML.replaceAll("__N__", String(n));
      const fila = tmp.firstElementChild;
      caja.appendChild(fila);
      $("input, select, textarea", fila)?.focus();
    }));
    document.addEventListener("click", (e) => {
      const q = e.target.closest("[data-quitar-fila]");
      if (!q) return;
      const fila = q.closest(".fila-cv");
      const caja = fila?.parentElement;
      // La última fila no se borra: se vacía (así siempre hay dónde escribir).
      if (caja && $$(".fila-cv", caja).length > 1) fila.remove();
      else $$("input, select, textarea", fila).forEach((x) => { x.value = ""; });
    });
  }

  /* Proponentes: se busca por nombre y se invita con un clic. El servidor decide quién puede firmar. */
  function proponentes() {
    const form = $("form[data-buscar-aval]");
    if (!form) return;
    const lista = $("[data-resultados]", form), zona = $(".estado-form", form);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const q = form.elements.q.value.trim();
      lista.replaceChildren();
      if (q.split(/\s+/).filter((p) => p.length >= 3).length < 2) {
        decir(zona, "Escribe al menos un nombre y un apellido.", "error");
        return;
      }
      decir(zona, "Buscando…");
      try {
        const j = await enviar(form.dataset.buscarAval, { q });
        decir(zona, j.resultados.length ? "" : "No encontramos a un asociado que pueda firmar con ese nombre. Revisa cómo se escribe o pídenos ayuda.", j.resultados.length ? "" : "error");
        j.resultados.forEach((r) => {
          const li = document.createElement("li");
          const nombre = document.createElement("span");
          nombre.innerHTML = "<strong></strong><small></small>";
          nombre.firstChild.textContent = r.nombre;
          nombre.lastChild.textContent = r.desde ? ` · asociado desde ${r.desde}` : "";
          const b = document.createElement("button");
          b.type = "button";
          b.className = "btn btn--primario btn--chico";
          b.textContent = "Invitar a firmar";
          b.addEventListener("click", async () => {
            b.disabled = true;
            try {
              const k = await enviar(form.dataset.invitar, { member_id: r.member_id });
              if (k.ir) { location.hash = "proponentes"; location.reload(); }
            } catch (err) { decir(zona, err.message, "error"); b.disabled = false; }
          });
          li.append(nombre, b);
          lista.appendChild(li);
        });
      } catch (err) { decir(zona, err.message, "error"); }
    });
  }

  [menu, cabecera, aparecer, filtros, sede, pestanas, linea, formularios, acceso, botones, buscarRuc, buscarDni, comprobante, empresa, medioDePago, galeria, filas, proponentes, errores].forEach((f) => f());
})();

// Copiar el número de cuenta, el celular del Yape o el CCI (para pagar desde el mismo celular, sin escanear el QR).
document.addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-copiar]");
  if (!b) return;
  ev.preventDefault();
  const listo = () => { const t = b.textContent; b.textContent = "Copiado"; setTimeout(() => { b.textContent = t; }, 1500); };
  if (navigator.clipboard) navigator.clipboard.writeText(b.dataset.copiar).then(listo, () => {});
});
