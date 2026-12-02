"""SQLite store: time spans (how long) and events (what happened).

Time is kept as *spans*. Each heartbeat either extends the latest span of the
same (machine, app, kind) or, after a long enough gap, starts a new one. So the
database stays small and the durations stay simple to add up.

kinds (who is doing what):
  use        you, operating the app in its web UI
  open       the app's page is open and visible, but nobody is touching it
  dev        you, servicing the app (an attended agent session in its repo)
  agent      agents servicing the app unattended (claude -p, agy -p, cron, ...)
  agent_use  agents operating the app (automated browser, API calls marked as agent)
  system     the app's own work: jobs, renders, scheduled tasks (overwatch.jobs)
Readers must accept kinds they don't know: newer machines may add some.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import time
from pathlib import Path

MACHINE = socket.gethostname()

# kind -> (seconds of credit one beat is worth, longest gap that still continues a span)
KINDS = {
    "use": (30, 90),
    "open": (300, 600),
    "dev": (120, 15 * 60),
    "agent": (60, 10 * 60),
    "agent_use": (30, 120),
    "system": (0, 120),
}
# A dev span only keeps growing from tool activity while a human prompt (or
# other human signal) happened within this window. Stops a 3-hour autonomous
# run started by one prompt from counting as 3 hours of *your* time.
HUMAN_WINDOW = 30 * 60

# Bump when the schema changes. Changes must be additive (new tables, new
# nullable columns): app repos may run an older vendored copy against the same
# database. See AGENTS.md > Compatibility rules.
SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS spans(
  id INTEGER PRIMARY KEY,
  machine TEXT NOT NULL, app TEXT NOT NULL, kind TEXT NOT NULL,
  start REAL NOT NULL, end REAL NOT NULL, last_human REAL,
  beats INTEGER NOT NULL DEFAULT 1, meta TEXT);
CREATE INDEX IF NOT EXISTS spans_lookup ON spans(machine, app, kind, end);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL,
  machine TEXT NOT NULL, app TEXT NOT NULL, kind TEXT NOT NULL,
  source TEXT NOT NULL, type TEXT NOT NULL, span_id INTEGER, detail TEXT);
CREATE INDEX IF NOT EXISTS events_lookup ON events(app, ts);
CREATE INDEX IF NOT EXISTS events_span ON events(span_id);
-- v2: token usage, one row per model call (request_id dedupes re-reads)
CREATE TABLE IF NOT EXISTS tokens(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL,
  machine TEXT NOT NULL, app TEXT NOT NULL, kind TEXT NOT NULL,
  tool TEXT NOT NULL, session TEXT, model TEXT, request_id TEXT NOT NULL,
  input INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0,
  thinking INTEGER NOT NULL DEFAULT 0, cache_read INTEGER NOT NULL DEFAULT 0,
  cache_write INTEGER NOT NULL DEFAULT 0, span_id INTEGER, subagent TEXT,
  UNIQUE(tool, request_id));
CREATE INDEX IF NOT EXISTS tokens_lookup ON tokens(app, ts);
-- v4: input activity counts (never which key/note), one row per report
CREATE TABLE IF NOT EXISTS activity(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL,
  machine TEXT NOT NULL, app TEXT NOT NULL, kind TEXT NOT NULL,
  source TEXT NOT NULL, span_id INTEGER, origin TEXT,
  keys INTEGER NOT NULL DEFAULT 0, clicks INTEGER NOT NULL DEFAULT 0,
  touches INTEGER NOT NULL DEFAULT 0, move_s INTEGER NOT NULL DEFAULT 0,
  scrolls INTEGER NOT NULL DEFAULT 0, pads INTEGER NOT NULL DEFAULT 0,
  midi INTEGER NOT NULL DEFAULT 0, other INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS activity_lookup ON activity(app, ts);
CREATE UNIQUE INDEX IF NOT EXISTS activity_origin ON activity(origin) WHERE origin IS NOT NULL;
-- v2: small key/value state for hooks (transcript offsets, open turns)
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT, updated REAL);
"""


class NotConfigured(RuntimeError):
    """No data folder chosen yet: run `overwatch init`. Entry points treat it as "record nothing"."""


