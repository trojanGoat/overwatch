"""A full simulated workday across three apps, through the real entry points.

Simulated on a fake clock: browser beats through the three server adapters
(http.server over real HTTP, ASGI and WSGI in-process), Claude Code and
Antigravity hook payloads, jobs, hardware MIDI via activity.note, token
collection, the reports, and a backup round trip to a second machine.

Run with OVERWATCH_TEST_SHOW=1 to print the resulting report and log.
"""
import asyncio
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
os.environ["OVERWATCH_NO_AUTO_BACKUP"] = "1"
# Never the real database, even in a test that forgets to set its own.
SAFE_DB = os.environ["OVERWATCH_DB"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-db-"), "ow.db")
# Never the user's real config.toml either.
os.environ["OVERWATCH_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-cfg-"), "config.toml")
os.environ["OVERWATCH_BACKUP_DIR"] = tempfile.mkdtemp(prefix="ow-test-backup-")
os.environ["OVERWATCH_REQUIRE_MOUNT"] = ""

from overwatch import activity, backup, config, hooks, jobs, report, store, tokens, web  # noqa: E402
from test_agents import agy_call  # noqa: E402

MIN = 60.0
CLEAN_ENV = {k: "" for k in jobs.AGENT_ENV + ("OVERWATCH_ACTOR", "CLAUDE_CODE_SESSION_ATTENDED",
                                                "CLAUDE_CODE_ENTRYPOINT")}
