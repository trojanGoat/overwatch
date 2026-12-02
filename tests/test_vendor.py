import json
import os
import shutil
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

from overwatch import vendor  # noqa: E402


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class VendorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        os.environ["OVERWATCH_DB"] = str(d / "data" / "ow.db")
        # a fake upstream with two releases
        self.up = d / "upstream"
        for rel in vendor.RUNTIME_FILES:
            (self.up / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.up / rel)
        git(self.up, "init", "-q")
        git(self.up, "-c", "user.email=t@t", "-c", "user.name=T", "commit", "-qm", "one", "--allow-empty")
        git(self.up, "add", ".")
        git(self.up, "-c", "user.email=t@t", "-c", "user.name=T", "commit", "-qm", "r1")
        git(self.up, "tag", "v0.1.0")
        (self.up / "overwatch/web.py").write_text((self.up / "overwatch/web.py").read_text() + "\n# v2\n")
        git(self.up, "-c", "user.email=t@t", "-c", "user.name=T", "commit", "-qam", "r2")
        git(self.up, "tag", "v0.2.0")
        (self.up / "overwatch/web.py").write_text("# unreleased work in progress\n")  # never shipped
        self.app = d / "app"
        self.app.mkdir()
        self.patch = mock.patch.object(vendor, "HOME", self.up)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        os.environ["OVERWATCH_DB"] = SAFE_DB
        self.tmp.cleanup()

    def test_install_pin_upgrade(self):
        self.assertEqual(vendor.releases(), ["v0.1.0", "v0.2.0"])
        self.assertIn("none -> v0.1.0", vendor.vendor(self.app, "v0.1.0"))
        web = (self.app / "overwatch/web.py").read_text()
        self.assertNotIn("# v2", web)
        self.assertIn("-> v0.2.0 available", vendor.outdated_report())
        self.assertIn("v0.1.0 -> v0.2.0", vendor.vendor(self.app))
        web = (self.app / "overwatch/web.py").read_text()
        self.assertIn("# v2", web)
        self.assertNotIn("work in progress", web)
        self.assertEqual(json.loads((self.app / "overwatch/.vendored.json").read_text())["version"], "v0.2.0")
        self.assertIn("already at v0.2.0", vendor.vendor(self.app))
        self.assertEqual((self.app / "overwatch/.gitignore").read_text(), "__pycache__/\n")

    def test_local_edits_are_protected(self):
        vendor.vendor(self.app, "v0.1.0")
        (self.app / "overwatch/web.py").write_text("hacked")
        with self.assertRaises(vendor.VendorError):
            vendor.vendor(self.app)
        self.assertIn("local edits", vendor.outdated_report())
        vendor.vendor(self.app, force=True)
        self.assertEqual(vendor.local_edits(self.app), [])

    def test_foreign_folder_untouched(self):
        (self.app / "overwatch").mkdir()
        (self.app / "overwatch/mine.py").write_text("x")
        with self.assertRaises(vendor.VendorError):
            vendor.vendor(self.app)
        self.assertTrue((self.app / "overwatch/mine.py").exists())

    def test_vendored_copy_imports_and_serves(self):
        vendor.vendor(self.app)
        out = subprocess.run([sys.executable, "-c",
                              "import overwatch.web as w; print(w.JS_PATH.exists(), w.__file__)"],
                             cwd=self.app, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": ""})
        self.assertEqual(out.stdout.split()[0], "True", out.stderr)
        self.assertTrue(out.stdout.split()[1].startswith(str(self.app)))


if __name__ == "__main__":
    unittest.main()
