"""Backup to a folder, offline buffering, multi-machine pull, restore."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["OVERWATCH_NO_AUTO_BACKUP"] = "1"
# Never the real database, even in a test that forgets to set its own.
SAFE_DB = os.environ["OVERWATCH_DB"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-db-"), "ow.db")
# Never the user's real config.toml either.
os.environ["OVERWATCH_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="ow-test-cfg-"), "config.toml")

from overwatch import backup, report, store  # noqa: E402


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cloud = self.d / "cloud" / "backups" / "overwatch"
        self.env = mock.patch.dict(os.environ, {"OVERWATCH_BACKUP_DIR": str(self.cloud),
                                                "OVERWATCH_REQUIRE_MOUNT": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def on(self, machine, db):
        """Act as `machine` with its own local database."""
        return mock.patch.multiple(store, MACHINE=machine), mock.patch.dict(os.environ, {"OVERWATCH_DB": str(self.d / db)})

    def activity(self, t, app="synth", prompt="hi", rid="r1"):
        with store.Tx() as con:
            sid = store.beat(con, app, "dev", t, human=True)
            store.event(con, app, "dev", "claude", "prompt", {"text": prompt}, sid, t)
            store.add_tokens(con, app, "dev", "claude", {"request_id": rid, "ts": t, "model": "m",
                                                          "input": 10, "output": 5}, sid)

    def counts(self):
        con = store.connect()
        out = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("spans", "events", "tokens")}
        con.close()
        return out

    def test_two_machines_offline_and_restore(self):
        t = time.time() - 3600
        a1, a2 = self.on("host-a", "a.db")
        with a1, a2:
            self.activity(t)
            # backup drive down: nothing written, data waits locally
            with mock.patch.dict(os.environ, {"OVERWATCH_REQUIRE_MOUNT": str(self.d / "not-a-mount")}):
                msg = backup.push()
                self.assertIn("kept locally", msg)
                self.assertIn("3 record(s)", msg)
            self.assertFalse(self.cloud.exists() and any(self.cloud.rglob("*.jsonl")))
            # back up: the backlog goes out
            self.assertIn("3 record(s) written", backup.push())
            self.assertIn("up to date", backup.push())
            self.activity(t + 60, prompt="more", rid="r2")    # extends the same span
            self.assertIn("written", backup.push())
        files = list((self.cloud / "host-a").glob("*.jsonl"))
        self.assertEqual(len(files), 1)

        b1, b2 = self.on("host-b", "b.db")
        with b1, b2:
            self.activity(t, app="social-app", rid="y1")
            print_ = backup.sync()
            self.assertIn("pull:", print_)
            c = self.counts()
            self.assertEqual(c, {"spans": 2, "events": 3, "tokens": 3})   # 1 own span + host-a's 1 (updated, not duplicated)
            spans = {(r["machine"], r["app"]) for r in store.connect().execute("SELECT machine, app FROM spans")}
            self.assertEqual(spans, {("host-b", "social-app"), ("host-a", "synth")})
            self.assertIn("pull: nothing new", backup.pull())
            rep = report.summary("1d")
            self.assertIn("synth", rep)
            self.assertIn("social-app", rep)

        # host-a's disk dies: new empty database, restore from the backup
        a1, a2 = self.on("host-a", "a-new.db")
        with a1, a2:
            msg = backup.restore()
            self.assertIn("restore:", msg)
            c = self.counts()
            self.assertEqual(c, {"spans": 2, "events": 3, "tokens": 3})   # its own history + host-b's
            self.assertIn("more", report.log("synth", "1d"))
            self.assertIn("already has data", backup.restore())
            # life goes on: the restored span keeps growing, new events get fresh keys
            self.activity(t + 120, prompt="after restore", rid="r3")
            self.assertIn("written", backup.push())
        b1, b2 = self.on("host-b", "b.db")
        with b1, b2:
            backup.pull()
            con = store.connect()
            self.assertEqual(con.execute("SELECT count(*) FROM spans WHERE machine='host-a'").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT count(*) FROM events WHERE machine='host-a'").fetchone()[0], 3)
            span = con.execute("SELECT start, end FROM spans WHERE machine='host-a'").fetchone()
            self.assertGreaterEqual(span["end"], t + 120)
            con.close()

    def test_backup_lines_are_plain_json(self):
        a1, a2 = self.on("host-a", "a.db")
        with a1, a2:
            self.activity(time.time())
            backup.push()
        lines = [json.loads(l) for f in self.cloud.rglob("*.jsonl") for l in f.read_text().splitlines()]
        self.assertEqual(sorted(l["type"] for l in lines), ["event", "span", "token"])
        self.assertEqual({l["machine"] for l in lines}, {"host-a"})


    def test_weekly_files_even_when_empty(self):
        from datetime import date, timedelta
        three_weeks_ago = time.time() - 21 * 86400
        a1, a2 = self.on("host-a", "a.db")
        with a1, a2, mock.patch("time.time", return_value=three_weeks_ago):
            with store.Tx() as con:
                store.beat(con, "synth", "use")
        with a1, a2:
            backup.push()
        names = sorted(f.name for f in (self.cloud / "host-a").glob("*.jsonl"))
        weeks = []
        d = date.fromtimestamp(three_weeks_ago)
        while d <= date.today() + timedelta(days=(6 - date.today().weekday())):
            y, w, _ = d.isocalendar()
            if f"{y}-W{w:02d}.jsonl" not in weeks:
                weeks.append(f"{y}-W{w:02d}.jsonl")
            d += timedelta(days=1)
        self.assertEqual(names, weeks)                     # 4 weeks, 3 of them empty
        sizes = {f.name: f.stat().st_size for f in (self.cloud / "host-a").glob("*.jsonl")}
        self.assertGreater(sizes[backup.week_of(three_weeks_ago) + ".jsonl"], 0)
        self.assertEqual(sum(1 for v in sizes.values() if v == 0), 3)

    def test_old_monthly_files_and_stale_span_copies(self):
        """Pre-0.6 monthly files still import; an older (shorter) copy of a span read last loses."""
        d = self.cloud / "host-b"
        d.mkdir(parents=True)
        row = {"app": "notes-app", "kind": "use", "start": 1000.0, "end": 1600.0, "beats": 3}
        rec = lambda end: json.dumps({"type": "span", "key": "y:1:spans:1", "machine": "host-b",  # noqa: E731
                                      "row": {**row, "end": end}})
        (d / "2026-12.jsonl").write_text(rec(1600.0) + "\n")       # old monthly file: the longer copy
        (d / "2026-W49.jsonl").write_text(rec(1300.0) + "\n")      # a stale copy, read after it
        a1, a2 = self.on("host-a", "a.db")
        with a1, a2:
            backup.pull()
            con = store.connect()
            got = con.execute("SELECT end FROM spans WHERE origin='y:1:spans:1'").fetchall()
            con.close()
        self.assertEqual([r["end"] for r in got], [1600.0])


if __name__ == "__main__":
    unittest.main()
