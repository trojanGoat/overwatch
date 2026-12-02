"""Human vs agent vs system: request classification, automated browsers, idle-open, jobs."""
import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["OVERWATCH_NO_AUTO_BACKUP"] = "1"
# Never the real database, even in a test that forgets to set its own.
SAFE_DB = os.environ["OVERWATCH_DB"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-db-"), "ow.db")
# Never the user's real config.toml either.
os.environ["OVERWATCH_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-cfg-"), "config.toml")
os.environ["OVERWATCH_BACKUP_DIR"] = tempfile.mkdtemp(prefix="ow-test-backup-")
os.environ["OVERWATCH_REQUIRE_MOUNT"] = ""

from overwatch import config, jobs, report, store, web  # noqa: E402

CLEAN_ENV = {k: "" for k in jobs.AGENT_ENV + ("OVERWATCH_ACTOR",)}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["OVERWATCH_DB"] = str(Path(self.tmp.name) / "ow.db")
        config._find.cache_clear()
        web._AUTOMATED.clear()
        web._SYSTEM_SEEN.clear()
        web._TABS.clear()
        self.env = mock.patch.dict(os.environ, CLEAN_ENV)   # this test process runs under Claude Code
        self.env.start()

    def tearDown(self):
        self.env.stop()
        os.environ["OVERWATCH_DB"] = SAFE_DB
        self.tmp.cleanup()

    def q(self, sql):
        con = store.connect()
        rows = [dict(r) for r in con.execute(sql)]
        con.close()
        return rows

    def jobs_logged(self):
        return [json.loads(e["detail"]) for e in self.q("SELECT detail FROM events WHERE type='job' ORDER BY id")]


class ServerTests(Base):
    def setUp(self):
        super().setUp()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                with jobs.job("render pack"):
                    pass
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        web.patch_handler(Handler, app="studio")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def post(self, path, body=b"{}", **headers):
        req = urllib.request.Request(self.base + path, body, method="POST",
                                     headers={"User-Agent": "test-browser", **headers})
        return urllib.request.urlopen(req).status

    def test_who_started_the_job(self):
        self.post("/api/render", **{"Sec-Fetch-Site": "same-origin"})      # you, in the browser
        self.post("/api/render", **{"X-Overwatch-Actor": "agent"})         # an agent calling the API
        self.post("/api/render")                                            # a daemon / script
        self.post("/api/render")                                            # again: request not re-logged
        self.assertEqual([j["trigger"] for j in self.jobs_logged()], ["human", "agent", "system", "system"])
        reqs = self.q("SELECT kind, detail FROM events WHERE type='request' ORDER BY id")
        self.assertEqual([(r["kind"], json.loads(r["detail"])["actor"]) for r in reqs],
                         [("use", "human"), ("agent_use", "agent"), ("system", "system")])
        kinds = {s["kind"] for s in self.q("SELECT kind FROM spans")}
        self.assertEqual(kinds, {"use", "agent_use", "system"})

    def test_automated_browser_is_an_agent(self):
        self.post("/__overwatch/beat", json.dumps({"active": True, "webdriver": True, "actions": [
            {"type": "click", "label": "Render"}]}).encode())
        self.post("/api/render", **{"Sec-Fetch-Site": "same-origin"})   # same browser: an agent too
        self.assertEqual({s["kind"] for s in self.q("SELECT kind FROM spans")}, {"agent_use", "system"})
        self.assertEqual(self.jobs_logged()[0]["trigger"], "agent")
        self.assertEqual({e["kind"] for e in self.q("SELECT kind FROM events WHERE type IN ('click','request')")},
                         {"agent_use"})

    def test_tabs_opened_by_an_agent_browser_tool(self):
        beat = lambda tab: self.post("/__overwatch/beat", json.dumps({"active": True, "tab": tab}).encode())  # noqa: E731
        beat("mine")                                          # your tab, open before the agent starts
        from overwatch import hooks
        import io
        hooks.claude(io.StringIO(json.dumps({"hook_event_name": "PreToolUse", "cwd": self.tmp.name,
                                             "tool_name": "mcp__playwright__browser_navigate"})))
        beat("bot")                                           # new tab right after: the agent's
        beat("mine")                                          # yours stays yours
        beat("bot")
        kinds = self.q("SELECT kind, beats FROM spans ORDER BY kind")
        self.assertEqual([(k["kind"], k["beats"]) for k in kinds], [("agent_use", 2), ("use", 2)])

    def test_remote_devices_are_never_agent_tabs(self):
        con = store.connect()
        store.kv_set(con, "agent_browser:last", repr(__import__("time").time()))
        con.close()
        self.assertFalse(web._local("198.51.100.77"))
        with store.Tx() as con:
            self.assertEqual(web._tab_actor(con, {"tab": "phone"}, "198.51.100.77", __import__("time").time()), "human")
            self.assertEqual(web._tab_actor(con, {"tab": "local"}, "127.0.0.1", __import__("time").time()), "agent")

    def test_jobs_use_the_servers_app_name(self):
        self.post("/api/render", **{"Sec-Fetch-Site": "same-origin"})
        self.assertEqual({e["app"] for e in self.q("SELECT app FROM events")}, {"studio"})

    def test_snippet_revalidates_instead_of_caching(self):
        r = urllib.request.urlopen(self.base + "/__overwatch/ow.js")
        tag = r.headers["ETag"]
        self.assertEqual(r.headers["Cache-Control"], "no-cache")
        req = urllib.request.Request(self.base + "/__overwatch/ow.js", headers={"If-None-Match": tag})
        with self.assertRaises(urllib.error.HTTPError) as cm:   # urllib reports 304 as an error
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 304)

    def test_input_counts_never_keys(self):
        self.post("/__overwatch/beat", json.dumps({"active": True, "tab": "t", "input": {
            "keys": 42, "clicks": 7, "move_s": 30, "scrolls": 3, "midi": 9, "weird": 2, "bad": "x"}}).encode())
        row = self.q("SELECT * FROM activity")[0]
        self.assertEqual({k: row[k] for k in store.INPUT_FIELDS},
                         {"keys": 42, "clicks": 7, "touches": 0, "move_s": 30, "scrolls": 3, "pads": 0,
                          "midi": 9, "other": 2})
        self.assertEqual(row["kind"], "use")
        self.assertIn("42 keys", report.log("studio", "1d"))

    def test_ui_controls_used(self):
        acts = [{"type": "drag", "el": "div", "label": "Cutoff", "ms": 900, "n": 3, "page": "/"},
                {"type": "click", "el": "div", "label": "Preset card", "n": 2, "page": "/"},
                {"type": "click", "el": "div", "label": "Preset card", "page": "/browse"},
                {"type": "change", "el": "select", "field": "wave", "value": "saw", "page": "/"},
                {"type": "typed", "el": "div", "label": "notes", "page": "/"},
                {"type": "bogus", "label": "x"}]
        self.post("/__overwatch/beat", json.dumps({"active": True, "tab": "t", "actions": acts}).encode())
        out = report.ui("1d")
        self.assertRegex(out, r"drag\s+Cutoff\s+3")
        self.assertRegex(out, r"click\s+Preset card\s+3")
        self.assertRegex(out, r"set\s+wave\s+1 .*saw")
        self.assertRegex(out, r"type in\s+notes\s+1")
        self.assertNotIn("bogus", out)
        self.assertIn("dragged: Cutoff x3", report.log("studio", "1d"))
        self.assertEqual(report.ui("1d", agents=True), "No UI use recorded in that window.")

    def test_open_but_idle_is_not_your_time(self):
        self.post("/__overwatch/beat", json.dumps({"active": False, "open": True}).encode())
        self.assertEqual([s["kind"] for s in self.q("SELECT kind FROM spans")], ["open"])


