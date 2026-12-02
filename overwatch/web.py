"""Hooking an app's own web server up to overwatch. No service of its own.

Adds two routes to the app:
    GET  /__overwatch/ow.js   the browser snippet
    POST /__overwatch/beat    where the snippet reports time and actions
and records every state-changing request (POST/PUT/PATCH/DELETE) that a
browser makes to the app, so you can see what you changed even if the page
never told the snippet about it.

Stdlib http.server apps:
    from overwatch.web import patch_handler
    patch_handler(MyHandler)                    # app name from .overwatch.toml

FastAPI / Starlette / any ASGI app:
    from overwatch.web import OverwatchASGI
    app.add_middleware(OverwatchASGI)

Flask / any WSGI app:
    from overwatch.web import OverwatchWSGI
    app.wsgi_app = OverwatchWSGI(app.wsgi_app)

Then add to the page:  <script src="/__overwatch/ow.js" defer></script>

Every entry point swallows its own errors: overwatch can never take an app down.
"""
from __future__ import annotations

import json
import sys
import time
import traceback
from pathlib import Path

from . import config, jobs, store

PREFIX = "/__overwatch/"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
JS_PATH = Path(__file__).parent / "static" / "ow.js"
MAX_BODY = 256 * 1024
ACTION_TYPES = {"click", "change", "submit", "page", "drag", "typed"}
# Browsers re-check the snippet on every page load (a tiny 304 when unchanged),
# so an upgraded ow.js takes effect at once instead of sitting in a cache.
JS_CACHE = "no-cache"


def _etag(js: bytes) -> str:
    import hashlib
    return '"' + hashlib.sha256(js).hexdigest()[:20] + '"'


def _warn(where: str) -> None:
    print(f"[overwatch] {where} failed (ignored):", file=sys.stderr)
    traceback.print_exc(limit=2, file=sys.stderr)


def _resolve_app(name: str | None) -> str:
    return name or config.app_name()


def _h(headers, name: str) -> str:
    return headers.get(name) or headers.get(name.title()) or headers.get(name.lower()) or ""


def _browser(headers) -> bool:
    """True for requests a browser made from the app's own pages. Scripts,
    agents and curl don't send Sec-Fetch-Site."""
    return _h(headers, "sec-fetch-site") in ("same-origin", "same-site")


# (client ip, user agent) -> when a page in that browser last reported an agent tab
_AUTOMATED: dict[tuple[str, str], float] = {}
AUTOMATED_FOR = 150
# tab id -> "agent" | "human", decided on the tab's first beat
_TABS: dict[str, str] = {}
# An agent used a browser tool this recently (hooks write it): new local tabs are its tabs.
AGENT_BROWSER_WINDOW = 120
_LOCAL_ADDRS: set[str] | None = None


def _local(client: str) -> bool:
    """Is the browser on this same machine (where the agents run)?"""
    global _LOCAL_ADDRS
    if _LOCAL_ADDRS is None:
        import socket
        addrs = {"127.0.0.1", "::1", "localhost"}
        try:
            addrs |= {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None)}
        except OSError:
            pass
        _LOCAL_ADDRS = addrs
    return client in _LOCAL_ADDRS or client.startswith("127.") or client.startswith("::ffff:127.")


def _tab_actor(con, data: dict, client: str, now: float) -> str:
    """agent or human for the tab sending this beat."""
    tab = str(data.get("tab") or "")[:16]
    if data.get("webdriver"):
        actor = "agent"
    elif tab in _TABS:
        actor = _TABS[tab]
    else:
        last = float(store.kv_get(con, "agent_browser:last", "0") or 0)
        actor = "agent" if _local(client) and now - last < AGENT_BROWSER_WINDOW else "human"
    if tab:
        if len(_TABS) > 5000:
            _TABS.clear()
        _TABS[tab] = actor
    return actor
# (app, method, path) -> last time a system request to it was logged
_SYSTEM_SEEN: dict[tuple[str, str, str], float] = {}
SYSTEM_REPEAT = 600


