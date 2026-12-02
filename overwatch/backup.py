"""Mirror the local database to the user's backup folder, and read other machines' data back.

The live SQLite database always stays local (`~/.local/share/overwatch`); SQLite
must not live on a cloud-synced or network drive. The mirror is plain JSON
lines, append-only, one folder per machine:

    <backup_dir>/<machine>/<YYYY>-W<ww>.jsonl     one file per ISO week (Mon-Sun),
                                                  written even for weeks with nothing in them

Files from before v0.6.0 are monthly (<YYYY-MM>.jsonl); they are read the same way.

Each line is one record: {"type": "span"|"event"|"token", "key": ..., "row": {...}}.
Events and token rows are written once; a span is written again whenever it
grows (the last line for a key wins). Machines only ever write their own folder,
so two machines never touch the same file.

Pushing: whatever wasn't copied yet (tracked by cursors in the kv table) is
appended. If the backup folder is unavailable (its sync drive not mounted), nothing is
written and the cursors stay put, so everything goes out once it's back.

Pulling: other machines' files are imported into the local database (by byte
offset, so only new lines are read), which is what makes reports cover every
machine. `restore` also imports this machine's own folder into an empty
database after a disk failure.

Settings: ~/.config/overwatch/config.toml
    backup_dir    = "<a folder inside a synced drive>"
    require_mount = "<that drive's mount point>"   # only write when this is a live mount
Environment overrides: OVERWATCH_BACKUP_DIR, OVERWATCH_REQUIRE_MOUNT.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import config, store

SPAN_COLS = ("app", "kind", "start", "end", "last_human", "beats", "meta")
EVENT_COLS = ("ts", "app", "kind", "source", "type", "detail")
ACTIVITY_COLS = ("ts", "app", "kind", "source", "keys", "clicks", "touches", "move_s", "scrolls", "pads",
                 "midi", "other")
TOKEN_COLS = ("ts", "app", "kind", "tool", "session", "model", "request_id", "input", "output",
              "thinking", "cache_read", "cache_write", "subagent")


# ------------------------------------------------------------------ config

def settings() -> dict:
    cfg = config.settings()
    backup_dir = os.environ.get("OVERWATCH_BACKUP_DIR") or cfg.get("backup_dir")
    if os.environ.get("OVERWATCH_DB") and not os.environ.get("OVERWATCH_BACKUP_DIR"):
        # A test or scratch database never goes to the real backup.
        backup_dir = None
    mount = os.environ.get("OVERWATCH_REQUIRE_MOUNT", cfg.get("require_mount"))
    return {
        "backup_dir": Path(backup_dir).expanduser() if backup_dir else None,
        "require_mount": Path(mount).expanduser() if mount else None,
    }


def available() -> tuple[bool, str]:
    s = settings()
    if not s["backup_dir"]:
        if os.environ.get("OVERWATCH_DB"):
            return False, "OVERWATCH_DB is a scratch database (set OVERWATCH_BACKUP_DIR to back it up)"
        return False, f"no backup_dir set in {config.config_file()} (see `overwatch init`)"
    mount = s["require_mount"]
    if mount and not os.path.ismount(mount):
        return False, f"{mount} is not mounted (is the sync client running?)"
    try:
        s["backup_dir"].mkdir(mode=0o700, parents=True, exist_ok=True)
        probe = s["backup_dir"] / f".probe-{store.MACHINE}"
        probe.write_text("ok")
        probe.unlink()
    except OSError as e:
        return False, f"{s['backup_dir']} not writable: {e}"
    return True, str(s["backup_dir"])


@contextmanager
def _lock():
    path = store.db_path().parent / "backup.lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ------------------------------------------------------------------- keys

def _db_id(con) -> str:
    """Random id of this database file. Part of every record key, so a rebuilt
    database never reuses the keys of the one it replaced."""
    v = store.kv_get(con, "backup:db_id")
    if not v:
        v = uuid.uuid4().hex[:8]
        store.kv_set(con, "backup:db_id", v)
    return v


def _key(row, table: str, db_id: str) -> str:
    return row["origin"] or f"{store.MACHINE}:{db_id}:{table}:{row['id']}"


# -------------------------------------------------------------------- push

def pending(con) -> int:
    e = int(store.kv_get(con, "backup:events", "0"))
    t = int(store.kv_get(con, "backup:tokens", "0"))
    s = float(store.kv_get(con, "backup:spans", "0"))
    a = int(store.kv_get(con, "backup:activity", "0"))
    m = store.MACHINE
    return sum(con.execute(q, (m, c)).fetchone()[0] for q, c in (
        ("SELECT count(*) FROM activity WHERE machine=? AND id>?", a),
        ("SELECT count(*) FROM events WHERE machine=? AND id>?", e),
        ("SELECT count(*) FROM tokens WHERE machine=? AND id>?", t),
        ("SELECT count(*) FROM spans WHERE machine=? AND end>?", s)))


def week_of(ts: float) -> str:
    """The backup file a record goes in: its ISO week, e.g. 2026-W49 (Monday to Sunday)."""
    y, w, _ = datetime.fromtimestamp(ts).isocalendar()
    return f"{y}-W{w:02d}"


def _empty_weeks(out_dir: Path, first: float | None) -> None:
    """Every week from this machine's first record to now gets a file, empty if nothing happened."""
    from datetime import date, timedelta
    day = date.fromtimestamp(min(first or time.time(), time.time()))
    day -= timedelta(days=day.weekday())                       # that week's Monday
    while day <= date.today():
        y, w, _ = day.isocalendar()
        f = out_dir / f"{y}-W{w:02d}.jsonl"
        if not f.exists():
            f.touch(mode=0o600)
        day += timedelta(days=7)


