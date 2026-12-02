"""Security and privacy guarantees, and hygiene of this repo itself."""
import getpass
import io
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["OVERWATCH_NO_AUTO_BACKUP"] = "1"
SAFE_DB = os.environ["OVERWATCH_DB"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-db-"), "ow.db")
os.environ["OVERWATCH_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-cfg-"), "config.toml")
os.environ["OVERWATCH_BACKUP_DIR"] = tempfile.mkdtemp(prefix="ow-test-backup-")
os.environ["OVERWATCH_REQUIRE_MOUNT"] = ""

from overwatch import activity, backup, config, hooks, jobs, redact, store, vendor, web  # noqa: E402

KEY = "sk-ant-api03-" + "Q" * 30
GH = "ghp_" + "a1" * 18


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.environ["OVERWATCH_DB"] = str(self.dir / "ow.db")
        self.repo = self.dir / "app"
        self.repo.mkdir()
        (self.repo / ".overwatch.toml").write_text('app = "demo"\n')
        config._find.cache_clear()

    def tearDown(self):
        os.environ["OVERWATCH_DB"] = SAFE_DB
        self.tmp.cleanup()

    def dump(self) -> str:
        con = store.connect()
        out = json.dumps([dict(r) for t in ("events", "spans", "activity")
                          for r in con.execute(f"SELECT * FROM {t}")])
        con.close()
        return out


class Redaction(Base):
    def test_patterns(self):
        cases = {
            f"use {KEY} now": "use [secret] now",
            f"token {GH}": "token [secret]",
            "password=hunter22 ok": "password=[secret] ok",
            "mail a.b@example.com": "mail [email]",
            "https://bob:pw123@host/x": "https://[secret]@host/x",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----": "[secret]",
            "Make the filter knob respond faster": "Make the filter knob respond faster",
            "web/presets_0.js": "web/presets_0.js",
        }
        for raw, want in cases.items():
            self.assertEqual(redact.text(raw), want, raw)

    def test_every_event_is_scrubbed(self):
        payload = {"hook_event_name": "UserPromptSubmit", "cwd": str(self.repo), "session_id": "s",
                   "prompt": f"deploy with {KEY} and email me at me@example.org"}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ATTENDED": "1"}):
            hooks.claude(io.StringIO(json.dumps(payload)))
        with store.Tx() as con:   # an older ow.js sending a typed value, a job failing with a secret in its error
            store.event(con, "demo", "use", "browser", "change", {"field": "q", "value": f"x {GH}"})
        with self.assertRaises(RuntimeError):
            with jobs.job("sync", app="demo"):
                raise RuntimeError(f"auth failed for token={KEY}")
        dump = self.dump()
        for leak in (KEY, GH, "me@example.org"):
            self.assertNotIn(leak, dump)
        self.assertIn("deploy with [secret]", dump)

    def test_edits_outside_the_repo_are_name_only(self):
        payload = {"hook_event_name": "PostToolUse", "cwd": str(self.repo), "session_id": "s",
                   "tool_name": "Edit", "tool_input": {"file_path": str(self.dir / "elsewhere" / "notes.md")}}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ATTENDED": "1"}):
            hooks.claude(io.StringIO(json.dumps({**payload, "hook_event_name": "UserPromptSubmit", "prompt": "x"})))
            hooks.claude(io.StringIO(json.dumps(payload)))
        self.assertNotIn(str(self.dir / "elsewhere"), self.dump())
        self.assertEqual(hooks._rel(self.repo, str(self.dir / "elsewhere" / "notes.md")), "(outside repo)/notes.md")
        self.assertEqual(hooks._rel(self.repo, str(self.repo / "web" / "a.js")), "web/a.js")


class Web(Base):
    def test_query_values_are_dropped(self):
        web.note_request("demo", "POST", "/api/save", f"id=7&api_key={KEY}&q=hello", 200,
                         {"sec-fetch-site": "same-origin"})
        con = store.connect()
        d = json.loads(con.execute("SELECT detail FROM events").fetchone()[0])
        con.close()
        self.assertEqual(d["query"], "id&api_key&q")

    def test_cross_site_beats_are_refused(self):
        body = json.dumps({"active": True, "tab": "t"}).encode()
        self.assertIsNone(web.ingest_beat("demo", body, "127.0.0.1", "ua", {"sec-fetch-site": "cross-site"}))
        self.assertIsNone(web.ingest_beat("demo", body, "127.0.0.1", "ua",
                                          {"origin": "https://evil.example", "host": "localhost:8000"}))
        self.assertEqual(self.dump(), "[]")
        self.assertEqual(web.ingest_beat("demo", body, "127.0.0.1", "ua",
                                         {"sec-fetch-site": "same-origin", "origin": "http://localhost:8000",
                                          "host": "127.0.0.1:8000"}), "human")
        self.assertEqual(web.ingest_beat("demo", body, "127.0.0.1", "ua", None), "human")   # old callers