def request_actor(headers, client: str = "", ua: str = "") -> str:
    """human, agent or system, for one request.
    1. `X-Overwatch-Actor: human|agent|system` if the caller says so
    2. a browser on the app's own page: human, unless that browser reported
       itself as automated (navigator.webdriver: Playwright, Selenium, ...)
    3. anything else (scripts, daemons, other services): system"""
    declared = _h(headers, "x-overwatch-actor").strip().lower()
    if declared in jobs.ACTORS:
        return declared
    if _browser(headers):
        seen = _AUTOMATED.get((client, ua))
        return "agent" if seen and time.time() - seen < AUTOMATED_FOR else "human"
    return "system"


def cross_site(headers) -> bool:
    """A beat sent by some other website's page (Sec-Fetch-Site / Origin say so).
    Such pages could otherwise post fake activity to apps on localhost."""
    if _h(headers, "sec-fetch-site") == "cross-site":
        return True
    origin, host = _h(headers, "origin"), _h(headers, "host")
    if origin and host and origin != "null":
        from urllib.parse import urlsplit
        o = urlsplit(origin).hostname or ""
        h = host.rsplit(":", 1)[0].strip("[]") if not host.startswith("[") else host[1:host.find("]")]
        local = {"localhost", "127.0.0.1", "::1"}
        return not (o == h or (o in local and h in local))
    return False


def query_names(query: str) -> str:
    """Only the parameter names of a query string: values may be tokens or personal data."""
    from urllib.parse import parse_qsl
    try:
        names = [k for k, _ in parse_qsl(query or "", keep_blank_values=True)]
    except ValueError:
        return ""
    return "&".join(dict.fromkeys(n[:40] for n in names))[:200]


def ingest_beat(app: str, body: bytes, client: str = "", ua: str = "", headers=None) -> str | None:
    """Record one beat from ow.js. Returns who the tab belongs to (human/agent)."""
    if headers is not None and cross_site(headers):
        return None
    data = json.loads(body or b"{}")
    if not isinstance(data, dict):
        return None
    now = time.time()
    actions = data.get("actions") if isinstance(data.get("actions"), list) else []
    with store.Tx() as con:
        automated = _tab_actor(con, data, client, now) == "agent"
        if automated:
            _AUTOMATED[(client, ua)] = now
        kind = "agent_use" if automated else "use"
        span = None
        meta = {"client": client, "ua": ua[:160], "tab": str(data.get("tab", ""))[:16]}
        if data.get("active"):
            span = store.beat(con, app, kind, now, human=not automated, meta=meta)
        elif data.get("open") and not automated:
            store.beat(con, app, "open", now, meta=meta)
        if span is None:
            span = store.latest_span(con, app, kind, now)
        if isinstance(data.get("input"), dict):
            store.add_activity(con, app, kind, "browser", data["input"], span, now)
        for a in actions[:200]:
            if not isinstance(a, dict) or a.get("type") not in ACTION_TYPES:
                continue
            t = a.pop("t", None)
            t = t if isinstance(t, (int, float)) and abs(t - now) < 86400 else now
            detail = {k: (str(v)[:200] if v is not None else None) for k, v in list(a.items())[:10] if k != "type"}
            store.event(con, app, kind, "browser", a["type"], detail, span, t)
    store.maybe_backup()
    return "agent" if automated else "human"


def note_request(app: str, method: str, path: str, query: str, status: int | None, headers,
                 client: str = "", ua: str = "", actor: str | None = None) -> None:
    if method not in MUTATING or path.startswith(PREFIX):
        return
    actor = actor or request_actor(headers, client, ua)
    if actor == "system":
        # Daemons may POST every few seconds: log each endpoint at most every 10 min.
        key, now = (app, method, path), time.time()
        if now - _SYSTEM_SEEN.get(key, 0) < SYSTEM_REPEAT:
            return
        _SYSTEM_SEEN[key] = now
    with store.Tx() as con:
        if actor == "human":
            kind, span = "use", store.beat(con, app, "use", human=True)
        elif actor == "agent":
            kind, span = "agent_use", store.beat(con, app, "agent_use")
        else:
            kind, span = "system", None
        detail = {"method": method, "path": path[:200], "status": status, "actor": actor}
        if query and query_names(query):
            detail["query"] = query_names(query)     # names only, e.g. "page&sort"
        if actor != "human" and ua:
            detail["ua"] = ua[:80]
        store.event(con, app, kind, "server", "request", detail, span)