class JobTests(Base):
    def setUp(self):
        super().setUp()
        self.repo = Path(self.tmp.name) / "app"
        self.repo.mkdir()
        (self.repo / ".overwatch.toml").write_text('app = "packer"\n')
        self.old = os.getcwd()
        os.chdir(self.repo)

    def tearDown(self):
        os.chdir(self.old)
        super().tearDown()

    def test_context_decorator_async_errors(self):
        with jobs.job("nightly sync", detail={"n": 3}):
            pass

        @jobs.job("thumbnail")
        def thumb(x):
            return x * 2
        self.assertEqual(thumb(21), 42)

        @jobs.job("fetch prices")
        async def fetch():
            return "ok"
        self.assertEqual(asyncio.run(fetch()), "ok")

        with self.assertRaises(ZeroDivisionError):          # the job's own error is re-raised
            with jobs.job("broken"):
                1 / 0
        logged = self.jobs_logged()
        self.assertEqual([(j["name"], j["status"], j["trigger"]) for j in logged],
                         [("nightly sync", "ok", "system"), ("thumbnail", "ok", "system"),
                          ("fetch prices", "ok", "system"), ("broken", "error", "system")])
        self.assertIn("ZeroDivisionError", logged[3]["error"])
        self.assertEqual(logged[0]["detail"], {"n": "3"})
        self.assertEqual({e["app"] for e in self.q("SELECT app FROM events")}, {"packer"})
        self.assertEqual(len(self.q("SELECT * FROM spans WHERE kind='system'")), 1)   # back to back: one span

    def test_agent_process_and_worker_threads(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):    # a script Claude Code ran
            with jobs.job("render from cli"):
                pass
        token = jobs.set_actor("human")                           # a request handler...
        who = jobs.current_actor()
        jobs.reset_actor(token)
        t = threading.Thread(target=lambda: jobs.job("queued render", trigger=who).__enter__().__exit__(None, None, None))
        t.start()
        t.join()
        self.assertEqual([j["trigger"] for j in self.jobs_logged()], ["agent", "human"])

    def test_crashed_job_and_report(self):
        j = jobs.job("long render")
        j.__enter__()                                    # never finishes: process died
        with jobs.job("short render"):
            pass
        text = report.log("packer", "1d")
        self.assertIn("system: jobs", text)
        self.assertIn("job short render  (started by system)", text)
        self.assertIn("job long render  (started by system)  still running, or crashed", text)
        self.assertIn("system:jobs", report.summary("1d"))

    def test_hardware_input_via_server(self):
        from overwatch import activity
        with mock.patch.object(activity, "FLUSH_EVERY", 3600), \
             mock.patch.object(activity, "_last_flush", __import__("time").time()):
            for _ in range(250):                 # e.g. every MIDI message from the synth
                activity.note("midi")
            activity.note("pads", 3)
            self.assertEqual(self.q("SELECT * FROM activity"), [])   # buffered, not 250 writes
            activity.flush()
        rows = self.q("SELECT app, kind, source, midi, pads FROM activity")
        self.assertEqual(rows, [{"app": "packer", "kind": "use", "source": "device", "midi": 250, "pads": 3}])
        self.assertEqual([s["kind"] for s in self.q("SELECT kind FROM spans")], ["use"])  # playing = using

    def test_unknown_kinds_from_newer_machines(self):
        con = store.connect()
        con.execute("INSERT INTO spans(machine, app, kind, start, end) VALUES('x','packer','robot',1,2)")
        con.close()
        self.assertIn("robot", report.log("packer", "all"))


if __name__ == "__main__":
    unittest.main()