YOU_UA = "Mozilla/5.0 (X11; Linux x86_64) Chrome/140 (you)"
BOT_UA = "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/140 (agent)"


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Workday(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        os.environ["OVERWATCH_DB"] = str(self.d / "host-a.db")
        config._find.cache_clear()
        for cache in (web._AUTOMATED, web._SYSTEM_SEEN, web._TABS):
            cache.clear()
        self.patches = [mock.patch.dict(os.environ, CLEAN_ENV),
                        mock.patch.object(activity, "FLUSH_EVERY", 0),
                        mock.patch.object(store, "MACHINE", "host-a"),
                        mock.patch.object(Path, "home", return_value=self.d / "home")]
        for p in self.patches:
            p.start()
        self.day = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0).timestamp() - 86400
        self.clock = Clock(self.day)
        self.time_patch = mock.patch("time.time", self.clock)
        self.time_patch.start()

        self.repos = {}
        for app in ("synth", "social", "dashboard"):
            r = self.d / app
            r.mkdir()
            (r / ".overwatch.toml").write_text(f'app = "{app}"\n')
            self.repos[app] = r

        # synth: FastAPI-style ASGI app; POST /api/render runs a render job
        async def synth_app(scope, receive, send):
            if scope["method"] == "POST" and scope["path"] == "/api/render":
                with jobs.job("render pack"):
                    pass
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
        self.synth = web.OverwatchASGI(synth_app, name="synth")

        # social: stdlib http.server, over real HTTP
        class Social(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
        web.patch_handler(Social, app="social")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Social)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

        # dashboard: WSGI dashboard
        def dashboard_app(environ, start_response):
            start_response("200 OK", [])
            return [b"ok"]
        self.dashboard = web.OverwatchWSGI(dashboard_app, name="dashboard")

        self.transcripts = {}
        self.open_jobs = {}

    def tearDown(self):
        self.time_patch.stop()
        self.srv.shutdown()
        self.srv.server_close()
        for p in reversed(self.patches):
            p.stop()
        os.environ["OVERWATCH_DB"] = SAFE_DB
        self.tmp.cleanup()

    # ------------------------------------------------------------ actions

    def ui(self, app, tab, *, active=True, open_=False, inp=None, ua=YOU_UA, actions=()):
        body = json.dumps({"tab": tab, "active": active, "open": open_, "input": inp or {},
                          "actions": list(actions)}).encode()
        self.call(app, "POST", "/__overwatch/beat", body, ua=ua, browser=False)

    def call(self, app, method, path, body=b"{}", *, ua=YOU_UA, browser=True, headers=None):
        hdrs = {"user-agent": ua, **({"sec-fetch-site": "same-origin"} if browser else {}), **(headers or {})}
        if app == "synth":
            msgs = [{"type": "http.request", "body": body, "more_body": False}]

            async def receive():
                return msgs.pop(0) if msgs else {"type": "http.disconnect"}

            async def send(m):
                pass
            asyncio.run(self.synth({"type": "http", "method": method, "path": path, "query_string": b"",
                                   "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()],
                                   "client": ("127.0.0.1", 5000)}, receive, send))
        elif app == "social":
            req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}{path}", body, method=method,
                                         headers={k.title(): v for k, v in hdrs.items()})
            urllib.request.urlopen(req).read()
        else:
            env = {"PATH_INFO": path, "REQUEST_METHOD": method, "CONTENT_LENGTH": str(len(body)),
                   "wsgi.input": io.BytesIO(body), "REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": ua}
            if browser:
                env["HTTP_SEC_FETCH_SITE"] = "same-origin"
            for k, v in (headers or {}).items():
                env["HTTP_" + k.upper().replace("-", "_")] = v
            self.dashboard(env, lambda s, h, e=None: None)

    def claude(self, app, event, *, attended=True, session="s1", **kw):
        payload = {"hook_event_name": event, "cwd": str(self.repos[app]), "session_id": session, **kw}
        if event in ("Stop", "SubagentStop"):
            payload["transcript_path"] = str(self.transcripts[session])
        env = {"CLAUDE_CODE_SESSION_ATTENDED": "1" if attended else "0"}
        with mock.patch.dict(os.environ, env):
            hooks.claude(io.StringIO(json.dumps(payload)))

    def claude_call(self, session, rid, out):
        """The agent made a model call now: append it to that session's transcript."""
        path = self.transcripts.setdefault(session, self.d / f"{session}.jsonl")
        ts = datetime.fromtimestamp(self.clock.t, timezone.utc).isoformat().replace("+00:00", "Z")
        with path.open("a") as f:
            f.write(json.dumps({"type": "assistant", "requestId": rid, "timestamp": ts, "sessionId": session,
                                "message": {"model": "claude-opus-5-5", "usage": {
                                    "input_tokens": 3, "cache_read_input_tokens": 20000,
                                    "cache_creation_input_tokens": 500, "output_tokens": out}}}) + "\n")

    def agy(self, app, event, **kw):
        payload = {"hookEventName": event, "conversationId": "conv1", "cwd": str(self.repos[app]),
                   "transcriptPath": str(self.d / "home/.gemini/antigravity-cli/brain/conv1/t.jsonl"),
                   "lastUserInput": "make the carousel captions shorter", "modelName": "gemini-4-neon", **kw}
        with mock.patch.object(tokens, "agy_interactive", return_value=True):
            hooks.agy(io.StringIO(json.dumps(payload)))

    def agy_db(self, calls):
        d = self.d / "home/.gemini/antigravity-cli/conversations"
        d.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(d / "conv1.db")
        con.execute("CREATE TABLE IF NOT EXISTS gen_metadata (idx integer PRIMARY KEY, data blob, size integer)")
        for i, c in enumerate(calls):
            con.execute("INSERT OR REPLACE INTO gen_metadata VALUES (?,?,0)", (i, c))
        con.commit()
        con.close()

    def job_start(self, key, app, name, trigger):
        j = jobs.job(name, app=app, trigger=trigger)
        j.__enter__()
        self.open_jobs[key] = j

    def job_end(self, key):
        self.open_jobs.pop(key).__exit__(None, None, None)

    # -------------------------------------------------------------- the day

    def schedule(self):
        s = []  # (minute from 09:00, order, action)

        def at(m, fn, *a, **kw):
            s.append((m, len(s), lambda: fn(*a, **kw)))

        you_typing = {"keys": 12, "clicks": 3, "move_s": 14, "scrolls": 2}
        # 09:00-09:20 you play with synth, including the hardware synth (MIDI to the server)
        for i in range(41):
            at(i * 0.5, self.ui, "synth", "you-synth", inp=you_typing,
               actions=[{"type": "click", "label": "Preset"}] if i % 10 == 0 else [])
        for m in (5, 10, 15):
            at(m + 0.1, activity.note, "midi", 40, app="synth")
        # 09:20 you ask Claude for a change in synth; it works until 09:44
        at(20, self.claude, "synth", "UserPromptSubmit", prompt="Make the filter knob respond faster")
        for i, m in enumerate(range(21, 44, 2)):
            at(m, self.claude_call, "s1", f"c{i}", 400)
            at(m + 0.2, self.claude, "synth", "PostToolUse", tool_name="Edit" if i % 2 else "Bash",
               tool_input={"file_path": str(self.repos["synth"] / "synth_ctl/knobs.py")})
        at(44, self.claude, "synth", "Stop")
        # 09:22-09:40 meanwhile you work in social; one click starts a 5-minute job
        for i in range(37):
            at(22 + i * 0.5, self.ui, "social", "you-social", inp={"keys": 6, "clicks": 2, "move_s": 10})
        at(25, self.call, "social", "POST", "/api/carousel/polish")
        at(25.05, self.job_start, "polish", "social", "polish carousel", "human")
        at(30, self.job_end, "polish")
        # 09:30 you ask Antigravity for a change in social; it works until 09:50
        at(30, self.agy, "social", "SessionStart")
        at(30.1, self.agy, "social", "PreInvocation", invocationNum=0)
        for m in range(32, 50, 2):
            at(m, self.agy, "social", "PreInvocation", invocationNum=1)
            at(m + 0.5, self.agy, "social", "PostToolUse", toolCall={"name": "replace_file_content", "args": {
                "TargetFile": str(self.repos["social"] / "autoposter/captions.py")}})
        at(49.9, self.agy_db, [agy_call("g1", "gemini-4-neon", 30000, 900, cache=60000, thinking=300),
                               agy_call("g2", "gemini-4-neon", 2000, 400, cache=90000)])
        at(50, self.agy, "social", "Stop", terminationReason="NO_TOOL_CALL")
        # 09:44-09:55 back in synth to test the change; your click starts a 2-minute render
        for i in range(23):
            at(44 + i * 0.5, self.ui, "synth", "you-synth", inp=you_typing)
        at(47, self.job_start, "render1", "synth", "render pack", "human")
        at(49, self.job_end, "render1")
        # 09:50 you ask Claude to check it in the browser: it opens its own tab and renders too
        at(50, self.claude, "synth", "UserPromptSubmit", prompt="Open the UI and check the knob works")
        at(50.2, self.claude, "synth", "PreToolUse", tool_name="mcp__playwright__browser_navigate")
        for i in range(10):
            at(50.3 + i * 0.5, self.ui, "synth", "bot-synth", ua=BOT_UA, inp={"clicks": 1})
        at(52, self.call, "synth", "POST", "/api/render", ua=BOT_UA)
        at(55.5, self.claude_call, "s1", "c99", 200)
        at(56, self.claude, "synth", "Stop")
        # 10:00-12:00 you're away. The dashboard dashboard sits open; jobs and a cron audit run
        for m in range(60, 180, 5):
            at(m, self.ui, "dashboard", "you-dashboard", active=False, open_=True)
        for m in (60, 75, 90, 105, 120, 135, 150, 165):
            at(m, self.job_start, f"fetch{m}", "dashboard", "fetch prices", None)
            at(m + 2, self.job_end, f"fetch{m}")
        at(90, self.claude, "dashboard", "UserPromptSubmit", attended=False, session="cron", prompt="nightly audit")
        for m in range(91, 100):
            at(m, self.claude, "dashboard", "PostToolUse", attended=False, session="cron", tool_name="Bash")
        at(99.5, self.claude_call, "cron", "k1", 1500)
        at(100, self.claude, "dashboard", "Stop", attended=False, session="cron")
        # 12:00-12:15 you read the dashboard dashboard (data-idle=10: input only now and then)
        for i in range(31):
            at(180 + i * 0.5, self.ui, "dashboard", "you-dashboard", inp={"scrolls": 1} if i % 6 == 0 else {})
        # 12:15 rinse and repeat: one prompt, the agent does most of the work for 40 min,
        # you check in on social, then one follow-up prompt
        at(195, self.claude, "synth", "UserPromptSubmit", prompt="Add a preset browser with search")
        for i, m in enumerate(range(196, 236, 3)):
            at(m, self.claude_call, "s1", f"d{i}", 600)
            at(m + 0.2, self.claude, "synth", "PostToolUse", tool_name="Write",
               tool_input={"file_path": str(self.repos["synth"] / f"web/presets_{i % 3}.js")})
        for i in range(21):
            at(200 + i * 0.5, self.ui, "social", "you-social", inp={"keys": 4, "clicks": 1, "move_s": 8})
        at(236, self.claude, "synth", "UserPromptSubmit", prompt="Looks good, also sort by date")
        for m in (237, 239, 241):
            at(m, self.claude, "synth", "PostToolUse", tool_name="Edit",
               tool_input={"file_path": str(self.repos["synth"] / "web/presets_0.js")})
        at(242.5, self.claude_call, "s1", "e1", 300)
        at(243, self.claude, "synth", "Stop")
        return sorted(s, key=lambda x: (x[0], x[1]))

    def run_day(self):
        for minute, _, action in self.schedule():
            self.clock.t = self.day + minute * MIN
            action()
        self.clock.t = self.day + 300 * MIN

    # -------------------------------------------------------------- checks

    def totals(self):
        con = store.connect()
        out = {}
        for r in con.execute("SELECT app, kind, sum(end - start) AS s, count(*) AS n FROM spans GROUP BY app, kind"):
            out[(r["app"], r["kind"])] = (r["s"] / MIN, r["n"])
        con.close()
        return out

    def assertMinutes(self, got, lo, hi, what):
        self.assertTrue(lo <= got <= hi, f"{what}: {got:.1f} min, expected {lo}-{hi}")

    def test_workday(self):
        self.run_day()
        t = self.totals()
        m = lambda app, kind: t.get((app, kind), (0, 0))[0]  # noqa: E731

        # --- you, using the apps
        self.assertMinutes(m("synth", "use"), 30, 33, "synth: you using (20 min + 11 min)")
        self.assertMinutes(m("social", "use"), 27, 30, "social: you using (18 + 10 min)")
        self.assertMinutes(m("dashboard", "use"), 15, 16.5, "dashboard: you reading the dashboard")
        # --- you, servicing (attended agent sessions; idle gaps < 15 min are bridged)
        con = store.connect()
        sess = [(r["start"] - self.day) / MIN for r in con.execute(
            "SELECT start FROM spans WHERE app='synth' AND kind='dev' ORDER BY start")]
        lens = [(r["end"] - r["start"]) / MIN for r in con.execute(
            "SELECT start, end FROM spans WHERE app='synth' AND kind='dev' ORDER BY start")]
        con.close()
        self.assertEqual([round(x) for x in sess], [20, 195])
        self.assertMinutes(lens[0], 37, 39, "synth: 09:20-09:56 session (+2 min credit)")
        # 12:15 prompt; the agent's solo work counts until 12:45 (30 min after your prompt),
        # your 12:56 follow-up is within the 15-min gap, so it's one session to 13:05
        self.assertMinutes(lens[1], 49, 51, "synth: 12:15-13:05 session")
        self.assertMinutes(m("social", "dev"), 20, 23, "social: Antigravity 09:30-09:50")
        # rinse-and-repeat: the agent's tool work stops counting 30 min after your prompt
        synth_dev_spans = t[("synth", "dev")][1]
        self.assertEqual(synth_dev_spans, 2)
        # --- agents
        self.assertMinutes(m("synth", "agent_use"), 4.5, 6, "synth: Claude driving the UI")
        self.assertMinutes(m("dashboard", "agent"), 10, 11.5, "dashboard: cron claude -p")
        self.assertEqual(m("dashboard", "dev"), 0)
        # --- system
        self.assertMinutes(m("synth", "system"), 2, 4, "synth: two renders")
        self.assertMinutes(m("social", "system"), 4.9, 5.1, "social: polish job")
        self.assertMinutes(m("dashboard", "system"), 15.9, 16.1, "dashboard: 8 price fetches x 2 min")
        # --- open but idle is not your time
        self.assertGreater(m("dashboard", "open"), 100)

        con = store.connect()
        jobs_by = {}
        for e in con.execute("SELECT app, detail FROM events WHERE type='job'"):
            d = json.loads(e["detail"])
            jobs_by.setdefault((e["app"], d["trigger"]), []).append(d["name"])
        self.assertEqual(jobs_by[("synth", "human")], ["render pack"])
        self.assertEqual(jobs_by[("synth", "agent")], ["render pack"])
        self.assertEqual(jobs_by[("social", "human")], ["polish carousel"])
        self.assertEqual(len(jobs_by[("dashboard", "system")]), 8)

        prompts = [(e["app"], e["source"], e["kind"]) for e in con.execute(
            "SELECT app, source, kind FROM events WHERE type='prompt' ORDER BY ts")]
        self.assertEqual(prompts, [("synth", "claude", "dev"), ("social", "agy", "dev"), ("synth", "claude", "dev"),
                                   ("dashboard", "claude", "agent"), ("synth", "claude", "dev"), ("synth", "claude", "dev")])
        edits = {r["app"]: r["n"] for r in con.execute(
            "SELECT app, count(DISTINCT json_extract(detail, '$.file')) n FROM events WHERE type='edit' GROUP BY app")}
        self.assertEqual(edits, {"synth": 4, "social": 1})

        inp = {r["app"]: dict(r) for r in con.execute(
            "SELECT app, sum(keys) keys, sum(clicks) clicks, sum(midi) midi, sum(scrolls) scrolls"
            " FROM activity WHERE kind='use' GROUP BY app")}
        self.assertEqual((inp["synth"]["keys"], inp["synth"]["midi"]), (12 * 64, 120))
        self.assertEqual(inp["social"]["keys"], 6 * 37 + 4 * 21)
        self.assertEqual(inp["dashboard"]["scrolls"], 6)
        bot = con.execute("SELECT sum(clicks) FROM activity WHERE kind='agent_use'").fetchone()[0]
        self.assertEqual(bot, 10)   # the agent's clicks are not your input

        tok = {(r["app"], r["tool"], r["kind"]): (r["calls"], r["out"]) for r in con.execute(
            "SELECT app, tool, kind, count(*) calls, sum(output) out FROM tokens GROUP BY app, tool, kind")}
        self.assertEqual(tok, {("synth", "claude", "dev"): (12 + 1 + 14 + 1, 12 * 400 + 200 + 14 * 600 + 300),
                               ("social", "antigravity", "dev"): (2, 1300),
                               ("dashboard", "claude", "agent"): (1, 1500)})
        con.close()

        summary = report.summary("all")
        self.assertIn("Total, each minute counted once", summary)
        con = store.connect()
        human = [(r["start"], r["end"]) for r in con.execute("SELECT start, end FROM spans WHERE kind IN ('use','dev')")]
        con.close()
        per_app_sum = sum(b - a for a, b in human) / MIN
        union = report._union(human) / MIN
        self.assertLess(union, per_app_sum - 30)      # overlapping apps are not double counted
        self.assertMinutes(union, 100, 130, "your total time")

        log = report.log("synth", "all")
        for needle in ("Make the filter knob respond faster", "job render pack  (started by human)",
                       "job render pack  (started by agent)", "agents: operating", "MIDI",
                       "edited 1 file(s): synth_ctl/knobs.py", "edited 3 file(s)", "tokens: claude claude-opus-5-5"):
            self.assertIn(needle, log)

        # --- backup round trip: host-b sees the same day
        self.assertIn("written", backup.push())
        with mock.patch.object(store, "MACHINE", "host-b"), \
             mock.patch.dict(os.environ, {"OVERWATCH_DB": str(self.d / "host-b.db")}):
            backup.pull()
            self.assertEqual(self.totals(), t)
            self.assertEqual(report.summary("all", machine="host-a").split("\n")[3:],
                             summary.split("\n")[3:])

        if os.environ.get("OVERWATCH_TEST_SHOW"):
            print("\n" + summary + "\n\n" + report.log(None, "all") + "\n\n" + report.tokens("all"))


if __name__ == "__main__":
    unittest.main()
