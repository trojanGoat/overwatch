"""Antigravity hooks, token collection (Claude + Antigravity) and hook setup."""
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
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

from overwatch import config, hooks, report, setup_hooks, store, tokens  # noqa: E402


def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def fld(num, val):
    if isinstance(val, int):
        return varint(num << 3) + varint(val)
    if isinstance(val, str):
        val = val.encode()
    return varint(num << 3 | 2) + varint(len(val)) + val


def agy_call(rid, model, inp, out, cache=0, thinking=0):
    """A gen_metadata blob shaped like Antigravity's (see tokens.py)."""
    usage = (fld(1, 1401) + fld(2, inp) + fld(3, out) + (fld(5, cache) if cache else b"") + fld(6, 26)
             + fld(7, rid) + fld(8, fld(1, "sessionID") + fld(2, "123")) + (fld(9, thinking) if thinking else b"")
             + fld(10, out - thinking) + fld(11, rid))
    inner = fld(3, 1401) + fld(4, usage) + fld(17, fld(2, usage)) + fld(19, model)
    return fld(2, b"\x01") + fld(1, inner)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.environ["OVERWATCH_DB"] = str(self.dir / "ow.db")
        self.repo = self.dir / "app"
        self.repo.mkdir()
        (self.repo / ".overwatch.toml").write_text('app = "my-app"\n')
        config._find.cache_clear()

    def tearDown(self):
        os.environ["OVERWATCH_DB"] = SAFE_DB
        self.tmp.cleanup()

    def q(self, sql):
        con = store.connect()
        rows = [dict(r) for r in con.execute(sql)]
        con.close()
        return rows


class AgyTokenParsing(Base):
    def make_conv(self, conv, calls):
        d = self.dir / "home" / ".gemini" / "antigravity-cli" / "conversations"
        d.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(d / f"{conv}.db")
        con.execute("CREATE TABLE gen_metadata (idx integer, data blob, size integer, PRIMARY KEY (idx))")
        for i, c in enumerate(calls):
            con.execute("INSERT INTO gen_metadata VALUES (?,?,0)", (i, c))
        con.execute("INSERT INTO gen_metadata VALUES (?,?,0)", (99, b"\xff\xff garbage"))
        con.commit()
        con.close()
        return d / f"{conv}.db"

    def test_reads_usage_and_dedupes(self):
        db = self.make_conv("c1", [agy_call("req_a", "gemini-4-neon", 2055, 373, cache=22313, thinking=246),
                                   agy_call("req_b", "claude-opus-5-5-medium", 35303, 4)])
        recs = sorted(tokens.read_agy(db), key=lambda r: r["request_id"])
        self.assertEqual([(r["request_id"], r["model"], r["input"], r["output"], r["cache_read"], r["thinking"])
                          for r in recs],
                         [("req_a", "gemini-4-neon", 2055, 373, 22313, 246),
                          ("req_b", "claude-opus-5-5-medium", 35303, 4, 0, 0)])


class AgyHooks(AgyTokenParsing):
    def run_agy(self, payload, tty=True, env=None):
        with mock.patch.object(tokens, "agy_interactive", return_value=tty), \
             mock.patch.dict(os.environ, env or {}), \
             mock.patch.object(Path, "home", return_value=self.dir / "home"):
            hooks.agy(io.StringIO(json.dumps(payload)))

    def base(self, ev, **kw):
        return {"hookEventName": ev, "conversationId": "c1", "cwd": str(self.repo),
                "workspacePaths": [str(self.repo)], "modelName": "gemini-4-neon",
                "transcriptPath": str(self.dir / "home/.gemini/antigravity-cli/brain/c1/.system_generated/t.jsonl"),
                "lastUserInput": "make the knob bigger", **kw}

    def test_session_prompt_edit_tokens(self):
        self.make_conv("c1", [agy_call("req_a", "gemini-4-neon", 1000, 50)])
        self.run_agy(self.base("SessionStart"))
        self.run_agy(self.base("PreInvocation", invocationNum=0))
        self.run_agy(self.base("PostToolUse", toolCall={"id": "t1", "name": "write_to_file",
                                                        "args": {"TargetFile": str(self.repo / "ui/knob.js")}}))
        self.run_agy(self.base("PostToolUse", toolCall={"id": "t2", "name": "view_file",
                                                        "args": {"AbsolutePath": str(self.repo / "x")}}))
        self.run_agy(self.base("PreInvocation", invocationNum=1))          # same turn: not a new prompt
        self.run_agy(self.base("Stop", terminationReason="NO_TOOL_CALL"))
        self.run_agy(self.base("Stop"))                                    # re-read: no double count
        self.run_agy(self.base("PreInvocation", invocationNum=0, lastUserInput="now the label"))  # new turn
        ev = self.q("SELECT type, kind, source, detail FROM events ORDER BY id")
        self.assertEqual([(e["type"], e["kind"], e["source"]) for e in ev],
                         [("prompt", "dev", "agy"), ("edit", "dev", "agy"), ("prompt", "dev", "agy")])
        self.assertEqual(json.loads(ev[1]["detail"])["file"], "ui/knob.js")
        self.assertEqual(json.loads(ev[2]["detail"])["text"], "now the label")
        tok = self.q("SELECT app, kind, tool, model, input, output, span_id FROM tokens")
        self.assertEqual(len(tok), 1)
        self.assertEqual((tok[0]["tool"], tok[0]["input"], tok[0]["kind"]), ("antigravity", 1000, "dev"))
        self.assertIsNotNone(tok[0]["span_id"])
        self.assertIn("[agy] > make the knob bigger", report.log("my-app", "1d"))
        self.assertIn("antigravity", report.tokens("1d"))

    def test_headless_and_dispatcher_runs_are_agents(self):
        self.run_agy(self.base("PreInvocation"), tty=False)
        self.run_agy(self.base("Stop"), tty=False)
        # The user's own scheduler sets MY_DISPATCHER=1; config.toml lists it under agent_env.
        cfg = Path(os.environ["OVERWATCH_CONFIG"])
        cfg.write_text('agent_env = ["MY_DISPATCHER"]\n')
        try:
            self.run_agy(dict(self.base("PreInvocation"), conversationId="c2"), tty=True,
                         env={"MY_DISPATCHER": "1"})
        finally:
            cfg.unlink()
        self.assertEqual({s["kind"] for s in self.q("SELECT kind FROM spans")}, {"agent"})

    def test_untracked_folder_ignored(self):
        self.run_agy(dict(self.base("PreInvocation"), cwd=str(self.dir), workspacePaths=[]))
        self.assertEqual(self.q("SELECT * FROM events"), [])

    def test_cli_always_prints_json(self):
        env = {**os.environ, "OVERWATCH_DB": str(self.dir / "ow.db")}
        for stdin in ("not json", json.dumps(self.base("Stop"))):
            out = subprocess.run([str(ROOT / "bin/overwatch"), "hook", "agy"], input=stdin,
                                 capture_output=True, text=True, env=env)
            self.assertEqual((out.returncode, out.stdout.strip()), (0, "{}"))


