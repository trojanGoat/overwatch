"""Reading token usage out of Claude Code transcripts and Antigravity conversations.

Both are read *after the fact* by the Stop hooks; nothing here talks to a model
or the network. Every model call carries a request id, so re-reading the same
data never double-counts (store.add_tokens ignores ids it has seen).

Claude Code: the session transcript (JSONL, `transcript_path` in the hook
payload) plus its subagents' transcripts in `<transcript>/subagents/*.jsonl`.
Each assistant line has message.usage; one API call is spread over several
lines with the same requestId.

Antigravity: `~/.gemini/<product>/conversations/<conversationId>.db`, a SQLite
file whose `gen_metadata` rows are protobuf blobs. There is no published
schema; the usage block was identified by comparing against `agy -p
--output-format stream-json` output (see AGENTS.md > Antigravity token fields):

    usage message (has a request id string in field 7 and a sessionID map in 8)
      1  model id
      2  input tokens            (uncached)
      3  output tokens           (including thinking)
      5  cache-read tokens
      9  thinking tokens
      10 visible output tokens   (= 3 - 9)
    and in the message that contains it: 19 model slug, 21 model display name.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

AGY_PRODUCTS = ("antigravity-cli", "antigravity", "antigravity-ide")


# ------------------------------------------------------------------ Claude

def claude_transcripts(transcript_path: str) -> list[Path]:
    main = Path(transcript_path)
    paths = [main] if main.is_file() else []
    sub = main.with_suffix("") / "subagents"
    if sub.is_dir():
        paths += sorted(sub.glob("*.jsonl"))
    return paths


def read_claude(path: Path, offset: int = 0) -> tuple[list[dict], int]:
    """Usage records from `path` starting at byte `offset`. Returns (records, new offset).
    Stops at the last complete line so a half-written line is read next time."""
    calls: dict[str, dict] = {}
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n") + 1
    for raw in data[:end].splitlines():
        if b'"usage"' not in raw:
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        m = o.get("message") or {}
        u = m.get("usage")
        if o.get("type") != "assistant" or not isinstance(u, dict):
            continue
        rid = o.get("requestId") or m.get("id") or o.get("uuid")
        if not rid:
            continue
        try:
            ts = datetime.fromisoformat(o["timestamp"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, AttributeError):
            ts = None
        details = u.get("output_tokens_details") or {}
        calls[rid] = {  # later lines of the same call win (they carry final counts)
            "request_id": rid,
            "ts": ts,
            "model": m.get("model") or "",
            "session": o.get("sessionId") or "",
            "subagent": o.get("agentId") if o.get("isSidechain") else None,
            "input": int(u.get("input_tokens") or 0),
            "output": int(u.get("output_tokens") or 0),
            "thinking": int(details.get("thinking_tokens") or 0),
            "cache_read": int(u.get("cache_read_input_tokens") or 0),
            "cache_write": int(u.get("cache_creation_input_tokens") or 0),
        }
    return list(calls.values()), offset + end


# ------------------------------------------------------------- Antigravity

def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while True:
        if i >= len(b) or s > 63:
            raise ValueError("bad varint")
        x = b[i]
        i += 1
        r |= (x & 0x7F) << s
        s += 7
        if x < 0x80:
            return r, i


def _fields(b: bytes) -> list[tuple[int, int, object]]:
    out, i = [], 0
    while i < len(b):
        key, i = _varint(b, i)
        f, wt = key >> 3, key & 7
        if f == 0:
            raise ValueError("field 0")
        if wt == 0:
            v, i = _varint(b, i)
        elif wt == 1:
            v, i = b[i:i + 8], i + 8
        elif wt == 5:
            v, i = b[i:i + 4], i + 4
        elif wt == 2:
            n, i = _varint(b, i)
            if i + n > len(b):
                raise ValueError("overrun")
            v, i = b[i:i + n], i + n
        else:
            raise ValueError("wire type")
        out.append((f, wt, v))
    return out


def _text(v) -> str | None:
    if not isinstance(v, (bytes, bytearray)):
        return None
    try:
        return v.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_usage(fields) -> str | None:
    """Request id if these fields look like a usage block, else None."""
    ints = {f for f, wt, _ in fields if wt == 0}
    if not {1, 2, 3} <= ints:
        return None
    rid = next((_text(v) for f, wt, v in fields if f == 7 and wt == 2), None)
    has_session = any(f == 8 and wt == 2 and b"sessionID" in v for f, wt, v in fields)
    return rid if rid and has_session and rid.isprintable() and len(rid) < 128 else None


def _walk(b: bytes, found: dict, depth: int = 0, model: str = "") -> None:
    try:
        fields = _fields(b)
    except ValueError:
        return
    here = next((_text(v) for f, wt, v in fields if f == 19 and wt == 2), None)
    if here and here.isprintable() and len(here) < 80:
        model = here
    rid = _is_usage(fields)
    if rid:
        n = {f: v for f, wt, v in fields if wt == 0}
        found.setdefault(rid, {
            "request_id": rid, "model": model, "ts": None, "session": "", "subagent": None,
            "input": n.get(2, 0), "output": n.get(3, 0), "thinking": n.get(9, 0),
            "cache_read": n.get(5, 0), "cache_write": 0,
        })
        if model and not found[rid]["model"]:
            found[rid]["model"] = model
        return
    if depth < 8:
        for f, wt, v in fields:
            if wt == 2 and len(v) > 8:
                _walk(v, found, depth + 1, model)


def agy_db_path(conversation_id: str, transcript_path: str = "") -> Path | None:
    base = Path.home() / ".gemini"
    products = list(AGY_PRODUCTS)
    for p in AGY_PRODUCTS:  # prefer the product named in the transcript path
        if f"/{p}/" in (transcript_path or ""):
            products.remove(p)
            products.insert(0, p)
            break
    for p in products:
        f = base / p / "conversations" / f"{conversation_id}.db"
        if f.is_file():
            return f
    return None


def read_agy(db: Path) -> list[dict]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        found: dict = {}
        for (data,) in con.execute("SELECT data FROM gen_metadata"):
            if data:
                _walk(bytes(data), found)
        return list(found.values())
    finally:
        con.close()


def agy_product(transcript_path: str) -> str:
    for p in AGY_PRODUCTS:
        if f"/{p}/" in (transcript_path or ""):
            return p
    return ""


def _proc_parent(pid: int) -> int:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return int(stat.rsplit(")", 1)[1].split()[1])


def agy_interactive() -> bool | None:
    """For the Antigravity CLI: is a terminal attached to the agy process that
    ran this hook? None when it can't tell (not Linux, no agy ancestor)."""
    try:
        pid = os.getppid()
        for _ in range(8):
            if pid <= 1:
                return None
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
            if comm.startswith("agy") or comm.startswith("antigravity"):
                for fd in (0, 1, 2):
                    try:
                        if os.readlink(f"/proc/{pid}/fd/{fd}").startswith(("/dev/pts/", "/dev/tty")):
                            return True
                    except OSError:
                        pass
                return False
            pid = _proc_parent(pid)
    except (OSError, ValueError, IndexError):
        return None
    return None