def db_path() -> Path:
    env = os.environ.get("OVERWATCH_DB")
    if env:
        return Path(env).expanduser()
    from . import config
    d = config.path_setting("data_dir")
    if d is None:
        raise NotConfigured(f"overwatch has no data folder yet: run `overwatch init` (config: {config.config_file()})")
    return d / "overwatch.db"


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or db_path()
    new = not path.exists()
    if new:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=10000")
    con.executescript(SCHEMA)
    _migrate(con)
    if con.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    if new:
        try:
            os.chmod(path, 0o600)  # prompts and form values live here
        except OSError:
            pass
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """v3: `origin` marks rows imported from the backup (another machine, or a
    restore); it is their record key there. NULL for rows made here."""
    for table in ("spans", "events"):
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if "origin" not in cols:
            try:
                con.execute(f"ALTER TABLE {table} ADD COLUMN origin TEXT")
            except sqlite3.OperationalError:  # another process just added it
                pass
        con.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_origin ON {table}(origin)"
                    " WHERE origin IS NOT NULL")


class Tx:
    """`with Tx() as con:` - one IMMEDIATE transaction, closed afterwards."""

    def __init__(self, path: Path | None = None):
        self.path = path

    def __enter__(self) -> sqlite3.Connection:
        self.con = connect(self.path)
        self.con.execute("BEGIN IMMEDIATE")
        return self.con

    def __exit__(self, exc_type, exc, tb):
        try:
            self.con.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.con.close()
        return False


def beat(con, app: str, kind: str, t: float | None = None, human: bool = False,
         meta: dict | None = None) -> int | None:
    """Count time for (app, kind) at t. Returns the span id, or None when the
    beat doesn't count (a non-human dev beat with no human nearby)."""
    t = t or time.time()
    credit, gap = KINDS[kind]
    row = con.execute(
        "SELECT id, start, end, last_human FROM spans WHERE machine=? AND app=? AND kind=?"
        " ORDER BY end DESC LIMIT 1", (MACHINE, app, kind)).fetchone()
    live = row is not None and row["start"] - gap <= t <= row["end"] + gap
    if kind == "dev" and not human:
        if not live or t - (row["last_human"] or 0) > HUMAN_WINDOW:
            return None
    if live:
        con.execute(
            "UPDATE spans SET end=max(end, ?), beats=beats+1,"
            " last_human=CASE WHEN ? THEN max(coalesce(last_human,0), ?) ELSE last_human END"
            " WHERE id=?", (t + credit, human, t, row["id"]))
        return row["id"]
    cur = con.execute(
        "INSERT INTO spans(machine, app, kind, start, end, last_human, meta) VALUES(?,?,?,?,?,?,?)",
        (MACHINE, app, kind, t, t + credit, t if human else None,
         json.dumps(meta) if meta else None))
    return cur.lastrowid


def interval(con, app: str, kind: str, start: float, end: float) -> int:
    """Count the known stretch [start, end] for (app, kind), merging it into the
    latest span when they overlap or nearly touch (concurrent jobs)."""
    _, gap = KINDS[kind]
    row = con.execute(
        "SELECT id, start, end FROM spans WHERE machine=? AND app=? AND kind=?"
        " ORDER BY end DESC LIMIT 1", (MACHINE, app, kind)).fetchone()
    if row is not None and start <= row["end"] + gap and end >= row["start"] - gap:
        con.execute("UPDATE spans SET start=min(start, ?), end=max(end, ?), beats=beats+1 WHERE id=?",
                    (start, end, row["id"]))
        return row["id"]
    cur = con.execute("INSERT INTO spans(machine, app, kind, start, end) VALUES(?,?,?,?,?)",
                      (MACHINE, app, kind, start, end))
    return cur.lastrowid


def latest_span(con, app: str, kind: str, t: float) -> int | None:
    """The span a non-counting event belongs to, if one is close by."""
    _, gap = KINDS[kind]
    row = con.execute(
        "SELECT id FROM spans WHERE machine=? AND app=? AND kind=? AND end >= ? AND start <= ?"
        " ORDER BY end DESC LIMIT 1", (MACHINE, app, kind, t - gap, t + gap)).fetchone()
    return row["id"] if row else None