class ClaudeTokens(Base):
    def line(self, rid, out, sidechain=False, agent=None, ts="2026-12-01T10:00:00Z"):
        return json.dumps({"type": "assistant", "requestId": rid, "timestamp": ts, "sessionId": "s1",
                           "isSidechain": sidechain, "agentId": agent,
                           "message": {"id": "m" + rid, "model": "claude-opus-5-5", "usage": {
                               "input_tokens": 2, "cache_creation_input_tokens": 100,
                               "cache_read_input_tokens": 1000, "output_tokens": out,
                               "output_tokens_details": {"thinking_tokens": 7}}}}) + "\n"

    def test_transcript_and_subagents(self):
        t = self.dir / "sess.jsonl"
        t.write_text(self.line("r1", 50) + self.line("r1", 50) + json.dumps({"type": "user"}) + "\n")
        (self.dir / "sess" / "subagents").mkdir(parents=True)
        (self.dir / "sess/subagents/agent-x.jsonl").write_text(self.line("r9", 20, True, "x"))
        hook = {"hook_event_name": "Stop", "cwd": str(self.repo), "transcript_path": str(t), "session_id": "s1"}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ATTENDED": "1"}):
            hooks.claude(io.StringIO(json.dumps(hook)))
            with t.open("a") as f:                       # more of the session, plus a half-written line
                f.write(self.line("r2", 30) + '{"type": "assist')
            hooks.claude(io.StringIO(json.dumps(hook)))
            hooks.claude(io.StringIO(json.dumps(hook)))  # nothing new: no double count
        rows = self.q("SELECT request_id, input, output, thinking, cache_read, cache_write, subagent, ts"
                      " FROM tokens ORDER BY request_id")
        self.assertEqual([(r["request_id"], r["output"], r["subagent"]) for r in rows],
                         [("r1", 50, None), ("r2", 30, None), ("r9", 20, "x")])
        self.assertEqual((rows[0]["input"], rows[0]["cache_read"], rows[0]["cache_write"], rows[0]["thinking"]),
                         (2, 1000, 100, 7))
        self.assertIn("claude-opus-5-5", report.tokens("all"))


class SetupHooks(Base):
    def test_merges_and_is_idempotent(self):
        claude = self.dir / "settings.json"
        agy = self.dir / "hooks.json"
        claude.write_text(json.dumps({"theme": "dark", "hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "mine.sh"}]}]}}))
        agy.write_text(json.dumps({"agy-quota-tracker": {"Stop": [{"type": "command", "command": "q.py"}]}}))
        with mock.patch.object(setup_hooks, "CLAUDE_SETTINGS", claude), mock.patch.object(setup_hooks, "AGY_HOOKS", agy):
            self.assertIn("updated", setup_hooks.claude())
            self.assertIn("updated", setup_hooks.antigravity())
            self.assertIn("already", setup_hooks.claude())
            self.assertIn("already", setup_hooks.antigravity())
        c = json.loads(claude.read_text())
        self.assertEqual(c["theme"], "dark")
        self.assertEqual(c["hooks"]["Stop"][0]["hooks"][0]["command"], "mine.sh")
        self.assertEqual(len(c["hooks"]["Stop"]), 2)
        self.assertEqual(c["hooks"]["PostToolUse"][0]["matcher"], "*")
        a = json.loads(agy.read_text())
        self.assertEqual(a["agy-quota-tracker"]["Stop"][0]["command"], "q.py")
        self.assertEqual(set(a["overwatch"]), {"SessionStart", "PreInvocation", "PostToolUse", "Stop"})
        self.assertEqual(len(list(self.dir.glob("*.bak-*"))), 2)


if __name__ == "__main__":
    unittest.main()
