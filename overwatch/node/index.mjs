// overwatch for Node / Vite app servers. No dependencies.
//
// Records through a small Python helper (overwatch/bridge.py, started once per
// process with `python3`, or $OVERWATCH_PYTHON), so Node apps write the same
// database with the same rules as Python apps. If Python or the helper is
// missing, everything here quietly does nothing: overwatch never breaks the app.
//
// Vite (vite.config.js):
//   import { overwatchVite } from './overwatch/node/index.mjs'
//   plugins: [overwatchVite({ midi: true })]     // serves ow.js + beat, injects the snippet
//
// Node http server:
//   import { wrapHandler } from '../overwatch/node/index.mjs'
//   http.createServer(wrapHandler(handler))
//
// Connect / Express:
//   app.use(middleware())
//
// The app's own work (system time):
//   await job('render pack', () => render(name), { detail: { pack: name } })
//
// Hardware the server receives (USB MIDI, panels, pedals):
//   note('midi')
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { AsyncLocalStorage } from 'node:async_hooks';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..');        // the app repo (holds overwatch/ and .overwatch.toml)
const PREFIX = '/__overwatch/';
const MUTATING = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const ACTORS = ['human', 'agent', 'system'];
// Generic ones; the helper adds the user's own `agent_env` from config.toml when it starts.
let AGENT_ENV = ['CLAUDECODE', 'AI_AGENT', 'OVERWATCH_AGENT'];
const MAX_BODY = 256 * 1024;
const AUTOMATED_FOR = 150e3;
const RETRY_AFTER = 60e3;

const warn = (where, e) => { try { console.error(`[overwatch] ${where} failed (ignored): ${e && e.message || e}`); } catch {} };

let JS = null, ETAG = '';
function js() {
  if (JS === null) {
    try {
      JS = readFileSync(path.join(HERE, '..', 'static', 'ow.js'));
      ETAG = '"' + createHash('sha256').update(JS).digest('hex').slice(0, 20) + '"';
    } catch (e) { warn('reading ow.js', e); JS = Buffer.alloc(0); }
  }
  return JS;
}

// ------------------------------------------------------------------ the bridge

let child = null, deadUntil = 0, outBuf = '';
const automated = new Map();     // client \n ua -> when a tab in that browser was last an agent's

function bridge() {
  if (child) return child;
  if (Date.now() < deadUntil) return null;
  try {
    const py = process.env.OVERWATCH_PYTHON || 'python3';
    const c = spawn(py, ['-m', 'overwatch.bridge'], { cwd: ROOT, stdio: ['pipe', 'pipe', 'inherit'] });
    c.on('error', (e) => { warn('starting python bridge', e); down(c); });
    c.on('exit', () => down(c));
    c.stdin.on('error', () => down(c));
    c.stdout.setEncoding('utf8');
    c.stdout.on('data', (d) => {
      outBuf += d;
      let i;
      while ((i = outBuf.indexOf('\n')) >= 0) {
        const line = outBuf.slice(0, i); outBuf = outBuf.slice(i + 1);
        try {
          const m = JSON.parse(line);
          if (m.op === 'config' && Array.isArray(m.agent_env)) {
            AGENT_ENV = m.agent_env.filter((k) => typeof k === 'string');
          }
          if (m.op === 'tab') {
            const k = m.client + '\n' + m.ua;
            if (m.actor === 'agent') automated.set(k, Date.now()); else automated.delete(k);
            if (automated.size > 5000) automated.clear();
          }
        } catch {}
      }
    });
    // Never keep the app's process alive just for overwatch.
    c.unref(); c.stdin.unref?.(); c.stdout.unref?.();
    child = c;
    return c;
  } catch (e) {
    warn('starting python bridge', e);
    deadUntil = Date.now() + RETRY_AFTER;
    return null;
  }
}

function down(c) {
  if (child === c) { child = null; deadUntil = Date.now() + RETRY_AFTER; outBuf = ''; }
}