# --------------------------------------------------------------- http.server

def patch_handler(handler_cls, app: str | None = None):
    """Patch a BaseHTTPRequestHandler subclass in place. Returns it."""
    try:
        if getattr(handler_cls, "__overwatch__", False):
            return handler_cls
        name = _resolve_app(app)
        js = JS_PATH.read_bytes()

        orig_send_response = handler_cls.send_response

        def send_response(self, code, message=None):
            self._ow_status = code
            return orig_send_response(self, code, message)

        handler_cls.send_response = send_response

        def serve_own(self, method: str, path: str) -> bool:
            if not path.startswith(PREFIX):
                return False
            sub = path[len(PREFIX):]
            if method == "GET" and sub == "ow.js":
                tag = _etag(js)
                fresh = self.headers.get("If-None-Match") == tag
                self.send_response(304 if fresh else 200)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", JS_CACHE)
                if fresh:
                    self.end_headers()
                    return True
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(js)))
                self.end_headers()
                self.wfile.write(js)
                return True
            if method == "POST" and sub == "beat":
                n = min(int(self.headers.get("Content-Length") or 0), MAX_BODY)
                body = self.rfile.read(n) if n else b""
                try:
                    ingest_beat(name, body, self.client_address[0] if self.client_address else "",
                                self.headers.get("User-Agent", ""), self.headers)
                except Exception:
                    _warn("beat")
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return True
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True

        def wrap(method: str):
            orig = getattr(handler_cls, "do_" + method, None)

            def handler(self, *a, **kw):
                path, _, query = self.path.partition("?")
                try:
                    if serve_own(self, method, path):
                        return None
                except Exception:
                    _warn("route")
                    return None
                if orig is None:
                    self.send_error(501, f"Unsupported method ({method!r})")
                    return None
                self._ow_status = None
                client = self.client_address[0] if self.client_address else ""
                ua = self.headers.get("User-Agent", "")
                actor, token = None, None
                try:
                    actor = request_actor(self.headers, client, ua)
                    token = jobs.set_actor(actor, name)   # jobs started here know who asked
                except Exception:
                    _warn("actor")
                try:
                    return orig(self, *a, **kw)
                finally:
                    if token is not None:
                        jobs.reset_actor(token)
                    try:
                        note_request(name, method, path, query, self._ow_status, self.headers, client, ua, actor)
                    except Exception:
                        _warn("request log")

            handler.__name__ = "do_" + method
            return handler

        for m in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            if m in ("GET", "POST") or hasattr(handler_cls, "do_" + m):
                setattr(handler_cls, "do_" + m, wrap(m))
        handler_cls.__overwatch__ = True
    except Exception:
        _warn("patch_handler")
    return handler_cls


# ---------------------------------------------------------------------- ASGI

class OverwatchASGI:
    def __init__(self, app, name: str | None = None):
        self.app = app
        self.name = _resolve_app(name)
        self.js = JS_PATH.read_bytes()

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        import asyncio

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        if path.startswith(PREFIX):
            sub = path[len(PREFIX):]
            if method == "GET" and sub == "ow.js":
                tag = _etag(self.js)
                cache = [(b"etag", tag.encode()), (b"cache-control", JS_CACHE.encode())]
                if _asgi_headers(scope).get("if-none-match") == tag:
                    return await _asgi_reply(send, 304, b"", cache)
                return await _asgi_reply(send, 200, self.js, [
                    (b"content-type", b"application/javascript; charset=utf-8"), *cache])
            if method == "POST" and sub == "beat":
                body = b""
                while True:
                    msg = await receive()
                    body += msg.get("body", b"")
                    if not msg.get("more_body") or len(body) > MAX_BODY:
                        break
                hdrs = _asgi_headers(scope)
                client = (scope.get("client") or ("",))[0]
                try:
                    await asyncio.to_thread(ingest_beat, self.name, body[:MAX_BODY], client,
                                            hdrs.get("user-agent", ""), hdrs)
                except Exception:
                    _warn("beat")
                return await _asgi_reply(send, 204, b"")
            return await _asgi_reply(send, 404, b"")

        hdrs = _asgi_headers(scope)
        client = (scope.get("client") or ("",))[0]
        ua = hdrs.get("user-agent", "")
        actor, token = None, None
        try:
            actor = request_actor(hdrs, client, ua)
            token = jobs.set_actor(actor, self.name)   # jobs started here know who asked
        except Exception:
            _warn("actor")
        try:
            if method not in MUTATING:
                return await self.app(scope, receive, send)
            status = [None]

            async def send_spy(msg):
                if msg.get("type") == "http.response.start":
                    status[0] = msg.get("status")
                await send(msg)

            try:
                await self.app(scope, receive, send_spy)
            finally:
                try:
                    await asyncio.to_thread(note_request, self.name, method, path,
                                            scope.get("query_string", b"").decode("latin-1"),
                                            status[0], hdrs, client, ua, actor)
                except Exception:
                    _warn("request log")
        finally:
            if token is not None:
                jobs.reset_actor(token)