def event(con, app: str, kind: str, source: str, type_: str, detail: dict | None = None,
          span_id: int | None = None, t: float | None = None) -> None:
    t = t or time.time()
    if span_id is None:
        span_id = latest_span(con, app, kind, t)
    if detail:
        from .redact import scrub
        detail = scrub(detail)      # no secrets or emails reach the database, whatever the caller passed
    con.execute(
        "INSERT INTO events(ts, machine, app, kind, source, type, span_id, detail)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (t, MACHINE, app, kind, source, type_, span_id,
         json.dumps(detail, ensure_ascii=False) if detail else None))


def add_tokens(con, app: str, kind: str, tool: str, rec: dict, span_id: int | None = None) -> bool:
    """Record one model call. False if this request id was already counted."""
    ts = rec.get("ts") or time.time()
    if span_id is None:
        span_id = latest_span(con, app, kind, ts)
    cur = con.execute(
        "INSERT OR IGNORE INTO tokens(ts, machine, app, kind, tool, session, model, request_id,"
        " input, output, thinking, cache_read, cache_write, span_id, subagent)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts, MACHINE, app, kind, tool, rec.get("session") or "", rec.get("model") or "",
         rec["request_id"], rec.get("input", 0), rec.get("output", 0), rec.get("thinking", 0),
         rec.get("cache_read", 0), rec.get("cache_write", 0), span_id, rec.get("subagent")))
    return cur.rowcount > 0


INPUT_FIELDS = ("keys", "clicks", "touches", "move_s", "scrolls", "pads", "midi", "other")


def add_activity(con, app: str, kind: str, source: str, counts: dict, span_id: int | None = None,
                 t: float | None = None) -> bool:
    """Record input counts. Unknown names go to `other`; nothing is stored when all are zero."""
    row = dict.fromkeys(INPUT_FIELDS, 0)
    for k, v in (counts or {}).items():
        try:
            n = max(0, min(int(v), 1_000_000))
        except (TypeError, ValueError):
            continue
        row[k if k in row else "other"] += n
    if not any(row.values()):
        return False
    con.execute("INSERT INTO activity(ts, machine, app, kind, source, span_id, " + ", ".join(INPUT_FIELDS)
                + ") VALUES(?,?,?,?,?,?," + ",".join("?" * len(INPUT_FIELDS)) + ")",
                (t or time.time(), MACHINE, app, kind, source, span_id, *row.values()))
    return True


def kv_get(con, key: str, default: str | None = None) -> str | None:
    row = con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(con, key: str, value: str | None) -> None:
    if value is None:
        con.execute("DELETE FROM kv WHERE key=?", (key,))
    else:
        con.execute("INSERT INTO kv(key, value, updated) VALUES(?,?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                    (key, value, time.time()))


# ---------------------------------------------------------------- backup trigger

BACKUP_EVERY = 10 * 60


def _cli_path() -> Path | None:
    """The overwatch CLI: this checkout's launcher, or `overwatch` on PATH (from inside an app repo)."""
    here = Path(__file__).resolve().parent
    cli = here.parent / "bin" / "overwatch"
    if cli.is_file() and not (here / ".vendored.json").exists():
        return cli
    from . import config
    cli = config.path_setting("cli")     # written by `overwatch init`; services often lack ~/.local/bin on PATH
    if cli and cli.is_file():
        return cli
    import shutil
    found = shutil.which("overwatch")
    return Path(found) if found else None


def maybe_backup() -> None:
    """Start `overwatch backup` in the background at most every 10 minutes.
    Never waits for it and never raises: tracking must not depend on the backup."""
    if os.environ.get("OVERWATCH_NO_AUTO_BACKUP") == "1":
        return
    try:
        con = connect()
        try:
            last = float(kv_get(con, "backup:last_attempt", "0") or 0)
            now = time.time()
            if now - last < BACKUP_EVERY:
                return
            kv_set(con, "backup:last_attempt", repr(now))
        finally:
            con.close()
        cli = _cli_path()
        if cli:
            subprocess.Popen([str(cli), "backup", "--quiet"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
    except Exception:  # noqa: BLE001
        pass