function send(msg, app) {
  try {
    const c = bridge();
    if (!c || !c.stdin.writable) return;
    if (app) msg.app = app;
    c.stdin.write(JSON.stringify(msg) + '\n');
  } catch (e) { warn('send', e); }
}

// ------------------------------------------------------------------ who is acting

const actorStore = new AsyncLocalStorage();

function processActor() {
  const forced = process.env.OVERWATCH_ACTOR;
  if (ACTORS.includes(forced)) return forced;
  return AGENT_ENV.some((k) => process.env[k]) ? 'agent' : null;
}

/** Who is behind the code running right now: human, agent or system. */
export function currentActor() {
  return actorStore.getStore() || processActor() || 'system';
}

function clientOf(req) {
  const a = (req.socket && req.socket.remoteAddress) || '';
  return a.startsWith('::ffff:') ? a.slice(7) : a;
}

function requestActor(req, client, ua) {
  const declared = String(req.headers['x-overwatch-actor'] || '').trim().toLowerCase();
  if (ACTORS.includes(declared)) return declared;
  const site = req.headers['sec-fetch-site'];
  if (site === 'same-origin' || site === 'same-site') {
    const seen = automated.get(client + '\n' + ua);
    return seen && Date.now() - seen < AUTOMATED_FOR ? 'agent' : 'human';
  }
  return 'system';
}

// ------------------------------------------------------------------ http

function serveOwn(req, res, pathname, app) {
  const sub = pathname.slice(PREFIX.length);
  if (req.method === 'GET' && sub === 'ow.js') {
    const body = js();
    const fresh = req.headers['if-none-match'] === ETAG;
    res.writeHead(fresh ? 304 : 200, {
      ETag: ETAG, 'Cache-Control': 'no-cache',
      ...(fresh ? {} : { 'Content-Type': 'application/javascript; charset=utf-8', 'Content-Length': body.length }),
    });
    res.end(fresh ? undefined : body);
    return;
  }
  if (req.method === 'POST' && sub === 'beat') {
    const chunks = []; let n = 0;
    req.on('data', (d) => { if (n < MAX_BODY) { chunks.push(d); n += d.length; } });
    req.on('end', () => {
      try {
        send({ op: 'beat', body: Buffer.concat(chunks).subarray(0, MAX_BODY).toString('utf8'),
               client: clientOf(req), ua: String(req.headers['user-agent'] || ''),
               // lets the helper refuse beats posted by other websites
               headers: { 'sec-fetch-site': String(req.headers['sec-fetch-site'] || ''),
                          origin: String(req.headers.origin || ''), host: String(req.headers.host || '') } }, app);
      } catch (e) { warn('beat', e); }
      res.writeHead(204, { 'Content-Length': '0' }); res.end();
    });
    req.on('error', () => { try { res.writeHead(204); res.end(); } catch {} });
    return;
  }
  res.writeHead(404, { 'Content-Length': '0' }); res.end();
}

/**
 * Connect-style middleware (Vite, Express, Connect).
 *   app           app name (default: from .overwatch.toml)
 *   serve         serve /__overwatch/ow.js and /__overwatch/beat (default true)
 *   logRequests   log POST/PUT/PATCH/DELETE requests (default true). Turn off in a
 *                 backend that sits behind a proxy that already logs them.
 *   forwardActor  add X-Overwatch-Actor to the request, so a backend it is proxied to
 *                 knows who asked (default true)
 */
export function middleware({ app = null, serve = true, logRequests = true, forwardActor = true } = {}) {
  return function overwatchMiddleware(req, res, next) {
    let actor = null, client = '', ua = '', pathname = '', query = '';
    try {
      const url = req.originalUrl || req.url || '';
      const q = url.indexOf('?');
      pathname = q >= 0 ? url.slice(0, q) : url;
      query = q >= 0 ? url.slice(q + 1) : '';
      if (serve && pathname.startsWith(PREFIX)) return serveOwn(req, res, pathname, app);
      client = clientOf(req); ua = String(req.headers['user-agent'] || '');
      actor = requestActor(req, client, ua);
      if (forwardActor && !req.headers['x-overwatch-actor']) req.headers['x-overwatch-actor'] = actor;
      if (logRequests && MUTATING.has(req.method) && !pathname.startsWith(PREFIX)) {
        res.once('finish', () => send({
          op: 'request', method: req.method, path: pathname, query, status: res.statusCode, client, ua, actor,
          headers: { 'sec-fetch-site': String(req.headers['sec-fetch-site'] || '') },
        }, app));
      }
    } catch (e) {
      warn('middleware', e);
    }
    return actor ? actorStore.run(actor, next) : next();
  };
}

