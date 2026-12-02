import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# Never let tests touch the real backup folder or spawn background backups.
os.environ["OVERWATCH_NO_AUTO_BACKUP"] = "1"
# Never the real database, even in a test that forgets to set its own.
SAFE_DB = os.environ["OVERWATCH_DB"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-db-"), "ow.db")
# Never the user's real config.toml either.
os.environ["OVERWATCH_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-cfg-"), "config.toml")
os.environ["OVERWATCH_BACKUP_DIR"] = tempfile.mkdtemp(prefix="ow-test-backup-")
os.environ["OVERWATCH_REQUIRE_MOUNT"] = ""

from overwatch import config, hooks, report, store, web  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.environ["OVERWATCH_DB"] = str(self.dir / "ow.db")
        self.repo = self.dir / "myapp"
        self.repo.mkdir()
        (self.repo / ".overwatch.toml").write_text('app = "my-app"\n')
        config._find.cache_clear()

    def tearDown(self):
        os.environ["OVERWATCH_DB"] = SAFE_DB
        self.tmp.cleanup()

    def spans(self):
        con = store.connect()
        rows = [dict(r) for r in con.execute("SELECT * FROM spans ORDER BY start")]
        con.close()
        return rows

    def events(self):
        con = store.connect()
        rows = [dict(r) for r in con.execute("SELECT * FROM events ORDER BY ts")]
        con.close()
        return rows


class SpanTests(Base):
    def test_beats_merge_and_split(self):
        with store.Tx() as con:
            store.beat(con, "a", "use", 1000, human=True)
            store.beat(con, "a", "use", 1030, human=True)
            store.beat(con, "a", "use", 1060, human=True)
            store.beat(con, "a", "use", 2000, human=True)  # long gap: new span
        s = self.spans()
        self.assertEqual(len(s), 2)
        self.assertEqual(s[0]["end"] - s[0]["start"], 90)

    def test_dev_tool_beats_need_a_human_nearby(self):
        with store.Tx() as con:
            self.assertIsNone(store.beat(con, "a", "dev", 1000))           # no prompt yet
            sid = store.beat(con, "a", "dev", 1000, human=True)            # prompt
            self.assertEqual(store.beat(con, "a", "dev", 1500), sid)       # tool activity
            t = 1500
            while t < 1000 + store.HUMAN_WINDOW:                           # keeps going...
                t += 600
                store.beat(con, "a", "dev", t)
            self.assertIsNone(store.beat(con, "a", "dev", 1000 + store.HUMAN_WINDOW + 700))
        s = self.spans()
        self.assertEqual(len(s), 1)
        self.assertLessEqual(s[0]["end"], 1000 + store.HUMAN_WINDOW + 600 + 120 + 1)


