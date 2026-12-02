"""Reading the data back: totals, a per-session log, and a raw export."""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from . import store

KIND_LABEL = {
    "use": "you: using",
    "dev": "you: servicing",
    "agent": "agents: servicing",
    "agent_use": "agents: operating",
    "system": "system: jobs",
    "open": "open, idle",
}


def label(kind: str) -> str:
    return KIND_LABEL.get(kind, kind)  # newer machines may add kinds


def parse_since(s: str | None) -> float:
    if not s or s == "all":
        return 0.0
    m = re.fullmatch(r"(\d+)([hdwm])", s)
    if m:
        n, unit = int(m[1]), m[2]
        return time.time() - n * {"h": 3600, "d": 86400, "w": 7 * 86400, "m": 30 * 86400}[unit]
    if s == "today":
        return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return datetime.fromisoformat(s).timestamp()


def dur(sec: float) -> str:
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}s" if sec else "-"
    h, m = divmod(int(round(sec / 60)), 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def tok(n: float) -> str:
    n = int(n or 0)
    if n >= 1_000_000_000:
        return f"{n / 1e9:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.0f}k"
    return str(n) if n else "-"


HUMAN_KINDS = ("use", "dev")
AGENT_KINDS = ("agent", "agent_use")
SYSTEM_KINDS = ("system",)


def _union(intervals: list[tuple[float, float]]) -> float:
    """Total length of the intervals, counting overlaps once."""
    total, cur_s, cur_e = 0.0, None, None
    for a, b in sorted(intervals):
        if cur_e is None or a > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = a, b
        else:
            cur_e = max(cur_e, b)
    if cur_e is not None:
        total += cur_e - cur_s
    return total


def input_text(c) -> str:
    parts = [(c["keys"], "keys"), (c["clicks"], "clicks"), (c["touches"], "touches"),
             (c["scrolls"], "scrolls"), (c["pads"], "controller presses"), (c["midi"], "MIDI"),
             (c["other"], "other")]
    out = [f"{n:,} {what}" for n, what in parts if n]
    if c["move_s"]:
        out.insert(2, f"{dur(c['move_s'])} mouse")
    return ", ".join(out)


def _table(rows: list[list[str]], left: int) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(v.ljust(w) if i < left else v.rjust(w) for i, (v, w) in enumerate(zip(r, widths)))
             for r in rows]
    lines.insert(1, "-" * len(lines[0]))
    return "\n".join(lines)


def _where(t0: float, app: str | None, machine: str | None, ts: str = "ts") -> tuple[str, list]:
    q, args = f" WHERE {ts} >= ?", [t0]
    if app:
        q += " AND app = ?"
        args.append(app)
    if machine:
        q += " AND machine = ?"
        args.append(machine)
    return q, args


def _spans(con, since: float, app: str | None, machine: str | None):
    q = "SELECT * FROM spans WHERE end >= ?"
    args: list = [since]
    if app:
        q += " AND app = ?"
        args.append(app)
    if machine:
        q += " AND machine = ?"
        args.append(machine)
    return con.execute(q + " ORDER BY start", args).fetchall()


def _bucket(ts: float, by: str) -> str:
    d = datetime.fromtimestamp(ts)
    if by == "day":
        return d.strftime("%Y-%m-%d %a")
    if by == "week":
        monday = d - timedelta(days=d.weekday())
        return "wk of " + monday.strftime("%Y-%m-%d")
    return d.strftime("%Y-%m")