/** Wrap a plain `(req, res) => ...` handler for http.createServer. Same options as middleware(). */
export function wrapHandler(handler, opts = {}) {
  const mw = middleware(opts);
  return (req, res) => mw(req, res, () => handler(req, res));
}

/**
 * Vite plugin: adds the middleware to the dev and preview servers and injects the
 * snippet into index.html while serving (not into production builds, which may be
 * hosted without overwatch).
 *   midi   the page uses Web MIDI: load ow.js in <head> without defer so it counts notes
 *   idle   minutes without input that still count as using the page (data-idle)
 */
export function overwatchVite({ midi = false, idle = null, ...opts } = {}) {
  return {
    name: 'overwatch',
    apply: 'serve',
    configureServer(server) { server.middlewares.use(middleware(opts)); },
    configurePreviewServer(server) { server.middlewares.use(middleware(opts)); },
    transformIndexHtml() {
      const attrs = { src: PREFIX + 'ow.js' };
      if (!midi) attrs.defer = true;
      if (idle) attrs['data-idle'] = String(idle);
      return [{ tag: 'script', attrs, injectTo: midi ? 'head-prepend' : 'body' }];
    },
  };
}

// ------------------------------------------------------------------ jobs and input

const newId = () => createHash('sha256').update(String(Math.random()) + process.hrtime.bigint()).digest('hex').slice(0, 12);
const clean = (d) => {
  if (!d || typeof d !== 'object') return null;
  const out = {};
  for (const [k, v] of Object.entries(d).slice(0, 8)) out[String(k).slice(0, 40)] = String(v).slice(0, 120);
  return out;
};

/**
 * Start a unit of the app's own work by hand. Returns { end(error?) }.
 * Prefer job() unless start and end happen in different places.
 */
export function startJob(name, { app = null, trigger = null, detail = null } = {}) {
  const j = { id: newId(), name: String(name).slice(0, 120), trigger: ACTORS.includes(trigger) ? trigger : currentActor(),
              t0: Date.now() / 1000, done: false };
  send({ op: 'job_start', id: j.id, name: j.name, trigger: j.trigger, t0: j.t0 }, app);
  return {
    id: j.id,
    trigger: j.trigger,
    end(error = null) {
      if (j.done) return; j.done = true;
      const err = error ? `${error.name || 'Error'}: ${error.message || error}`.slice(0, 200) : null;
      send({ op: 'job_end', id: j.id, name: j.name, trigger: j.trigger, t0: j.t0, t1: Date.now() / 1000,
             error: err, detail: clean(detail) }, app);
    },
  };
}

/**
 * Run `fn` as one logged job: duration, ok/failed, who started it. Returns fn's result;
 * fn's errors are recorded and rethrown unchanged.
 *   await job('teacher plan', () => runBrain(...), { detail: { brain } })
 * Inside a request handled by middleware()/wrapHandler(), `trigger` is who made the
 * request. Work handed to a queue loses that: capture currentActor() and pass it as `trigger`.
 */
export async function job(name, fn, opts = {}) {
  const j = startJob(name, opts);
  try {
    const r = await fn();
    j.end();
    return r;
  } catch (e) {
    j.end(e || new Error('failed'));
    throw e;
  }
}

/** Count `n` inputs of `kind` (midi, pads, keys, other) from hardware the server receives. Counts only. */
export function note(kind = 'other', n = 1, { app = null } = {}) {
  send({ op: 'note', kind: String(kind).slice(0, 20), n: Number(n) || 1 }, app);
}
