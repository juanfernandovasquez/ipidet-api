/* Componentes compartidos de la plataforma: avisos, diálogos y búsqueda global.
   Debe cargarse antes de Alpine. API para las plantillas:
     avisar(mensaje, 'ok' | 'error')
     await confirmar(mensaje)          → true / false
     await solicitar(mensaje, valor)   → texto o null
     <form data-confirm="¿Seguro?">    → pide confirmación antes de enviar
*/
(function () {
  const PELIGRO = /eliminar|anular|descartar|inhabilitar|desactivar|irreversible|cancelar este/i;

  document.addEventListener('alpine:init', () => {
    Alpine.store('ui', { menu: false });

    Alpine.store('avisos', {
      lista: [],
      sig: 0,
      agregar(mensaje, tipo) {
        const id = ++this.sig;
        this.lista.push({ id, mensaje, tipo: tipo || 'ok' });
        setTimeout(() => this.quitar(id), tipo === 'error' ? 8000 : 3500);
      },
      quitar(id) { this.lista = this.lista.filter(a => a.id !== id); },
    });

    Alpine.store('dialogo', {
      abierto: false, mensaje: '', peligro: false, pideTexto: false, valor: '',
      _resolver: null, _foco: null, _rango: null,
      abrir(opciones) {
        this.mensaje = opciones.mensaje;
        this.peligro = !!opciones.peligro;
        this.pideTexto = !!opciones.pideTexto;
        this.valor = opciones.valor || '';
        this._foco = document.activeElement;
        // Un editor de texto pierde el cursor al abrir el diálogo: se guarda para restaurarlo.
        const sel = window.getSelection();
        this._rango = sel && sel.rangeCount ? sel.getRangeAt(0).cloneRange() : null;
        this.abierto = true;
        return new Promise(resolve => { this._resolver = resolve; });
      },
      responder(valor) {
        this.abierto = false;
        if (this._foco && this._foco.focus) this._foco.focus();
        if (this._rango) {
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(this._rango);
        }
        const resolver = this._resolver;
        this._resolver = null;
        if (resolver) resolver(valor);
      },
    });

    Alpine.data('buscador', () => ({
      abierto: false, q: '', resultados: [], indice: 0, cargando: false, _t: null, _foco: null,
      init() {
        window.addEventListener('keydown', e => {
          if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
            e.preventDefault();
            this.abrir();
          }
        });
      },
      paginas() {
        return [...document.querySelectorAll('aside .sidebar-link')].map(a => ({
          grupo: 'Ir a', titulo: a.dataset.nombre, detalle: '', url: a.getAttribute('href'),
          icono: a.querySelector('i')?.className || 'fa-solid fa-arrow-right',
        }));
      },
      abrir() {
        this._foco = document.activeElement;
        this.abierto = true;
        this.q = '';
        this.resultados = this.paginas();
        this.indice = 0;
        this.$nextTick(() => this.$refs.q.focus());
      },
      cerrar() {
        this.abierto = false;
        if (this._foco && this._foco.focus) this._foco.focus();
      },
      buscar() {
        clearTimeout(this._t);
        const q = this.q.trim();
        const norm = s => s.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
        const paginas = this.paginas().filter(p => norm(p.titulo).includes(norm(q)));
        this.resultados = paginas;
        this.indice = 0;
        if (q.length < 2) { this.cargando = false; return; }
        this.cargando = true;
        this._t = setTimeout(async () => {
          try {
            const r = await fetch('/api/buscar?q=' + encodeURIComponent(q));
            const datos = r.ok ? await r.json() : [];
            if (this.q.trim() === q) this.resultados = [...datos, ...paginas];
          } finally {
            this.cargando = false;
          }
        }, 220);
      },
      mover(paso) {
        const n = this.resultados.length;
        if (!n) return;
        this.indice = (this.indice + paso + n) % n;
        this.$nextTick(() => this.$refs.lista?.querySelector('[data-activo="true"]')?.scrollIntoView({ block: 'nearest' }));
      },
      ir() {
        const r = this.resultados[this.indice];
        if (r) location.href = r.url;
      },
    }));
  });

  // Misma presentación de fechas que el filtro format_fecha del servidor.
  window.fechaPe = valor => {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(valor || '');
    return m ? `${m[3]}/${m[2]}/${m[1]}` : (valor || '—');
  };
  window.avisar = (mensaje, tipo) => Alpine.store('avisos').agregar(mensaje, tipo);
  // alert() bloquea la página y se ve ajeno a la plataforma; todos los usos son errores.
  window.alert = mensaje => window.avisar(String(mensaje), 'error');
  // Un bloque de la pantalla que tarda más se pide aparte (HTML de nuestro servidor), así lo demás no lo espera
  window.cargarAparte = async (el, url) => {
    try {
      const r = await fetch(url);
      if (!r.ok) throw new Error(r.status);
      el.innerHTML = await r.text();
    } catch (e) {
      el.innerHTML = '<p class="text-sm text-slate-500 p-5">No se pudo leer este resumen. Recarga la página.</p>';
    }
    el.removeAttribute('aria-busy');
  };
  window.confirmar = mensaje => Alpine.store('dialogo').abrir({ mensaje, peligro: PELIGRO.test(mensaje) });
  window.solicitar = (mensaje, valor) => Alpine.store('dialogo').abrir({ mensaje, pideTexto: true, valor });

  // Confirmación declarativa: <form data-confirm="..."> y <button data-confirm="...">
  document.addEventListener('submit', e => {
    const form = e.target;
    if (!form.dataset || !form.dataset.confirm) return;
    if (form.dataset.confirmado) { delete form.dataset.confirmado; return; }
    e.preventDefault();
    e.stopImmediatePropagation();
    const boton = e.submitter;
    window.confirmar(form.dataset.confirm).then(ok => {
      if (!ok) return;
      form.dataset.confirmado = '1';
      form.requestSubmit(boton || undefined);
    });
  }, true);

  document.addEventListener('DOMContentLoaded', () => {
    // Accesibilidad: los botones de solo icono anuncian su título.
    document.querySelectorAll('button[title]:not([aria-label]), a[title]:not([aria-label])')
      .forEach(el => el.setAttribute('aria-label', el.getAttribute('title')));
    // Mantiene visible la sección activa cuando el menú es más alto que la pantalla.
    const activo = document.querySelector('aside .sidebar-link.active');
    const nav = activo && activo.closest('nav');
    if (nav) nav.scrollTop = Math.max(0, activo.offsetTop - nav.clientHeight / 2);
  });

  // IGV en pantalla: montos finales, en céntimos. Mismo redondeo que webapp/tributos.py (que es el que vale).
  window.desgloseIgv = (lineas, tasa) => {
    const r = { gravadas: 0, exoneradas: 0, inafectas: 0, igv: 0, total: 0, sinDefinir: 0 };
    lineas.forEach((l) => {
      const c = Math.round(Number((Number(l.monto) || 0) * 100).toPrecision(12));
      if (c <= 0) return;
      r.total += c;
      if (l.afect === '10') {
        const t = Number(l.tasa) || Number(tasa);
        const base = Math.round(c * 100 / (100 + t));
        r.gravadas += base; r.igv += c - base;
      } else if (l.afect === '20') r.exoneradas += c;
      else if (l.afect === '30') r.inafectas += c;
      else r.sinDefinir += 1;
    });
    ['gravadas', 'exoneradas', 'inafectas', 'igv', 'total'].forEach((k) => { r[k] /= 100; });
    return r;
  };
  // Hoy en Perú (UTC−5, sin horario de verano), sin depender de la zona del equipo ni de la fecha UTC.
  window.hoyLocal = () => new Date(Date.now() - 5 * 3600000).toISOString().slice(0, 10);

  document.addEventListener('alpine:initialized', () => {
    const flash = document.body.dataset.flash;
    if (flash) window.avisar(flash);
  });
})();