def _asgi_headers(scope) -> dict:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}


async def _asgi_reply(send, status: int, body: bytes, headers=()):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-length", str(len(body)).encode()), *headers]})
    await send({"type": "http.response.body", "body": body})


# ---------------------------------------------------------------------- WSGI

class OverwatchWSGI:
    def __init__(self, app, name: str | None = None):
        self.app = app
        self.name = _resolve_app(name)
        self.js = JS_PATH.read_bytes()

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "GET")
        if path.startswith(PREFIX):
            sub = path[len(PREFIX):]
            if method == "GET" and sub == "ow.js":
                tag = _etag(self.js)
                cache = [("ETag", tag), ("Cache-Control", JS_CACHE)]
                if environ.get("HTTP_IF_NONE_MATCH") == tag:
                    start_response("304 Not Modified", cache)
                    return [b""]
                start_response("200 OK", [("Content-Type", "application/javascript; charset=utf-8"),
                                          ("Content-Length", str(len(self.js))), *cache])
                return [self.js]
            if method == "POST" and sub == "beat":
                try:
                    n = min(int(environ.get("CONTENT_LENGTH") or 0), MAX_BODY)
                    hdrs = {k[5:].lower().replace("_", "-"): v for k, v in environ.items() if k.startswith("HTTP_")}
                    ingest_beat(self.name, environ["wsgi.input"].read(n) if n else b"",
                                environ.get("REMOTE_ADDR", ""), environ.get("HTTP_USER_AGENT", ""), hdrs)
                except Exception:
                    _warn("beat")
                start_response("204 No Content", [("Content-Length", "0")])
                return [b""]
            start_response("404 Not Found", [("Content-Length", "0")])
            return [b""]
        hdrs = {"sec-fetch-site": environ.get("HTTP_SEC_FETCH_SITE", ""),
                "x-overwatch-actor": environ.get("HTTP_X_OVERWATCH_ACTOR", "")}
        client, ua = environ.get("REMOTE_ADDR", ""), environ.get("HTTP_USER_AGENT", "")
        actor, token = None, None
        try:
            actor = request_actor(hdrs, client, ua)
            token = jobs.set_actor(actor, self.name)
        except Exception:
            _warn("actor")
        try:
            return self._call(environ, start_response, path, method, hdrs, client, ua, actor)
        finally:
            if token is not None:
                jobs.reset_actor(token)

    def _call(self, environ, start_response, path, method, hdrs, client, ua, actor):
        if method not in MUTATING:
            return self.app(environ, start_response)
        status = [None]

        def start_spy(st, headers, exc_info=None):
            try:
                status[0] = int(st.split()[0])
            except (ValueError, IndexError):
                pass
            return start_response(st, headers, exc_info) if exc_info else start_response(st, headers)

        result = self.app(environ, start_spy)
        try:
            note_request(self.name, method, path, environ.get("QUERY_STRING", ""), status[0], hdrs,
                         client, ua, actor)
        except Exception:
            _warn("request log")
        return result