def summary(since: str | None = "30d", app: str | None = None, by: str | None = None,
            machine: str | None = None) -> str:
    t0 = parse_since(since)
    con = store.connect()
    rows = _spans(con, t0, app, machine)
    totals: dict = defaultdict(lambda: defaultdict(float))
    sessions: dict = defaultdict(Counter)
    for r in rows:
        key = (r["app"], _bucket(r["start"], by) if by else "")
        totals[key][r["kind"]] += r["end"] - max(r["start"], t0)
        sessions[key][r["kind"]] += 1
    ev_q = "SELECT app, ts, type, kind, detail FROM events WHERE ts >= ?" + (" AND app = ?" if app else "") + \
           (" AND machine = ?" if machine else "")
    args = [t0] + ([app] if app else []) + ([machine] if machine else [])
    counts: dict = defaultdict(Counter)
    for e in con.execute(ev_q, args):
        key = (e["app"], _bucket(e["ts"], by) if by else "")
        counts[key][e["type"]] += 1
        if e["kind"] == "use" and e["type"] in ("click", "change", "submit", "request"):
            counts[key]["human_action"] += 1
        if e["type"] == "job" and e["detail"] and '"status": "error"' in e["detail"]:
            counts[key]["job_failed"] += 1
    inputs: dict = defaultdict(Counter)
    w, wargs = _where(t0, app, machine)
    for r in con.execute("SELECT * FROM activity" + w + " AND kind='use'", wargs):
        key = (r["app"], _bucket(r["ts"], by) if by else "")
        for f in store.INPUT_FIELDS:
            inputs[key][f] += r[f]
    toks: dict = defaultdict(Counter)
    for t in con.execute("SELECT app, ts, input + cache_read + cache_write AS i, output AS o FROM tokens" + w, wargs):
        key = (t["app"], _bucket(t["ts"], by) if by else "")
        toks[key]["in"] += t["i"]
        toks[key]["out"] += t["o"]
    con.close()
    keys = sorted(set(totals) | set(counts) | set(toks))
    if not keys:
        return "No activity recorded in that window."
    head = ["app"] + (["period"] if by else []) + [
        "you:using", "you:servicing", "agents:servicing", "agents:operating", "system:jobs", "(open idle)",
        "prompts", "edits", "commits", "jobs", "your actions", "your input", "tokens in/out"]
    out = [head]
    for k in keys:
        t, s, c = totals[k], sessions[k], counts[k]
        jobs_n = str(c["job"] or "-") + (f" ({c['job_failed']} failed)" if c["job_failed"] else "")
        out.append([k[0]] + ([k[1]] if by else []) + [
            dur(t["use"]), dur(t["dev"]), dur(t["agent"]), dur(t["agent_use"]), dur(t["system"]), dur(t["open"]),
            str(c["prompt"] or "-"), str(c["edit"] or "-"), str(c["commit"] or "-"), jobs_n,
            str(c["human_action"] or "-"),
            f"{sum(v for f, v in inputs[k].items() if f != 'move_s'):,} events" if inputs[k] else "-",
            f"{tok(toks[k]['in'])}/{tok(toks[k]['out'])}" if toks[k] else "-"])
    widths = [max(len(r[i]) for r in out) for i in range(len(head))]
    lines = ["  ".join(v.ljust(w) if i < (2 if by else 1) else v.rjust(w)
                       for i, (v, w) in enumerate(zip(r, widths))) for r in out]
    lines.insert(1, "-" * len(lines[0]))
    label = "all time" if t0 == 0 else "since " + datetime.fromtimestamp(t0).strftime("%Y-%m-%d %H:%M")
    spans = [(max(r["start"], t0), r["end"], r["kind"]) for r in rows]
    you = _union([(a, b) for a, b, k in spans if k in HUMAN_KINDS])
    agents = _union([(a, b) for a, b, k in spans if k in AGENT_KINDS])
    system = _union([(a, b) for a, b, k in spans if k in SYSTEM_KINDS])
    all_in = Counter()
    for c in inputs.values():
        all_in.update(c)
    foot = [f"\nTotal, each minute counted once even when several apps were busy at the same time:",
            f"  you {dur(you)}   agents {dur(agents)}   system {dur(system)}"]
    if all_in:
        foot.append(f"  your input in the apps: {input_text(all_in)}")
    return f"overwatch ({label})\n" + "\n".join(lines) + "\n".join(foot)


def _n(d: dict) -> int:
    try:
        return max(1, int(d.get("n") or 1))
    except (TypeError, ValueError):
        return 1


UI_TYPES = ("click", "drag", "change", "typed", "submit")
UI_VERB = {"click": "click", "drag": "drag", "change": "set", "typed": "type in", "submit": "submit"}


def ui(since: str | None = "30d", app: str | None = None, machine: str | None = None,
       agents: bool = False, limit: int = 40) -> str:
    """Which controls get used, most first: what you actually use in each app."""
    t0 = parse_since(since)
    con = store.connect()
    w, wargs = _where(t0, app, machine)
    kinds = ("agent_use",) if agents else ("use",)
    agg: dict = defaultdict(lambda: {"n": 0, "pages": set(), "last": 0.0, "values": Counter()})
    q = ("SELECT app, ts, type, detail FROM events" + w + " AND kind IN (" + ",".join("?" * len(kinds))
         + ") AND type IN (" + ",".join("?" * len(UI_TYPES)) + ")")
    for e in con.execute(q, [*wargs, *kinds, *UI_TYPES]):
        d = json.loads(e["detail"]) if e["detail"] else {}
        name = d.get("field") if e["type"] == "change" else (d.get("label") or d.get("href") or d.get("form")
                                                             or d.get("el"))
        a = agg[(e["app"], UI_VERB[e["type"]], name or "?")]
        a["n"] += _n(d)
        a["pages"].add(d.get("page") or "")
        a["last"] = max(a["last"], e["ts"])
        if e["type"] == "change" and d.get("value") not in (None, "[hidden]"):
            a["values"][d["value"]] += 1
    con.close()
    if not agg:
        return "No UI use recorded in that window."
    who = "agents" if agents else "you"
    rows = [["app", "action", "control", "times", "last used", "pages", "common values"]]
    for (app_, verb, name), a in sorted(agg.items(), key=lambda x: (x[0][0], -x[1]["n"]))[:limit * 10]:
        rows.append([app_, verb, name[:40], str(a["n"]), datetime.fromtimestamp(a["last"]).strftime("%m-%d %H:%M"),
                     ", ".join(sorted(p for p in a["pages"] if p))[:30],
                     ", ".join(v for v, _ in a["values"].most_common(3))[:40]])
    label = "all time" if t0 == 0 else "since " + datetime.fromtimestamp(t0).strftime("%Y-%m-%d %H:%M")
    return f"UI used by {who} ({label})\n" + _table(rows, 3)