/* Menú lateral plegable (escritorio): la preferencia queda en este navegador. */
function plegarMenu() {
  const plegado = document.documentElement.classList.toggle('menu-plegado');
  try { localStorage.setItem('menu_plegado', plegado ? '1' : '0'); } catch (e) {}
}


/* Permiso «Ver»: el servidor rechaza lo que la cuenta no puede guardar; aquí se desactiva antes, para no
   llenar un formulario en vano. <html data-escritura='[[prefijo, true|false], …]'> en el orden en que decide
   el servidor (auth.mapa_escritura). Lista vacía (administrador) = puede todo; una ruta que no está en la lista
   no tiene sección asignada y, como en el servidor, queda cerrada (R15). */
(function () {
  let mapa = [];
  try { mapa = JSON.parse(document.documentElement.dataset.escritura || '[]'); } catch (e) { mapa = []; }
  window.puedeEscribir = url => {
    let u;
    try { u = new URL(url || location.href, location.href); } catch (e) { return true; }
    if (u.origin !== location.origin) return true;
    for (const [prefijo, ok] of mapa) {
      if (prefijo === '/' ? u.pathname === '/' : (u.pathname === prefijo || u.pathname.startsWith(prefijo + '/'))) return ok;
    }
    return !mapa.length;   // sin sección asignada: cerrado (salvo administradores, que no llevan mapa)
  };
  if (!mapa.length) return;
  const MENSAJE = 'Solo tienes permiso para ver esta parte: no puedes guardar cambios aquí.';
  const esPost = f => (f.getAttribute('method') || 'get').toLowerCase() === 'post';
  const bloquear = raiz => {
    const forms = raiz.matches && raiz.matches('form') ? [raiz] : raiz.querySelectorAll('form');
    forms.forEach(f => {
      if (!esPost(f) || f.dataset.sinPermiso || window.puedeEscribir(f.getAttribute('action') || location.href)) return;
      f.dataset.sinPermiso = '1';
      f.classList.add('sin-permiso');
      f.querySelectorAll('input:not([type=hidden]), select, textarea, button').forEach(el => {
        el.disabled = true;
        el.title = MENSAJE;
      });
    });
  };
  document.addEventListener('DOMContentLoaded', () => {
    bloquear(document);
    new MutationObserver(cambios => cambios.forEach(c => c.addedNodes.forEach(n => {
      if (n.nodeType === 1) bloquear(n);
    }))).observe(document.body, { childList: true, subtree: true });
  });
  document.addEventListener('submit', e => {
    const f = e.target;
    if (f && esPost(f) && !window.puedeEscribir(f.getAttribute('action') || location.href)) {
      e.preventDefault();
      e.stopImmediatePropagation();
      window.avisar(MENSAJE, 'error');
    }
  }, true);
  const fetchOriginal = window.fetch.bind(window);
  window.fetch = (recurso, opciones) => {
    const metodo = String((opciones && opciones.method) || (recurso instanceof Request ? recurso.method : 'GET')).toUpperCase();
    const url = recurso instanceof Request ? recurso.url : String(recurso);
    if (metodo !== 'GET' && metodo !== 'HEAD' && !window.puedeEscribir(url)) {
      window.avisar(MENSAJE, 'error');
      return Promise.resolve(new Response(JSON.stringify({ ok: false, error: MENSAJE }),
        { status: 403, headers: { 'Content-Type': 'application/json' } }));
    }
    return fetchOriginal(recurso, opciones);
  };
})();


