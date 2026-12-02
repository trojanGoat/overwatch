/* overwatch: logs time you actively spend in this page, and what you do in it.
 * Add to a page:  <script src="/__overwatch/ow.js" defer></script>
 *   data-idle="10"   minutes without input that still count as you using it
 *                    (default 2; raise it for dashboards you read without touching)
 * Sends a beat every 30 s while the tab is visible and you touched it within the
 * idle limit (or audio/video is playing and you touched it in the last 30 min).
 * While the tab is visible but idle, it only says "open" every 5 min.
 * Automated browsers (Playwright, Selenium, ...) are reported as agents.
 * Counts input activity (key presses, clicks, mouse, scroll, controllers, MIDI)
 * without ever recording which key or note. For MIDI apps, load this in <head>
 * without `defer` so it sees the app's MIDI access.
 * Password-like fields are never recorded. Never throws into the host page. */
(() => {
  try {
    if (window.__overwatch) return;
    window.__overwatch = true;

    const me = document.currentScript;
    const base = me && me.src ? new URL('.', me.src).pathname : '/__overwatch/';
    const BEAT = base + 'beat';
    const idleMin = parseFloat(me && me.dataset && me.dataset.idle);
    const EVERY = 30e3, OPEN_EVERY = 300e3, MAX_QUEUE = 200;
    const IDLE = (idleMin > 0 ? idleMin : 2) * 60e3, MEDIA_IDLE = 30 * 60e3;
    const AUTOMATED = !!navigator.webdriver;

    let tab = null;
    try { tab = sessionStorage.getItem('__ow_tab'); } catch (e) {}
    if (!tab) {
      tab = Math.random().toString(36).slice(2, 10);
      try { sessionStorage.setItem('__ow_tab', tab); } catch (e) {}
    }

    let lastInput = Date.now();
    const mark = () => { lastInput = Date.now(); };

    // Input activity: how much you interact, never what you type or which key.
    //   keys     key presses (held-key repeats not counted)
    //   clicks   mouse / pen / touch presses
    //   move_s   seconds in which the mouse moved
    //   scrolls  wheel / scroll steps (at most 4 per second)
    //   pads     game controller button presses
    //   midi     notes and control changes from MIDI gear the page already uses
    let counts = {};
    const bump = (k, n = 1) => { counts[k] = (counts[k] || 0) + n; mark(); };
    addEventListener('keydown', (e) => { if (!e.repeat) bump('keys'); }, { passive: true, capture: true });
    addEventListener('pointerdown', (e) => bump(e.pointerType === 'touch' ? 'touches' : 'clicks'),
                     { passive: true, capture: true });
    for (const ev of ['input', 'touchstart']) addEventListener(ev, mark, { passive: true, capture: true });
    let lastScroll = 0;
    for (const ev of ['wheel', 'scroll']) addEventListener(ev, () => {
      const n = Date.now();
      if (n - lastScroll >= 250) { lastScroll = n; bump('scrolls'); }
    }, { passive: true, capture: true });
    let lastMoveSec = 0;
    addEventListener('mousemove', () => {
      const sec = Math.floor(Date.now() / 1000);
      if (sec !== lastMoveSec) { lastMoveSec = sec; bump('move_s'); }
    }, { passive: true, capture: true });

    // Game controllers: no permission needed; polled only while one is connected.
    let padTimer = null;
    const padPrev = {};
    const pollPads = () => {
      const pads = (navigator.getGamepads ? navigator.getGamepads() : []) || [];
      let any = false;
      for (const gp of pads) {
        if (!gp) continue;
        any = true;
        const prev = padPrev[gp.index] || [];
        gp.buttons.forEach((b, i) => { if (b.pressed && !prev[i]) bump('pads'); });
        padPrev[gp.index] = gp.buttons.map((b) => b.pressed);
      }
      if (!any) { clearInterval(padTimer); padTimer = null; }
    };
    addEventListener('gamepadconnected', () => { if (!padTimer) padTimer = setInterval(pollPads, 100); });

    // MIDI: count messages from gear the page itself uses. Overwatch never asks for
    // MIDI permission: it wraps the app's own request, or reuses a permission that
    // was already granted.
    const midiSeen = new WeakSet();
    const watchMidi = (access) => {
      try {
        const hook = (input) => {
          if (!input || midiSeen.has(input)) return;
          midiSeen.add(input);
          input.addEventListener('midimessage', (m) => {
            const st = m.data && m.data[0] & 0xf0;
            if ((st === 0x90 && m.data[2] > 0) || st === 0xb0 || st === 0xe0) bump('midi');  // note on, CC, bend
          });
        };
        access.inputs.forEach(hook);
        access.addEventListener('statechange', (e) => { if (e.port && e.port.type === 'input') hook(e.port); });
      } catch (e) {}
      return access;
    };
    if (navigator.requestMIDIAccess) {
      const origMidi = navigator.requestMIDIAccess.bind(navigator);
      navigator.requestMIDIAccess = (...a) => origMidi(...a).then(watchMidi);
      try {
        navigator.permissions.query({ name: 'midi' }).then((st) => {
          if (st.state === 'granted') origMidi().then(watchMidi).catch(() => {});
        }).catch(() => {});
      } catch (e) {}
    }

    const playing = () => {
      for (const m of document.querySelectorAll('audio,video')) if (!m.paused && !m.ended) return true;
      return false;
    };

    const SENSITIVE = /pass|secret|token|api.?key|auth|cred|card|cvv|ssn|otp/i;
    const clip = (t, n = 80) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim().slice(0, n);
    const where = () => location.pathname + location.hash;
    const queue = [];
    const push = (a) => {
      a.t = Date.now() / 1000;
      a.page = clip(where(), 160);
      // The same control used again within 3 s: one entry with a count (n).
      const last = queue[queue.length - 1];
      if (last && last.type === a.type && a.type !== 'page' && a.type !== 'submit' &&
          last.label === a.label && last.field === a.field && last.page === a.page && a.t - last.t < 3) {
        last.n = (last.n || 1) + 1;
        last.t = a.t;
        if ('value' in a) last.value = a.value;
        if (a.ms) last.ms = (last.ms || 0) + a.ms;
        return;
      }
      if (queue.length >= MAX_QUEUE) return;
      queue.push(a);
    };

    const labelOf = (el) => clip(
      el.getAttribute('aria-label') || el.innerText || el.value || el.title ||
      el.getAttribute('name') || el.id || (el.querySelector && el.querySelector('img[alt]')?.alt));
    const fieldOf = (el) => clip(
      el.getAttribute('name') || el.id || el.getAttribute('aria-label') || el.placeholder ||
      (el.labels && el.labels[0] && el.labels[0].innerText), 60);

    // Which control was used. Apps can name custom controls with data-ow="...".
    const NATIVE = 'button,a[href],[role=button],[role=tab],[role=menuitem],[role=option],[role=slider],' +
      '[role=switch],[role=checkbox],summary,label,select,input,textarea,[contenteditable=""],' +
      '[contenteditable=true],canvas';
    const POINTER = /^(pointer|grab|grabbing|move|[nsew]{1,2}-resize|col-resize|row-resize|ns-resize|ew-resize)$/;
    const controlOf = (target) => {
      if (!target || !target.closest) return null;
      const named = target.closest('[data-ow]');
      if (named) return named;
      const native = target.closest(NATIVE);
      if (native) return native;
      let el = target;
      for (let i = 0; el && i < 5 && el !== document.body; i++, el = el.parentElement) {
        if (el.id || el.getAttribute('aria-label') || el.title) return el;
        try { if (POINTER.test(getComputedStyle(el).cursor)) return el; } catch (e) {}
      }
      return null;
    };
    const nameOf = (el) => {
      const own = el.getAttribute('data-ow') || el.getAttribute('aria-label') || el.title;
      if (own) return clip(own);
      const text = clip(el.innerText || el.value || '', 200);
      if (text && text.length <= 40) return text;
      const first = clip(((el.innerText || '').split('\n').find((l) => l.trim()) || ''), 200);
      if (first && first.length <= 40) return first;   // a card: its title line
      return clip(el.getAttribute('name') || el.id || (el.querySelector && el.querySelector('img[alt]')?.alt) ||
        (el.tagName.toLowerCase() + (el.classList[0] ? '.' + el.classList[0] : '')) || text);
    };
    const descOf = (el) => {
      const d = { el: el.tagName.toLowerCase(), label: nameOf(el) };
      if (el.tagName === 'A') d.href = clip(el.getAttribute('href'), 120);
      return d;
    };

    // Drags: knobs, faders, sliders, timelines, canvases. One entry per gesture.
    let press = null, afterDrag = false;
    addEventListener('pointerdown', (e) => {
      if (e.button !== 0) { press = null; return; }
      afterDrag = false;
      press = { el: controlOf(e.target), x: e.clientX, y: e.clientY, t: Date.now(), moved: false };
    }, { passive: true, capture: true });
    addEventListener('pointermove', (e) => {
      if (press && !press.moved && Math.abs(e.clientX - press.x) + Math.abs(e.clientY - press.y) > 6) press.moved = true;
    }, { passive: true, capture: true });
    const endPress = () => {
      const p = press;
      press = null;
      if (!p || !p.moved || !p.el || /^(INPUT|SELECT|TEXTAREA)$/.test(p.el.tagName)) return;
      afterDrag = true;   // the click the browser fires right after a drag isn't a click
      push(Object.assign(descOf(p.el), { type: 'drag', ms: Date.now() - p.t }));
    };
    addEventListener('pointerup', endPress, { passive: true, capture: true });
    addEventListener('pointercancel', () => { press = null; }, { passive: true, capture: true });

    addEventListener('click', (e) => {
      if (afterDrag) { afterDrag = false; return; }
      const el = controlOf(e.target);
      if (!el || /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName) && !/^(button|submit|reset|image)$/.test(el.type)) return;
      if (el.isContentEditable) return;
      push(Object.assign(descOf(el), { type: 'click' }));
    }, true);

    // Editable areas (rich text, notes): that you edited, never what you wrote.
    const editSeen = new WeakMap();
    addEventListener('input', (e) => {
      const el = e.target;
      if (!el || !el.isContentEditable) return;
      const host = el.closest('[contenteditable]:not([contenteditable=false])') || el;
      const last = editSeen.get(host) || 0;
      if (Date.now() - last < 10e3) return;
      editSeen.set(host, Date.now());
      // Named by attributes only: its text is what you're writing.
      const label = clip(host.getAttribute('data-ow') || host.getAttribute('aria-label') || host.title ||
        host.getAttribute('name') || host.id || (host.tagName.toLowerCase() +
        (host.classList[0] ? '.' + host.classList[0] : '')));
      push({ type: 'typed', el: host.tagName.toLowerCase(), label });
    }, true);

    addEventListener('change', (e) => {
      const el = e.target;
      if (!el || !el.tagName) return;
      const type = (el.type || '').toLowerCase();
      const field = fieldOf(el);
      let value;
      if (type === 'password' || SENSITIVE.test(field) || SENSITIVE.test(el.getAttribute('name') || '') ||
          /cc-|password|one-time/.test(el.getAttribute('autocomplete') || '')) value = '[hidden]';
      else if (type === 'checkbox') value = el.checked ? 'on' : 'off';
      else if (type === 'radio') value = el.checked ? clip(el.value, 60) : null;
      else if (type === 'file') value = (el.files ? el.files.length : 0) + ' file(s)';
      else if (el.tagName === 'SELECT') value = el.multiple
        ? clip([...el.selectedOptions].map((o) => o.text).join(', '), 80)
        : clip(el.options[el.selectedIndex] && el.options[el.selectedIndex].text, 60);
      // Free text (names, emails, searches, messages) is never sent: only how much was typed.
      else if (el.tagName === 'TEXTAREA' || /^(text|email|tel|search|url|)$/.test(type))
        value = '[' + String(el.value || '').length + ' chars]';
      else value = clip(el.value, 60);   // number, range, color, date...: settings, not personal text
      if (value === null) return;
      push({ type: 'change', field, value });
    }, true);

    addEventListener('submit', (e) => {
      const f = e.target;
      push({ type: 'submit', form: clip(f.getAttribute('name') || f.id || f.getAttribute('action'), 80) });
    }, true);

    let lastPage = '';
    const page = () => {
      const p = where();
      if (p === lastPage) return;
      lastPage = p;
      push({ type: 'page', title: clip(document.title, 100) });
    };
    for (const f of ['pushState', 'replaceState']) {
      const orig = history[f];
      history[f] = function () {
        const r = orig.apply(this, arguments);
        setTimeout(page, 0);
        return r;
      };
    }
    addEventListener('hashchange', page);
    addEventListener('popstate', page);

    let lastOpen = 0;
    const send = () => {
      const visible = document.visibilityState === 'visible';
      const quiet = Date.now() - lastInput;
      const active = visible && (quiet < IDLE || (quiet < MEDIA_IDLE && playing()));
      let open = false;
      if (visible && !active && Date.now() - lastOpen >= OPEN_EVERY) { open = true; lastOpen = Date.now(); }
      const input = counts;
      const hasInput = Object.keys(input).length > 0;
      if (!active && !open && !queue.length && !hasInput) return;
      counts = {};
      const body = JSON.stringify({
        tab, active, open, webdriver: AUTOMATED, input,
        page: clip(where(), 160), title: clip(document.title, 100), actions: queue.splice(0),
      });
      try {
        if (navigator.sendBeacon && navigator.sendBeacon(BEAT, body)) return;
      } catch (e) {}
      fetch(BEAT, { method: 'POST', body, keepalive: true, credentials: 'same-origin' }).catch(() => {});
    };

    page();
    // First report after 5 s: if an agent's browser tool opened this tab, its
    // hook has run by then, so the tab is credited to the agent, not to you.
    setTimeout(send, 5e3);
    setInterval(send, EVERY);
    addEventListener('pagehide', send);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') { mark(); page(); }
      send();
    });
  } catch (e) { /* never break the host app */ }
})();
