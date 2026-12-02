"""Bridge for non-Python app servers (Node / Vite): one long-lived helper process.

The Node adapter (overwatch/node/index.mjs) starts this once per Node process:

    python3 -m overwatch.bridge [--app NAME]        (cwd = the app repo root)

and writes one JSON object per line to its stdin. Everything is recorded by the
same code the Python adapters use, so there is one writer and one set of rules.

    {"op": "beat",    "body": "<ow.js payload>", "client": ip, "ua": ua}
    {"op": "request", "method", "path", "query", "status", "headers": {...}, "client", "ua", "actor"}
    {"op": "job_start", "id", "name", "trigger", "t0"}
    {"op": "job_end",   "id", "name", "trigger", "t0", "t1", "error", "detail"}
    {"op": "note",    "kind", "n"}
Any message may carry "app" to override the default app name.

Replies on stdout, one JSON object per line, only for beats:
    {"op": "tab", "client", "ua", "actor": "human" | "agent"}
so the Node side can tell agent-driven browsers apart in its own request handling.

Never exits on a bad message. Stops when stdin closes or on SIGTERM, flushing
buffered hardware counts first.
"""
from __future__ import annotations

import json
import signal
import sys


def handle(msg: dict, default_app: str) -> dict | None:
    from . import activity, jobs, web

    op = msg.get("op")
    app = str(msg.get("app") or default_app)
    if op == "beat":
        client, ua = str(msg.get("client") or ""), str(msg.get("ua") or "")
        body = str(msg.get("body") or "").encode()[:web.MAX_BODY]
        headers = msg.get("headers") if isinstance(msg.get("headers"), dict) else None
        actor = web.ingest_beat(app, body, client, ua, headers)
        return {"op": "tab", "client": client, "ua": ua, "actor": actor} if actor else None
    if op == "request":
        headers = msg.get("headers") if isinstance(msg.get("headers"), dict) else {}
        status = msg.get("status") if isinstance(msg.get("status"), int) else None
        web.note_request(app, str(msg.get("method") or "").upper(), str(msg.get("path") or ""),
                         str(msg.get("query") or ""), status, headers,
                         str(msg.get("client") or ""), str(msg.get("ua") or ""), msg.get("actor") or None)
    elif op == "job_start":
        jobs.record_start(app, str(msg["id"])[:12], str(msg["name"])[:120], _trigger(msg), float(msg["t0"]))
    elif op == "job_end":
        detail = msg.get("detail") if isinstance(msg.get("detail"), dict) else None
        jobs.record_finish(app, str(msg["id"])[:12], str(msg["name"])[:120], _trigger(msg),
                           float(msg["t0"]), float(msg["t1"]), msg.get("error") or None, detail)
    elif op == "note":
        activity.note(str(msg.get("kind") or "other")[:20], int(msg.get("n") or 1), app=app)
    return None


def _trigger(msg: dict) -> str:
    from .jobs import ACTORS
    t = msg.get("trigger")
    return t if t in ACTORS else "system"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    from . import config
    app = argv[argv.index("--app") + 1] if "--app" in argv and argv.index("--app") + 1 < len(argv) else None
    default_app = app or config.app_name()
    # systemd stops the whole service with SIGTERM: exit normally so atexit flushes counts.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:  # the user's extra agent variables, so Node's currentActor() agrees with Python's
        print(json.dumps({"op": "config", "agent_env": list(config.agent_env())}), flush=True)
    except Exception:  # noqa: BLE001
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            reply = handle(msg, default_app) if isinstance(msg, dict) else None
            if reply:
                print(json.dumps(reply), flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[overwatch] bridge: {type(e).__name__}: {e} (ignored)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