/* Arrastrar archivos: funciona en todo <label> (o elemento con data-soltar) que tenga dentro un <input type="file">, sin
   código en cada pantalla. Respeta `accept` y `multiple` y avisa con el mismo «change» que al elegirlo con un clic. Soltar
   fuera de una zona no hace nada (antes el navegador abría el archivo y se perdía la página). */
(function () {
  const conArchivos = e => e.dataTransfer && [...e.dataTransfer.types].includes('Files');
  const zonaDe = el => {
    for (let z = el instanceof Element ? el : null; z; z = z.parentElement) {
      if (!z.matches('label, [data-soltar]')) continue;
      const input = z.querySelector('input[type=file]:not([disabled])');
      if (input) return { z, input };
    }
    return null;
  };
  const sirve = (archivo, accept) => {
    const reglas = (accept || '').split(',').map(x => x.trim().toLowerCase()).filter(Boolean);
    const nombre = archivo.name.toLowerCase(), tipo = (archivo.type || '').toLowerCase();
    return !reglas.length || reglas.some(r => r.startsWith('.') ? nombre.endsWith(r)
      : r.endsWith('/*') ? tipo.startsWith(r.slice(0, -1)) : tipo === r);
  };
  let marcada = null;
  const marcar = z => {
    if (z === marcada) return;
    if (marcada) marcada.classList.remove('soltar-encima');
    if (z) z.classList.add('soltar-encima');
    marcada = z;
  };
  const propio = e => e.target instanceof Element && e.target.matches('input[type=file]');   // el navegador ya lo hace
  document.addEventListener('dragover', e => {
    if (!conArchivos(e) || propio(e) || e.defaultPrevented) return marcar(null);
    e.preventDefault();
    const d = zonaDe(e.target);
    e.dataTransfer.dropEffect = d ? 'copy' : 'none';
    marcar(d && d.z);
  });
  document.addEventListener('dragleave', e => { if (!e.relatedTarget) marcar(null); });
  document.addEventListener('drop', e => {
    marcar(null);
    if (!conArchivos(e) || propio(e) || e.defaultPrevented) return;
    e.preventDefault();
    const d = zonaDe(e.target);
    if (!d) return;
    const todos = [...e.dataTransfer.files], buenos = todos.filter(a => sirve(a, d.input.accept));
    if (buenos.length < todos.length) window.avisar('Ese archivo no es del tipo que se pide aquí: ' + todos.filter(a => !buenos.includes(a)).map(a => a.name).join(', '), 'error');
    if (!buenos.length) return;
    if (!d.input.multiple && buenos.length > 1) window.avisar('Aquí va un solo archivo: se tomó ' + buenos[0].name, 'error');
    const lista = new DataTransfer();
    (d.input.multiple ? buenos : buenos.slice(0, 1)).forEach(a => lista.items.add(a));
    d.input.files = lista.files;
    d.input.dispatchEvent(new Event('change', { bubbles: true }));
  });
})();

