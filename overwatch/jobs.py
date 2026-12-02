"""System time: work the app does on its own (queued jobs, renders, scheduled tasks).

    from overwatch.jobs import job

    with job("render pack", detail={"pack": name}):
        render(name)

    @job("nightly sync")
    def nightly_sync(): ...

    async with job("fetch prices"):       # works for async code too
        ...

Each job is logged as system time, with how long it took, whether it failed,
and who started it (`trigger`):

  human   started by a request from a person's browser
  agent   started by an agent (agent-driven browser, an API call that says it
          is an agent, or a process run by Claude Code / Antigravity)
  system  everything else (schedulers, daemons, timers)

The trigger is picked up automatically when the job starts inside a web
request the overwatch adapter handled, or inside an agent's process. A job
handed to a worker thread loses that context; capture it first and pass it on:

    who = current_actor()                   # in the request handler
    queue.put((task, who))
    ...
    with job("render pack", trigger=who):   # in the worker

Overwatch errors never escape into the job; the job's own exceptions are
recorded and re-raised unchanged.
"""
from __future__ import annotations

import contextvars
import functools
import inspect
import os
import sys
import time
import uuid

from . import config, store

ACTORS = ("human", "agent", "system")
_ACTOR: contextvars.ContextVar[str | None] = contextvars.ContextVar("overwatch_actor", default=None)
_APP: contextvars.ContextVar[str | None] = contextvars.ContextVar("overwatch_app", default=None)
AGENT_ENV = config.AGENT_ENV   # plus the user's `agent_env` from config.toml


def _process_actor() -> str | None:
    forced = os.environ.get("OVERWATCH_ACTOR")
    if forced in ACTORS:
        return forced
    if any(os.environ.get(k) for k in config.agent_env()):
        return "agent"
    return None


def current_actor() -> str:
    """Who is behind the code running right now: human, agent or system."""
    return _ACTOR.get() or _process_actor() or "system"


def set_actor(actor: str | None, app: str | None = None):
    """Used by the web adapters around each request: who is asking, and which
    app is answering. Returns a token for reset_actor."""
    return (_ACTOR.set(actor if actor in ACTORS else None), _APP.set(app))


def reset_actor(token) -> None:
    try:
        _ACTOR.reset(token[0])
        _APP.reset(token[1])
    except (ValueError, LookupError, TypeError, IndexError):
        pass


def _warn(where: str) -> None:
    if isinstance(sys.exc_info()[1], store.NotConfigured):
        return   # overwatch isn't set up on this machine: stay silent
    print(f"[overwatch] job {where} failed (ignored)", file=sys.stderr)


def record_start(app: str, job_id: str, name: str, trigger: str, t0: float):
    """Log that a job started. Used by job() and by the Node bridge. Returns the span id."""
    with store.Tx() as con:
        span = store.interval(con, app, "system", t0, t0)
        store.event(con, app, "system", "job", "job_start",
                    {"job": job_id, "name": name, "trigger": trigger}, span, t0)
    return span


def record_finish(app: str, job_id: str, name: str, trigger: str, t0: float, t1: float,
                  error: str | None = None, detail: dict | None = None) -> None:
    """Log a finished job (ok, or failed with `error`). Used by job() and by the Node bridge."""
    d = {"job": job_id, "name": name, "trigger": trigger,
         "seconds": round(t1 - t0, 1), "status": "error" if error else "ok"}
    if error:
        d["error"] = str(error)[:200]
    if detail:
        d["detail"] = {str(k)[:40]: str(v)[:120] for k, v in list(detail.items())[:8]}
    with store.Tx() as con:
        span = store.interval(con, app, "system", t0, t1)
        store.event(con, app, "system", "job", "job", d, span, t1)
    store.maybe_backup()


class job:
    """Context manager / decorator that logs one unit of system work."""

    def __init__(self, name: str, *, app: str | None = None, trigger: str | None = None,
                 detail: dict | None = None):
        self.name = str(name)[:120]
        self.app = app
        self.trigger = trigger if trigger in ACTORS else None
        self.detail = detail
        self.id = None
        self.t0 = 0.0
        self.span = None

    # -- recording (never raises) --
    def _start(self) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.t0 = time.time()
        try:
            self.app = self.app or _APP.get() or config.app_name()
            self.trigger = self.trigger or current_actor()
            self.span = record_start(self.app, self.id, self.name, self.trigger, self.t0)
        except Exception:  # noqa: BLE001
            _warn("start")

    def beat(self) -> None:
        """Call now and then in very long jobs so a crash still leaves their time logged."""
        try:
            with store.Tx() as con:
                store.interval(con, self.app, "system", self.t0, time.time())
        except Exception:  # noqa: BLE001
            _warn("beat")

    def _finish(self, exc) -> None:
        try:
            error = f"{type(exc).__name__}: {exc}" if exc is not None else None
            record_finish(self.app, self.id, self.name, self.trigger, self.t0, time.time(), error, self.detail)
        except Exception:  # noqa: BLE001
            _warn("finish")

    # -- context manager --
    def __enter__(self):
        self._start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._finish(exc)
        return False

    async def __aenter__(self):
        self._start()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._finish(exc)
        return False

    # -- decorator --
    def __call__(self, fn):
        opts = {"app": self.app, "trigger": self.trigger, "detail": self.detail}
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def aw(*a, **kw):
                async with job(self.name, **opts):
                    return await fn(*a, **kw)
            return aw

        @functools.wraps(fn)
        def w(*a, **kw):
            with job(self.name, **opts):
                return fn(*a, **kw)
        return w