def _describe(events) -> list[str]:
    out: list[str] = []
    edits: Counter = Counter()
    clicks: Counter = Counter()
    changes: dict = {}
    pages: list[str] = []
    done: set = set()
    starts: list = []
    drags: Counter = Counter()
    edited_ui: Counter = Counter()
    for e in events:
        d = json.loads(e["detail"]) if e["detail"] else {}
        t = e["type"]
        hhmm = datetime.fromtimestamp(e["ts"]).strftime("%H:%M")
        if t == "prompt":
            text = (d.get("text") or "").replace("\n", " ").strip()
            who = "[agy] " if e["source"] == "agy" else ""
            out.append(f"    {hhmm} {who}> {text[:160]}{'...' if len(text) > 160 else ''}" if text
                       else f"    {hhmm} {who}> (prompt)")
        elif t == "commit":
            out.append(f"    {hhmm} commit {d.get('hash', '')[:8]} {d.get('subject', '')}"
                       f"  ({d.get('n_files', 0)} files, +{d.get('insertions', 0)}/-{d.get('deletions', 0)})")
        elif t == "request":
            who = "" if d.get("actor", "human") == "human" else f"  [{d['actor']}]"
            out.append(f"    {hhmm} {d.get('method')} {d.get('path')} -> {d.get('status')}{who}")
        elif t == "job":
            done.add(d.get("job"))
            status = "ok" if d.get("status") == "ok" else f"FAILED {d.get('error', '')}"
            out.append(f"    {hhmm} job {d.get('name')}  (started by {d.get('trigger', '?')})"
                       f"  {dur(d.get('seconds') or 0)}  {status}")
        elif t == "job_start":
            starts.append((hhmm, d))
        elif t == "edit":
            edits[d.get("file", "?")] += 1
        elif t == "click":
            clicks[d.get("label") or d.get("href") or d.get("el", "?")] += _n(d)
        elif t == "drag":
            drags[d.get("label") or d.get("el", "?")] += _n(d)
        elif t == "typed":
            edited_ui[d.get("label") or d.get("el", "?")] += _n(d)
        elif t == "change":
            changes[d.get("field") or "?"] = d.get("value")
        elif t == "submit":
            clicks["submit " + (d.get("form") or "form")] += 1
        elif t == "page":
            p = d.get("page") or ""
            if p not in pages:
                pages.append(p)
    for hhmm, d in starts:
        if d.get("job") not in done:
            out.append(f"    {hhmm} job {d.get('name')}  (started by {d.get('trigger', '?')})  still running, or crashed")
    if pages:
        out.append("    pages: " + ", ".join(pages[:8]) + (" ..." if len(pages) > 8 else ""))
    if clicks:
        out.append("    clicked: " + ", ".join(f"{k} x{v}" if v > 1 else k for k, v in clicks.most_common(12)))
    if drags:
        out.append("    dragged: " + ", ".join(f"{k} x{v}" if v > 1 else k for k, v in drags.most_common(12)))
    if edited_ui:
        out.append("    typed in: " + ", ".join(f"{k} x{v}" if v > 1 else k for k, v in edited_ui.most_common(8)))
    if changes:
        out.append("    changed: " + ", ".join(f"{k}={v}" for k, v in list(changes.items())[:12]))
    if edits:
        out.append(f"    edited {len(edits)} file(s): " + ", ".join(f for f, _ in edits.most_common(10))
                   + (" ..." if len(edits) > 10 else ""))
    return out