// Lo que una persona cambió en un formulario (R17): {campo: valor nuevo}. Un campo vaciado viaja como "".
function soloCambios(antes, ahora) {
  const v = x => (x === null || x === undefined ? '' : x);
  return Object.fromEntries(Object.keys(ahora).filter(k => String(v(antes[k])) !== String(v(ahora[k]))).map(k => [k, v(ahora[k])]));
}


/* ── Siempre se ve que algo está pasando, y nada se guarda dos veces ──
   Barra fina arriba mientras carga otra pantalla o se guarda algo (también con fetch). Todo <form method="post"> que recarga la
   página marca su botón y no se envía de nuevo. Una pantalla nueva no tiene que hacer nada. */
(function () {
  const raiz = document.documentElement;
  let activos = 0, fin = null;
  const pintar = () => raiz.classList.toggle('cargando', activos > 0 || !!fin);
  const navegar = () => { clearTimeout(fin); fin = setTimeout(() => { fin = null; pintar(); }, 20000); pintar(); };
  const soltar = () => {
    clearTimeout(fin); fin = null; pintar();
    document.querySelectorAll('form[data-enviando]').forEach(f => {
      delete f.dataset.enviando;
      f.querySelectorAll('.guardando').forEach(b => b.classList.remove('guardando'));
    });
  };
  window.addEventListener('pageshow', soltar);   // también al volver atrás: la página se conserva tal como quedó

  const DESCARGA = /\/(export|excel|pdf|xml|template-excel|registro-ventas|contabilidad|adjunto|archivos|logout)\b|\.(pdf|xlsx|xml|csv|zip)$/i;
  document.addEventListener('click', e => {
    const a = e.target instanceof Element && e.target.closest('a[href]');
    if (!a || e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || a.target === '_blank' || a.hasAttribute('download')) return;
    if (a.origin !== location.origin || DESCARGA.test(a.pathname)) return;
    if (a.pathname === location.pathname && a.search === location.search && a.hash) return;   // ancla de la misma página
    navegar();
  });
  // En la ventana, después de que cada pantalla decidió si lo envía ella (Alpine @submit.prevent)
  window.addEventListener('submit', e => {
    const f = e.target;
    if (e.defaultPrevented || !(f instanceof HTMLFormElement)) return;
    const accion = (e.submitter && e.submitter.getAttribute('formaction')) || f.getAttribute('action') || location.pathname;
    if (f.target === '_blank' || DESCARGA.test(new URL(accion, location.href).pathname)) return;
    if ((f.getAttribute('method') || 'get').toLowerCase() === 'post') {
      if (f.dataset.enviando) { e.preventDefault(); return; }
      f.dataset.enviando = '1';
      const boton = e.submitter || f.querySelector('button[type=submit], button:not([type])');
      if (boton) boton.classList.add('guardando');
      setTimeout(() => { if (f.dataset.enviando) soltar(); }, 45000);
    }
    navegar();
  });
  const pedir = window.fetch.bind(window);
  window.fetch = (recurso, opciones) => {
    const metodo = String((opciones && opciones.method) || (recurso instanceof Request ? recurso.method : 'GET')).toUpperCase();
    if (metodo === 'GET' || metodo === 'HEAD') return pedir(recurso, opciones);
    activos += 1; pintar();
    return pedir(recurso, opciones).finally(() => { activos -= 1; pintar(); });
  };
})();


