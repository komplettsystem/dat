import os
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "backup.sh"
STUB = """#!/bin/sh
# stands in for restic: records its arguments and what the staging folder held at that moment
echo "$@" >> "$STUB_LOG"
if [ "$1" = backup ]; then
  for last; do :; done
  ls "$STUB_STAGE" >> "$STUB_LOG.stage" 2>/dev/null
  cp "$STUB_STAGE/usage.db" "$STUB_LOG.usage.db" 2>/dev/null
  exit "${STUB_BACKUP_EXIT:-0}"
fi
"""


class TestBackupScript(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        t = Path(self._tmp.name)
        self.root = t / "dt"
        data = self.root / "state" / "data"
        for d in ("store/acme/s/fp", "config/customers", "state/cache/uploads/acme", "state/customer_jobs", "tmp"):
            (data / d).mkdir(parents=True)
        (data / "store/acme/s/fp/v1.json").write_text("{}")
        (data / "state/cache/uploads/acme/rows.csv").write_text("secret,rows")
        with sqlite3.connect(data / "state" / "usage.db") as db:
            db.execute("CREATE TABLE runs (n INTEGER)")
            db.execute("INSERT INTO runs VALUES (42)")
        db.close()
        self.bin = t / "bin"
        self.bin.mkdir()
        stub = self.bin / "restic"
        stub.write_text(STUB)
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.log = t / "restic.log"
        self.stage = self.root / "state" / "backup-staging"

    def run_script(self, **env):
        base = {"PATH": f"{self.bin}:{os.environ['PATH']}", "DT_ROOT": str(self.root), "RESTIC_REPOSITORY": "/somewhere", "RESTIC_PASSWORD": "pw",
                "STUB_LOG": str(self.log), "STUB_STAGE": str(self.stage), "HOME": str(self.root)}
        base.update(env)
        return subprocess.run(["bash", str(SCRIPT)], env={k: v for k, v in base.items() if v is not None}, capture_output=True, text=True, timeout=60)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_it_backs_up_the_mappings_config_and_state_but_not_the_cache_and_prunes_after_fourteen_days(self):
        out = self.run_script()
        self.assertEqual(out.returncode, 0, out.stderr)
        backup, forget = self.calls()
        data = self.root / "state" / "data"
        for part in (self.stage, data / "store", data / "config", data / "state"):
            self.assertIn(str(part), backup)
        self.assertIn(f"--exclude {data}/state/cache", backup)  # one-day customer files are not kept in the backup
        self.assertIn("--tag data-transformer", backup)
        self.assertEqual(forget, "forget --tag data-transformer --keep-daily 14 --prune")
        self.assertFalse(self.stage.exists())  # the staging copies are removed afterwards

    def test_the_databases_are_backed_up_as_consistent_copies(self):
        self.run_script()
        self.assertEqual((self.log.parent / "restic.log.stage").read_text().split(), ["usage.db"])
        with sqlite3.connect(self.log.parent / "restic.log.usage.db") as db:
            self.assertEqual(db.execute("SELECT n FROM runs").fetchall(), [(42,)])
        db.close()

    def test_it_refuses_to_run_without_a_place_to_put_the_copies_or_a_password(self):
        for gone in ("RESTIC_REPOSITORY", "RESTIC_PASSWORD"):
            out = self.run_script(**{gone: None})
            self.assertNotEqual(out.returncode, 0, gone)
            self.assertEqual(self.calls(), [], gone)
            self.assertFalse(self.stage.exists(), gone)

    def test_a_failed_backup_is_not_followed_by_a_prune_and_the_script_fails(self):
        out = self.run_script(STUB_BACKUP_EXIT="3")
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(len(self.calls()), 1)  # no `forget --prune` after a backup that did not finish
        self.assertFalse(self.stage.exists())

    def test_settings_can_come_from_the_backup_env_file(self):
        (self.root / "state" / "backup.env").write_text("RESTIC_REPOSITORY=/from-file\nRESTIC_PASSWORD=pw\n")
        out = self.run_script(RESTIC_REPOSITORY=None, RESTIC_PASSWORD=None)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(len(self.calls()), 2)


if __name__ == "__main__":
    unittest.main()