class StdlibServerTests(Base):
    def test_routes_beats_and_requests(self):
        class Handler(SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.send_response(201)
                self.send_header("Content-Length", "0")
                self.end_headers()

        old = os.getcwd()
        os.chdir(self.repo)
        try:
            web.patch_handler(Handler)
        finally:
            os.chdir(old)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            js = urllib.request.urlopen(base + "/__overwatch/ow.js").read()
            self.assertIn(b"__overwatch", js)
            body = json.dumps({"tab": "t1", "active": True, "actions": [
                {"type": "click", "label": "Render", "t": 0},
                {"type": "change", "field": "tempo", "value": "92"},
                {"type": "evil", "x": 1}]}).encode()
            r = urllib.request.urlopen(urllib.request.Request(base + "/__overwatch/beat", body, method="POST"))
            self.assertEqual(r.status, 204)
            # a browser-made change, and a script-made one (no Sec-Fetch-Site)
            urllib.request.urlopen(urllib.request.Request(
                base + "/api/save?x=1", b"{}", method="POST", headers={"Sec-Fetch-Site": "same-origin"}))
            urllib.request.urlopen(urllib.request.Request(base + "/api/save", b"{}", method="POST"))
        finally:
            srv.shutdown()
            srv.server_close()
        # Requests are logged after the response is sent, on the server's handler thread,
        # which shutdown() doesn't wait for: give it a moment.
        import time
        deadline = time.time() + 5
        while len(self.events()) < 4 and time.time() < deadline:
            time.sleep(0.02)
        ev = self.events()
        self.assertEqual([(e["type"], e["kind"]) for e in ev],
                         [("click", "use"), ("change", "use"), ("request", "use"), ("request", "system")])
        self.assertTrue(all(e["app"] == "my-app" for e in ev))
        req = json.loads(ev[2]["detail"])
        self.assertEqual((req["method"], req["path"], req["status"], req["query"], req["actor"]),  # query: names only
                         ("POST", "/api/save", 201, "x", "human"))
        self.assertEqual(json.loads(ev[3]["detail"])["actor"], "system")
        self.assertEqual(len(self.spans()), 1)

    def test_handler_errors_are_contained(self):
        class Handler(SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        web.patch_handler(Handler, app="x")
        os.environ["OVERWATCH_DB"] = "/proc/nope/ow.db"   # unwritable
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with mock.patch("sys.stderr", io.StringIO()):
                r = urllib.request.urlopen(urllib.request.Request(
                    f"http://127.0.0.1:{srv.server_port}/__overwatch/beat", b'{"active":true}', method="POST"))
            self.assertEqual(r.status, 204)
        finally:
            srv.shutdown()
            srv.server_close()


class AsgiWsgiTests(Base):
    def test_asgi(self):
        async def inner(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = web.OverwatchASGI(inner, name="asgi-app")

        async def call(method, path, body=b"", headers=()):
            sent = []
            msgs = [{"type": "http.request", "body": body, "more_body": False}]

            async def receive():
                return msgs.pop(0) if msgs else {"type": "http.disconnect"}

            async def send(m):
                sent.append(m)
            await mw({"type": "http", "method": method, "path": path, "query_string": b"",
                      "headers": list(headers), "client": ("1.2.3.4", 5)}, receive, send)
            return sent

        async def run():
            js = await call("GET", "/__overwatch/ow.js")
            self.assertEqual(js[0]["status"], 200)
            r = await call("POST", "/__overwatch/beat", json.dumps({"active": True, "actions": [
                {"type": "submit", "form": "f"}]}).encode())
            self.assertEqual(r[0]["status"], 204)
            await call("POST", "/api/x", headers=[(b"sec-fetch-site", b"same-origin")])
            await call("POST", "/api/y")
        asyncio.run(run())
        self.assertEqual([(e["type"], e["kind"]) for e in self.events()],
                         [("submit", "use"), ("request", "use"), ("request", "system")])

    def test_wsgi(self):
        def inner(environ, start_response):
            start_response("200 OK", [])
            return [b"ok"]
        mw = web.OverwatchWSGI(inner, name="wsgi-app")
        body = b'{"active": true}'
        out = mw({"PATH_INFO": "/__overwatch/beat", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(body)),
                  "wsgi.input": io.BytesIO(body)}, lambda s, h: None)
        self.assertEqual(out, [b""])
        mw({"PATH_INFO": "/save", "REQUEST_METHOD": "PUT", "HTTP_SEC_FETCH_SITE": "same-origin"}, lambda s, h: None)
        self.assertEqual([e["type"] for e in self.events()], ["request"])
        self.assertEqual(self.spans()[0]["app"], "wsgi-app")


class HookTests(Base):
    def run_claude(self, payload, attended="1"):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ATTENDED": attended}):
            hooks.claude(io.StringIO(json.dumps(payload)))

    def test_claude_session(self):
        cwd = str(self.repo)
        self.run_claude({"hook_event_name": "UserPromptSubmit", "cwd": cwd, "prompt": "add a tempo knob",
                         "session_id": "s1"})
        self.run_claude({"hook_event_name": "PostToolUse", "cwd": cwd, "tool_name": "Edit",
                         "tool_input": {"file_path": str(self.repo / "src" / "knob.py")}})
        self.run_claude({"hook_event_name": "PostToolUse", "cwd": cwd, "tool_name": "Bash", "tool_input": {}})
        self.run_claude({"hook_event_name": "Stop", "cwd": cwd})
        # untracked folders are ignored
        self.run_claude({"hook_event_name": "UserPromptSubmit", "cwd": str(self.dir), "prompt": "x"})
        # unattended runs are agent time
        self.run_claude({"hook_event_name": "UserPromptSubmit", "cwd": cwd, "prompt": "cron"}, attended="0")
        ev = self.events()
        self.assertEqual([(e["type"], e["kind"]) for e in ev],
                         [("prompt", "dev"), ("edit", "dev"), ("prompt", "agent")])
        self.assertEqual(json.loads(ev[1]["detail"])["file"], "src/knob.py")
        self.assertEqual(sorted(s["kind"] for s in self.spans()), ["agent", "dev"])
        text = report.log("my-app", "1d")
        self.assertIn("add a tempo knob", text)
        self.assertIn("src/knob.py", text)
        self.assertIn("servicing", report.summary("1d"))

    def test_git_commit_hook(self):
        from overwatch import cli
        g = lambda *a: subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True)  # noqa: E731
        g("init", "-q")
        g("config", "user.email", "t@t")
        g("config", "user.name", "T")
        print_ = cli.install_git_hook(self.repo)
        self.assertIn("created", print_)
        self.assertIn("already", cli.install_git_hook(self.repo))
        (self.repo / "a.txt").write_text("one\ntwo\n")
        g("add", ".")
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
        subprocess.run(["git", "commit", "-qm", "first thing"], cwd=self.repo, check=True, env=env)
        ev = self.events()
        self.assertEqual(len(ev), 1)
        d = json.loads(ev[0]["detail"])
        self.assertEqual((d["subject"], d["insertions"], d["by"]), ("first thing", 3, "git"))
        self.assertIn(".overwatch.toml", d["files"])


if __name__ == "__main__":
    unittest.main()