def push() -> str:
    ok, why = available()
    if not ok:
        con = store.connect()
        n = pending(con)
        con.close()
        return f"backup skipped: {why}; {n} record(s) kept locally until it's back"
    out_dir = settings()["backup_dir"] / store.MACHINE
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with store.Tx() as con:
        db_id = _db_id(con)
        e0 = int(store.kv_get(con, "backup:events", "0"))
        t0 = int(store.kv_get(con, "backup:tokens", "0"))
        s0 = float(store.kv_get(con, "backup:spans", "0"))
        m = store.MACHINE
        spans = con.execute("SELECT * FROM spans WHERE machine=? AND end>? ORDER BY end", (m, s0)).fetchall()
        events = con.execute("SELECT * FROM events WHERE machine=? AND id>? ORDER BY id", (m, e0)).fetchall()
        toks = con.execute("SELECT * FROM tokens WHERE machine=? AND id>? ORDER BY id", (m, t0)).fetchall()
        a0 = int(store.kv_get(con, "backup:activity", "0"))
        acts = con.execute("SELECT * FROM activity WHERE machine=? AND id>? ORDER BY id", (m, a0)).fetchall()
        span_keys = {r["id"]: _key(r, "spans", db_id) for r in
                     con.execute("SELECT id, origin FROM spans WHERE machine=?", (m,))}
        by_week: dict[str, list[str]] = {}

        def put(ts: float, rec: dict) -> None:
            by_week.setdefault(week_of(ts), []).append(
                json.dumps(rec, ensure_ascii=False, separators=(",", ":")))

        for r in spans:
            put(r["start"], {"type": "span", "key": _key(r, "spans", db_id), "machine": m,
                             "row": {c: r[c] for c in SPAN_COLS}})
        for r in events:
            put(r["ts"], {"type": "event", "key": _key(r, "events", db_id), "machine": m,
                          "span": span_keys.get(r["span_id"]), "row": {c: r[c] for c in EVENT_COLS}})
        for r in toks:
            put(r["ts"], {"type": "token", "key": f"{r['tool']}:{r['request_id']}", "machine": m,
                          "span": span_keys.get(r["span_id"]), "row": {c: r[c] for c in TOKEN_COLS}})
        for r in acts:
            put(r["ts"], {"type": "activity", "key": _key(r, "activity", db_id), "machine": m,
                          "span": span_keys.get(r["span_id"]), "row": {c: r[c] for c in ACTIVITY_COLS}})
        first = con.execute("SELECT min(start) FROM spans WHERE machine=? AND origin IS NULL", (m,)).fetchone()[0]
        _empty_weeks(out_dir, first)
        for week, lines in sorted(by_week.items()):
            fd = os.open(out_dir / f"{week}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
        # Only now that the lines are on disk do the cursors move.
        if events:
            store.kv_set(con, "backup:events", str(events[-1]["id"]))
        if toks:
            store.kv_set(con, "backup:tokens", str(toks[-1]["id"]))
        if spans:
            store.kv_set(con, "backup:spans", repr(spans[-1]["end"]))
        if acts:
            store.kv_set(con, "backup:activity", str(acts[-1]["id"]))
        store.kv_set(con, "backup:last_ok", repr(time.time()))
    n = len(spans) + len(events) + len(toks) + len(acts)
    return f"backup: {n} record(s) written to {out_dir}" if n else f"backup: up to date ({out_dir})"


# -------------------------------------------------------------------- pull

def _import_line(con, rec: dict, span_ids: dict) -> None:
    row = rec["row"]
    machine = rec["machine"]
    if rec["type"] == "span":
        found = con.execute("SELECT id, end FROM spans WHERE origin=?", (rec["key"],)).fetchone()
        vals = [row.get(c) for c in SPAN_COLS]
        if found and (row.get("end") or 0) < (found["end"] or 0):
            span_ids[rec["key"]] = found["id"]   # an older copy of a span we already have longer
            return
        if found:
            con.execute("UPDATE spans SET " + ", ".join(f"{c}=?" for c in SPAN_COLS) + " WHERE id=?",
                        (*vals, found["id"]))
            span_ids[rec["key"]] = found["id"]
        else:
            cur = con.execute("INSERT INTO spans(machine, origin, " + ", ".join(SPAN_COLS) + ") VALUES(?,?,"
                              + ",".join("?" * len(SPAN_COLS)) + ")", (machine, rec["key"], *vals))
            span_ids[rec["key"]] = cur.lastrowid
        return
    span_id = None
    if rec.get("span"):
        span_id = span_ids.get(rec["span"])
        if span_id is None:
            hit = con.execute("SELECT id FROM spans WHERE origin=?", (rec["span"],)).fetchone()
            span_id = span_ids[rec["span"]] = hit["id"] if hit else None
    if rec["type"] == "event":
        con.execute("INSERT OR IGNORE INTO events(machine, origin, span_id, " + ", ".join(EVENT_COLS)
                    + ") VALUES(?,?,?," + ",".join("?" * len(EVENT_COLS)) + ")",
                    (machine, rec["key"], span_id, *[row.get(c) for c in EVENT_COLS]))
    elif rec["type"] == "activity":
        con.execute("INSERT OR IGNORE INTO activity(machine, origin, span_id, " + ", ".join(ACTIVITY_COLS)
                    + ") VALUES(?,?,?," + ",".join("?" * len(ACTIVITY_COLS)) + ")",
                    (machine, rec["key"], span_id, *[row.get(c, 0) for c in ACTIVITY_COLS]))
    elif rec["type"] == "token":
        con.execute("INSERT OR IGNORE INTO tokens(machine, span_id, " + ", ".join(TOKEN_COLS)
                    + ") VALUES(?,?," + ",".join("?" * len(TOKEN_COLS)) + ")",
                    (machine, span_id, *[row.get(c) for c in TOKEN_COLS]))


def pull(include_self: bool = False) -> str:
    ok, why = available()
    if not ok:
        return f"pull skipped: {why}"
    root = settings()["backup_dir"]
    imported, machines = 0, set()
    for mdir in sorted(p for p in root.iterdir() if p.is_dir()):
        if mdir.name == store.MACHINE and not include_self:
            continue
        for f in sorted(mdir.glob("*.jsonl")):
            with store.Tx() as con:
                okey = f"pull:offset:{f}"
                offset = int(store.kv_get(con, okey, "0"))
                size = f.stat().st_size
                if size < offset:
                    offset = 0  # file replaced: re-read (imports are idempotent)
                if size == offset:
                    continue
                with f.open("rb") as fh:
                    fh.seek(offset)
                    data = fh.read()
                end = data.rfind(b"\n") + 1
                span_ids: dict = {}
                for line in data[:end].splitlines():
                    try:
                        rec = json.loads(line)
                        _import_line(con, rec, span_ids)
                        imported += 1
                        machines.add(rec["machine"])
                    except (ValueError, KeyError, TypeError):
                        continue
                store.kv_set(con, okey, str(offset + end))
    if not imported:
        return "pull: nothing new"
    return f"pull: {imported} record(s) from {', '.join(sorted(machines))}"


def restore() -> str:
    """Rebuild this machine's history from the backup (after a dead disk)."""
    con = store.connect()
    mine = con.execute("SELECT count(*) FROM spans WHERE machine=?", (store.MACHINE,)).fetchone()[0]
    con.close()
    if mine:
        return ("this database already has data for this machine; restore only runs on an empty one "
                f"(move {store.db_path()} aside first if you really want to rebuild it)")
    msg = pull(include_self=True)
    with store.Tx() as con:
        # Everything restored is already in the backup: start the push cursors after it.
        for table, key in (("events", "backup:events"), ("tokens", "backup:tokens"),
                           ("activity", "backup:activity")):
            n = con.execute(f"SELECT coalesce(max(id),0) FROM {table} WHERE machine=?", (store.MACHINE,)).fetchone()[0]
            store.kv_set(con, key, str(n))
        end = con.execute("SELECT coalesce(max(end),0) FROM spans WHERE machine=?", (store.MACHINE,)).fetchone()[0]
        store.kv_set(con, "backup:spans", repr(end))
    return "restore: " + msg


def sync(auto: bool = False) -> str:
    """Push and pull. Reports call it first (auto); OVERWATCH_NO_AUTO_BACKUP=1 turns that off."""
    if auto and os.environ.get("OVERWATCH_NO_AUTO_BACKUP"):
        return "backup: auto sync off (OVERWATCH_NO_AUTO_BACKUP)"
    with _lock() as got:
        if not got:
            return "backup: another sync is running"
        return push() + "\n" + pull()


def status() -> str:
    s = settings()
    ok, why = available()
    con = store.connect()
    n = pending(con)
    last = store.kv_get(con, "backup:last_ok")
    con.close()
    when = datetime.fromtimestamp(float(last)).strftime("%Y-%m-%d %H:%M") if last else "never"
    state = "available" if ok else f"UNAVAILABLE ({why})"
    return (f"backup: {s['backup_dir'] or '(not configured)'}  [{state}]\n"
            f"        last copied {when}; {n} record(s) waiting")