/* ── Pulso: contadores del menú y lo que sigue en segundo plano, sin recargar ──
   Cada minuto y solo con la pestaña a la vista; cada 3 segundos mientras haya algo en curso. */
(function () {
  const VISTOS = 'trabajos_vistos';
  const vistos = () => { try { return JSON.parse(localStorage.getItem(VISTOS)) || []; } catch (e) { return []; } };
  let reloj = null, pidiendo = false;
  document.addEventListener('alpine:init', () => {
    Alpine.store('trabajos', {
      lista: [],
      visto(id) {
        try { localStorage.setItem(VISTOS, JSON.stringify([...vistos(), id].slice(-40))); } catch (e) {}
        this.lista = this.lista.filter(t => t.id !== id);
      },
    });
  });
  const aplicar = d => {
    Object.entries(d.contadores || {}).forEach(([ruta, n]) => {
      document.querySelectorAll('[data-contador="' + ruta + '"]').forEach(el => { el.textContent = n || ''; el.hidden = !n; });
    });
    const ya = vistos();
    Alpine.store('trabajos').lista = (d.trabajos || []).filter(t => !ya.includes(t.id));
    return (d.trabajos || []).some(t => t.estado === 'en_curso');
  };
  window.pulso = async () => {
    clearTimeout(reloj);
    if (pidiendo) return;
    let espera = 60000;
    if (!document.hidden) {
      pidiendo = true;
      try {
        const r = await fetch('/api/estado');
        if (r.redirected) return;   // se cerró la sesión: la siguiente pantalla pedirá ingresar
        if (r.ok && aplicar(await r.json())) espera = 3000;
      } catch (e) { /* sin conexión: se vuelve a intentar */ } finally { pidiendo = false; }
    }
    reloj = setTimeout(window.pulso, espera);
  };
  document.addEventListener('visibilitychange', () => { if (!document.hidden) window.pulso(); });
  document.addEventListener('alpine:initialized', () => { if (document.querySelector('aside.sidebar')) setTimeout(window.pulso, 1200); });
})();


/* ── Formato de las respuestas de la Cola de emails ──
   Entre el texto con marcas que se guarda y lo que se ve en el editor. Mismas marcas que webapp/formato_correo.py. */