class NotConfigured(unittest.TestCase):
    """No data folder chosen: nothing is recorded, and nothing breaks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"OVERWATCH_DB": "",
                                                "OVERWATCH_CONFIG": str(Path(self.tmp.name) / "none.toml")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_runtime_is_a_no_op(self):
        with self.assertRaises(store.NotConfigured):
            store.db_path()
        web.ingest_beat  # the adapters catch errors; ingest itself raises, which they swallow
        with jobs.job("render", app="demo"):
            pass
        activity.note("midi", app="demo")
        activity.flush()
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_cli_says_to_run_init(self):
        r = subprocess.run([sys.executable, str(ROOT / "bin" / "overwatch"), "report"], capture_output=True,
                           text=True, env={**os.environ})
        self.assertEqual(r.returncode, 1)
        self.assertIn("overwatch init", r.stderr)
        r = subprocess.run([sys.executable, str(ROOT / "bin" / "overwatch"), "hook", "agy"], input="{}",
                           capture_output=True, text=True, env={**os.environ})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "{}"))

    def test_init_writes_private_config(self):
        cfg = Path(os.environ["OVERWATCH_CONFIG"])
        data = Path(self.tmp.name) / "data"
        r = subprocess.run([sys.executable, str(ROOT / "bin" / "overwatch"), "init", "--data", str(data),
                            "--agent-env", "MY_BOT"], capture_output=True, text=True, env={**os.environ})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o600)
        self.assertEqual(config.path_setting("data_dir"), data.resolve())
        self.assertIn("MY_BOT", config.agent_env())


class Files(Base):
    def test_private_permissions(self):
        with store.Tx() as con:
            store.beat(con, "demo", "use")
        self.assertEqual(stat.S_IMODE((self.dir / "ow.db").stat().st_mode), 0o600)
        with mock.patch.dict(os.environ, {"OVERWATCH_BACKUP_DIR": str(self.dir / "bk")}):  # its own, not the shared one
            backup.push()
        files = list((self.dir / "bk").rglob("*.jsonl"))
        self.assertTrue(files)
        for f in files:
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f)

    def test_vendored_files_carry_no_paths(self):
        files = {rel: (ROOT / rel).read_bytes() for rel in vendor.RUNTIME_FILES}   # this working tree
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        with mock.patch.object(vendor, "_read_release", return_value=files):
            vendor.vendor(self.repo, "v9.9.9")
        for f in (self.repo / "overwatch").rglob("*"):
            if f.is_file() and f.suffix in (".json", ".md"):
                self.assertNotIn(str(ROOT), f.read_text(), f)


class RepoHygiene(unittest.TestCase):
    """Nothing personal or machine-specific is committed to this repo."""

    PATTERNS = [
        (re.compile(r"/(home|Users)/[A-Za-z0-9._-]+"), "home folder path"),
        (re.compile(r"/Volumes/[A-Za-z0-9._-]+"), "mounted volume path"),
        (re.compile(r"[A-Za-z]:\\\\Users\\\\", re.I), "Windows user path"),
        (re.compile(r"\b(10|192\.168|172\.(1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(\.\d{1,3})?\b"), "private IP"),
        (re.compile(r"\b[A-Za-z0-9._%+-]+@(?!example\.(com|org)\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "email"),
    ]

    def tracked(self):
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True).stdout
        for rel in out.split():
            p = ROOT / rel
            if p.is_file():
                try:
                    yield rel, p.read_text()
                except UnicodeDecodeError:
                    continue

    def test_no_personal_paths_or_identifiers(self):
        words = {w for w in (getpass.getuser(), socket.gethostname().split(".")[0]) if len(w) >= 4}
        problems = []
        for rel, text in self.tracked():
            for rx, what in self.PATTERNS:
                for m in rx.finditer(text):
                    if what == "home folder path" and m.group(0) in ("/home/user", "/Users/me"):
                        continue
                    problems.append(f"{rel}: {what}: {m.group(0)}")
            for w in words:
                if re.search(rf"\b{re.escape(w)}\b", text, re.I):
                    problems.append(f"{rel}: contains this machine's user or host name")
        self.assertEqual(problems, [], "\n".join(problems))

    def test_no_data_files_tracked(self):
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True).stdout.split()
        bad = [f for f in out if re.search(r"\.(db|sqlite3?|jsonl|log|env)$|config\.toml$|repos\.json$|"
                                           r"(^|/)\.env|\.pem$|\.key$", f)]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
