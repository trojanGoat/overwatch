"""Node adapter (overwatch/node/index.mjs) through the Python bridge, against a real Node server."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["OVERWATCH_NO_AUTO_BACKUP"] = "1"
# Never the real database, even in a test that forgets to set its own.
SAFE_DB = os.environ["OVERWATCH_DB"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-db-"), "ow.db")
# Never the user's real config.toml either.
os.environ["OVERWATCH_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-cfg-"), "config.toml")
os.environ["OVERWATCH_BACKUP_DIR"] = tempfile.mkdtemp(prefix="ow-test-backup-")
os.environ["OVERWATCH_REQUIRE_MOUNT"] = ""

from overwatch import jobs, vendor  # noqa: E402

NODE = shutil.which("node")

SERVER = r"""
import http from 'node:http';
import { wrapHandler, job, note, currentActor } from './overwatch/node/index.mjs';
const handler = async (req, res) => {
  if (req.url === '/api/do') {
    const who = await job('do work', async () => { await new Promise(r => setTimeout(r, 50)); return currentActor(); },
                          { detail: { size: 3 } });
    res.writeHead(200); return res.end(who);
  }
  if (req.url === '/api/fail') {
    try { await job('break things', async () => { throw new Error('boom'); }); } catch {}
    res.writeHead(500); return res.end();
  }
  if (req.url === '/hw') { note('midi', 3); res.writeHead(200); return res.end(); }
  res.writeHead(200); res.end('page');
};
const srv = http.createServer(wrapHandler(handler)).listen(0, '127.0.0.1', () => {
  console.log(srv.address().port);
});
process.stdin.on('end', () => process.exit(0));
process.stdin.resume();
"""


@unittest.skipUnless(NODE, "node not installed")
class NodeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.app = d / "app"
        for rel in vendor.RUNTIME_FILES:
            (self.app / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.app / rel)
        (self.app / ".overwatch.toml").write_text('app = "node-app"\n')
        (self.app / "server.mjs").write_text(SERVER)
        self.db = d / "ow.db"
        self.env = {**os.environ, "OVERWATCH_DB": str(self.db), "OVERWATCH_PYTHON": sys.executable,
                    **{k: "" for k in jobs.AGENT_ENV + ("OVERWATCH_ACTOR",)}}
        self.proc = None

    def tearDown(self):
        if self.proc:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if f and not f.closed:
                    f.close()
        os.environ["OVERWATCH_DB"] = SAFE_DB
        self.tmp.cleanup()

    def start(self, **env):
        self.proc = subprocess.Popen([NODE, "server.mjs"], cwd=self.app, env={**self.env, **env},
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.base = f"http://127.0.0.1:{self.proc.stdout.readline().strip()}"

    def stop(self):
        self.proc.stdin.close()
        self.proc.wait(10)

    def req(self, path, method="GET", body=None, headers=None):
        r = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def q(self, sql):
        if not self.db.exists():
            return []
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql)]
        except sqlite3.OperationalError:
            return []
        finally:
            con.close()

    def wait_for(self, sql, n=1, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            rows = self.q(sql)
            if len(rows) >= n:
                return rows
            time.sleep(0.05)
        self.fail(f"timed out waiting for {n} rows: {sql}")

    def test_snippet_beats_requests_jobs_input(self):
        self.start()
        status, js, h = self.req("/__overwatch/ow.js")
        self.assertEqual(status, 200)
        self.assertIn(b"overwatch", js[:200])
        self.assertEqual(self.req("/__overwatch/ow.js", headers={"If-None-Match": h["ETag"]})[0], 304)

        beat = json.dumps({"active": True, "tab": "t1", "actions": [{"type": "click", "target": "Play"}]})
        self.assertEqual(self.req("/__overwatch/beat", "POST", beat.encode())[0], 204)
        self.wait_for("SELECT * FROM spans WHERE app='node-app' AND kind='use'")
        self.wait_for("SELECT * FROM events WHERE type='click'")

        browser = {"Sec-Fetch-Site": "same-origin"}
        self.assertEqual(self.req("/api/do", "POST", b"{}", browser)[1], b"human")
        self.assertEqual(self.req("/api/do", "POST", b"{}", {"X-Overwatch-Actor": "agent"})[1], b"agent")
        self.assertEqual(self.req("/api/fail", "POST", b"{}")[0], 500)

        done = self.wait_for("SELECT detail FROM events WHERE type='job' ORDER BY id", 3)
        d = [json.loads(r["detail"]) for r in done]
        self.assertEqual([(x["name"], x["trigger"], x["status"]) for x in d],
                         [("do work", "human", "ok"), ("do work", "agent", "ok"), ("break things", "system", "error")])
        self.assertEqual(d[0]["detail"], {"size": "3"})
        self.assertIn("boom", d[2]["error"])
        self.assertGreaterEqual(d[0]["seconds"], 0.0)
        self.assertEqual(len(self.q("SELECT * FROM events WHERE type='job_start'")), 3)
        reqs = self.wait_for("SELECT detail FROM events WHERE type='request' ORDER BY id", 3)
        self.assertEqual([json.loads(r["detail"])["actor"] for r in reqs], ["human", "agent", "system"])
        self.assertEqual(json.loads(reqs[2]["detail"])["status"], 500)
        self.assertTrue(all(r["app"] == "node-app" for r in self.q("SELECT app FROM events")))

        self.req("/hw")
        self.stop()   # bridge flushes buffered hardware counts when the app exits
        act = self.wait_for("SELECT * FROM activity WHERE source='device'")
        self.assertEqual(act[0]["midi"], 3)

    def test_automated_browser_is_an_agent(self):
        self.start()
        ua = {"User-Agent": "HeadlessThing/1.0"}
        beat = json.dumps({"active": True, "tab": "bot1", "webdriver": True}).encode()
        self.req("/__overwatch/beat", "POST", beat, ua)
        self.wait_for("SELECT * FROM spans WHERE kind='agent_use'")
        end = time.time() + 5
        who = b""
        while time.time() < end and who != b"agent":   # the bridge's reply reaches Node just after the write
            who = self.req("/api/do", "POST", b"{}", {**ua, "Sec-Fetch-Site": "same-origin"})[1]
            time.sleep(0.05)
        self.assertEqual(who, b"agent")

    def test_app_runs_without_python(self):
        self.start(OVERWATCH_PYTHON="/nonexistent/python3")
        self.assertEqual(self.req("/api/do", "POST", b"{}")[0], 200)
        self.assertEqual(self.req("/__overwatch/ow.js")[0], 200)
        self.assertEqual(self.req("/__overwatch/beat", "POST", b'{"active":true}')[0], 204)
        self.assertEqual(self.req("/")[1], b"page")
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