window.formatoCorreo = (function () {
  const esc = t => t.replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const PARTES = /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s<>"']*[^\s<>"'.,;:)\]*])|\*\*(?=\S)([^\n]+?)\*\*|(\[\s*COMPLETAR[^\]]*\])/gi;
  function enLinea(t) {
    let salida = '', ultimo = 0;
    for (const m of t.matchAll(PARTES)) {
      salida += esc(t.slice(ultimo, m.index));
      if (m[5]) salida += '<mark>' + esc(m[5]) + '</mark>';
      else if (m[4]) salida += '<strong>' + enLinea(m[4]) + '</strong>';
      else salida += '<a href="' + esc(m[2] || m[3]) + '">' + (m[1] ? enLinea(m[1]) : esc(m[3])) + '</a>';
      ultimo = m.index + m[0].length;
    }
    return salida + esc(t.slice(ultimo));
  }
  const LISTA = /^\s*[-•*]\s+(.+)$/, PASO = /^\s*(\d{1,2})[.)]\s+(.+)$/;
  const tipo = l => l.startsWith('## ') ? 'h' : LISTA.test(l) ? 'ul' : PASO.test(l) ? 'ol' : 'p';
  function aHtml(texto) {
    return (texto || '').replace(/\r\n/g, '\n').trim().split(/\n\s*\n/).map(bloque => {
      const lineas = bloque.split('\n').filter(l => l.trim());
      let salida = '', i = 0;
      while (i < lineas.length) {
        const k = tipo(lineas[i]); let j = i + 1;
        while (j < lineas.length && tipo(lineas[j]) === k) j += 1;
        const g = lineas.slice(i, j);
        if (k === 'h') salida += g.map(l => '<h3>' + enLinea(l.slice(3)) + '</h3>').join('');
        else if (k === 'ul') salida += '<ul>' + g.map(l => '<li>' + enLinea(l.match(LISTA)[1]) + '</li>').join('') + '</ul>';
        else if (k === 'ol') salida += '<ol start="' + Number(g[0].match(PASO)[1]) + '">' + g.map(l => '<li>' + enLinea(l.match(PASO)[2]) + '</li>').join('') + '</ol>';
        else salida += '<p>' + g.map(enLinea).join('<br>') + '</p>';
        i = j;
      }
      return salida;
    }).join('') || '<p><br></p>';
  }
  function aTexto(raiz) {
    let out = '';
    const saltos = n => { out = out.replace(/[ \t]+$/, ''); if (!out) return; const ya = out.match(/\n*$/)[0].length; if (ya < n) out += '\n'.repeat(n - ya); };
    const hijos = n => n.childNodes.forEach(ver);
    const dentro = n => { const antes = out; out = ''; hijos(n); const t = out; out = antes; return t; };
    function ver(n) {
      if (n.nodeType === 3) { let t = n.nodeValue.replace(/[\s\u00a0]+/g, ' '); if (!out || /\s$/.test(out)) t = t.replace(/^ /, ''); out += t; return; }
      if (n.nodeType !== 1) return;
      const e = n.tagName;
      if (/^(STYLE|SCRIPT|HEAD|META|TITLE|IMG)$/.test(e)) return;
      if (e === 'BR') { out += '\n'; return; }
      if (e === 'UL' || e === 'OL') {
        saltos(2);
        let num = Number(n.getAttribute('start')) || 1;
        // Una lista dentro de otra (pasa al pegar) sigue como elementos de la misma.
        const elementos = l => [...l.children].flatMap(li => {
          const sub = [...li.querySelectorAll('ul,ol')].filter(x => !x.parentElement.closest('ul,ol') || x.parentElement.closest('ul,ol') === l);
          const propio = li.cloneNode(true); propio.querySelectorAll('ul,ol').forEach(x => x.remove());
          return [propio, ...sub.flatMap(elementos)];
        });
        elementos(n).forEach(li => {
          const t = dentro(li).replace(/\s*\n\s*/g, ' ').replace(/^(- |\d+\. )/, '').trim();
          if (t) { saltos(1); out += (e === 'UL' ? '- ' : (num++) + '. ') + t; }
        });
        saltos(2); return;
      }
      if (/^H[1-6]$/.test(e)) { const t = dentro(n).replace(/\*\*|\n/g, ' ').replace(/ +/g, ' ').trim(); saltos(2); if (t) out += '## ' + t; saltos(2); return; }
      if (/^(P|BLOCKQUOTE|TABLE)$/.test(e)) { saltos(2); hijos(n); saltos(2); return; }
      if (/^(DIV|TR|SECTION|ARTICLE|LI)$/.test(e)) { saltos(1); hijos(n); saltos(1); return; }
      if (/^T[DH]$/.test(e)) { hijos(n); out += ' '; return; }
      if (e === 'A' && /^https?:\/\//i.test(n.getAttribute('href') || '')) {
        const url = n.getAttribute('href').replace(/\)/g, '%29'), t = dentro(n).replace(/[\[\]\n*]/g, ' ').replace(/ +/g, ' ').trim();
        if (t) out += t === url ? url : '[' + t + '](' + url + ')';
        return;
      }
      const peso = n.style && n.style.fontWeight, normal = peso && (peso === 'normal' || Number(peso) < 600);
      if (((e === 'B' || e === 'STRONG') && !normal) || peso === 'bold' || Number(peso) >= 600) {
        const t = dentro(n);
        if (/\*\*|^(- |## )/m.test(t)) { out += t; return; }
        out += t.split('\n').map(l => l.trim() ? l.match(/^\s*/)[0] + '**' + l.trim() + '**' + l.match(/\s*$/)[0] : l).join('\n');
        return;
      }
      hijos(n);
    }
    hijos(raiz);
    return out.replace(/\*\*(\s*)\*\*/g, '$1').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  }
  return { aHtml, aTexto, enLinea };
})();