def log(app: str | None = None, since: str | None = "7d", machine: str | None = None) -> str:
    t0 = parse_since(since)
    con = store.connect()
    rows = _spans(con, t0, app, machine)
    by_span = defaultdict(list)
    loose = []
    q = "SELECT * FROM events WHERE ts >= ?" + (" AND app = ?" if app else "") + (" AND machine = ?" if machine else "")
    for e in con.execute(q + " ORDER BY ts", [t0] + ([app] if app else []) + ([machine] if machine else [])):
        (by_span[e["span_id"]] if e["span_id"] else loose).append(e)
    span_input: dict = defaultdict(Counter)
    w, wargs = _where(t0, app, machine)
    for r in con.execute("SELECT * FROM activity" + w + " AND span_id IS NOT NULL", wargs):
        for f in store.INPUT_FIELDS:
            span_input[r["span_id"]][f] += r[f]
    span_tokens: dict = defaultdict(lambda: defaultdict(Counter))
    w, wargs = _where(t0, app, machine)
    for t in con.execute("SELECT span_id, tool, model, input + cache_read + cache_write AS i, output AS o,"
                         " 1 AS calls FROM tokens" + w + " AND span_id IS NOT NULL", wargs):
        c = span_tokens[t["span_id"]][(t["tool"], t["model"])]
        c["in"] += t["i"]
        c["out"] += t["o"]
        c["calls"] += 1
    con.close()
    items = [(r["start"], "span", r) for r in rows] + [(e["ts"], "event", e) for e in loose]
    items.sort(key=lambda x: x[0])
    out, day = [], None
    for ts, what, r in items:
        d = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %a")
        if d != day:
            out.append(f"\n{d}")
            day = d
        if what == "span":
            a = datetime.fromtimestamp(r["start"]).strftime("%H:%M")
            b = datetime.fromtimestamp(r["end"]).strftime("%H:%M")
            who = f" [{r['machine']}]" if machine is None and r["machine"] != store.MACHINE else ""
            out.append(f"  {a}-{b}  {label(r['kind']):<17} {dur(r['end'] - r['start']):>7}  "
                       f"{'' if app else r['app']}{who}")
            if span_input.get(r["id"]):
                out.append("    input: " + input_text(span_input[r["id"]]))
            out += _describe(by_span.get(r["id"], []))
            for (tool_, model), c in sorted(span_tokens.get(r["id"], {}).items(), key=lambda x: -x[1]["in"]):
                out.append(f"    tokens: {tool_} {model or '?'}: {tok(c['in'])} in / {tok(c['out'])} out"
                           f" ({c['calls']} calls)")
        else:
            out.append(f"  {datetime.fromtimestamp(ts).strftime('%H:%M')}  (outside a session) {r['app']} {r['type']}")
            out += _describe([r])
    return "\n".join(out).strip() or "Nothing recorded in that window."


def export(since: str | None = "all"):
    t0 = parse_since(since)
    con = store.connect()
    for r in con.execute("SELECT * FROM spans WHERE end >= ? ORDER BY start", (t0,)):
        yield json.dumps({"table": "spans", **dict(r)})
    for r in con.execute("SELECT * FROM events WHERE ts >= ? ORDER BY ts", (t0,)):
        d = dict(r)
        d["detail"] = json.loads(d["detail"]) if d["detail"] else None
        yield json.dumps({"table": "events", **d}, ensure_ascii=False)
    con.close()


def tokens(since: str | None = "30d", app: str | None = None, by: str | None = None,
           machine: str | None = None) -> str:
    t0 = parse_since(since)
    con = store.connect()
    w, wargs = _where(t0, app, machine)
    agg: dict = defaultdict(Counter)
    sessions: dict = defaultdict(set)
    for t in con.execute("SELECT * FROM tokens" + w, wargs):
        key = (t["app"], t["tool"], t["model"] or "?", _bucket(t["ts"], by) if by else "")
        a = agg[key]
        a["calls"] += 1
        for f in ("input", "cache_read", "cache_write", "output", "thinking"):
            a[f] += t[f]
        sessions[key].add(t["session"])
    con.close()
    if not agg:
        return "No token usage recorded in that window."
    head = ["app", "tool", "model"] + (["period"] if by else []) + [
        "sessions", "calls", "input", "cache read", "cache write", "output", "(thinking)"]
    rows = [head]
    total = Counter()
    for key in sorted(agg, key=lambda k: (k[0], k[3], -agg[k]["input"] - agg[k]["cache_read"])):
        a = agg[key]
        total.update(a)
        rows.append([key[0], key[1], key[2]] + ([key[3]] if by else []) + [
            str(len(sessions[key])), str(a["calls"]), tok(a["input"]), tok(a["cache_read"]),
            tok(a["cache_write"]), tok(a["output"]), tok(a["thinking"])])
    rows.append(["total", "", ""] + ([""] if by else []) + [
        "", str(total["calls"]), tok(total["input"]), tok(total["cache_read"]),
        tok(total["cache_write"]), tok(total["output"]), tok(total["thinking"])])
    label = "all time" if t0 == 0 else "since " + datetime.fromtimestamp(t0).strftime("%Y-%m-%d %H:%M")
    return f"token usage ({label})\n" + _table(rows, 4 if by else 3)
