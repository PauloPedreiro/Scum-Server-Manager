"""Tests use only temporary SQLite databases, never production."""
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import importlib.util
spec = importlib.util.spec_from_file_location("scum_db_backup", Path(__file__).resolve().parents[1] / "core/scheduler/scum_db_backup.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "game" / "SCUM.db"
        self.source.parent.mkdir()
        self.out = self.root / "backups"
        self.data = self.root / "data"
        self.data.mkdir()
        self.now = datetime(2026, 12, 27, 2, 30)
        self.logger = Mock()
        self.cfg = {"scheduler": {"enabled": True, "restart_times": ["00:00", "06:00"]}}
        (self.data / "config.json").write_text(json.dumps(self.cfg))
        self.conn = sqlite3.connect(self.source)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA wal_autocheckpoint=0")
        self.conn.execute("CREATE TABLE user_profile(id INTEGER PRIMARY KEY, name TEXT)")
        self.conn.execute("CREATE TABLE entity(id INTEGER PRIMARY KEY)")
        self.conn.execute("INSERT INTO user_profile VALUES(1, 'test')")
        self.conn.commit()

    def snapshot(self, now=None, **kwargs):
        return m.publish_backup(self.source, self.out, now or self.now, lambda: False, **kwargs)

    def enable(self, **options):
        conf = {"enabled": True, "daily_time": "03:15", "keep_copies": 2, "destination": str(self.out)}
        conf.update(options)
        (self.data / "scum_db_backup.json").write_text(json.dumps(conf))

    def scheduler(self, restart=lambda: False):
        return m.ScumDbBackupScheduler(self.source, self.data, self.logger,
                                       restart_check=restart, clock=lambda: self.now)

    def test_live_wal_is_included_and_source_unchanged(self):
        self.assertGreater(Path(str(self.source) + "-wal").stat().st_size, 0)
        before = m.sha256(self.source)
        folder = self.snapshot()
        db = folder / "SCUM.db"
        self.assertEqual(before, m.sha256(self.source))
        self.assertTrue(m.valid_snapshot(folder, self.source.resolve()))
        self.assertEqual({p.name for p in folder.iterdir()}, {"SCUM.db", "manifest.json"})
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as copy:
            self.assertEqual(copy.execute("SELECT name FROM user_profile").fetchall(), [("test",)])
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(copy.execute("PRAGMA journal_mode").fetchone(), ("delete",))
        self.conn.execute("INSERT INTO user_profile VALUES(2, 'later')")
        self.conn.commit()
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as copy:
            self.assertEqual(copy.execute("SELECT COUNT(*) FROM user_profile").fetchone(), (1,))
        # Restore simulation into a different folder; never overwrite live source.
        restored = self.root / "restore-test.db"
        import shutil
        shutil.copy2(db, restored)
        with closing(sqlite3.connect(restored)) as copy:
            self.assertEqual(copy.execute("SELECT name FROM user_profile").fetchone(), ("test",))

    def test_cancel_no_partial_publication(self):
        calls = 0
        def cancelled():
            nonlocal calls
            calls += 1
            return calls >= 2
        with self.assertRaises(InterruptedError):
            m.publish_backup(self.source, self.out, self.now, cancelled)
        self.assertEqual(list(self.out.glob("*")), [])

    def test_timeout_no_partial_publication(self):
        with self.assertRaises(InterruptedError):
            self.snapshot(timeout=0)
        self.assertEqual(list(self.out.glob("*")), [])

    def test_disk_space_guard(self):
        with patch.object(m.shutil, "disk_usage", return_value=Mock(free=0)):
            with self.assertRaises(OSError):
                self.snapshot()
        self.assertEqual(list(self.out.glob("*")), [])

    def test_wrong_database_schema_rejected(self):
        self.conn.execute("DROP TABLE entity")
        self.conn.commit()
        with self.assertRaises(ValueError):
            self.snapshot()
        self.assertEqual(list(self.out.glob("*")), [])

    def test_missing_db_not_created(self):
        absent = self.root / "missing" / "SCUM.db"
        with self.assertRaises(ValueError):
            m.publish_backup(absent, self.out, self.now, lambda: False)
        self.assertFalse(absent.exists())

    def test_source_folder_not_accepted(self):
        with self.assertRaises(ValueError):
            m.publish_backup(self.source, self.source.parent / "sub", self.now, lambda: False)
        self.assertFalse((self.source.parent / "sub").exists())

    def test_opt_in_first_backup_and_daily_dedup_across_restart(self):
        s = self.scheduler()
        s.tick()
        self.assertFalse(self.out.exists())
        self.enable()
        s.tick()
        self.assertEqual(len(list(self.out.iterdir())), 1)
        self.scheduler().tick()
        self.assertEqual(len(list(self.out.iterdir())), 1)
        self.now = datetime(2026, 12, 28, 3, 14)
        s.tick()
        self.assertEqual(len(list(self.out.iterdir())), 1)
        self.now = datetime(2026, 12, 28, 3, 16)
        s.tick()
        self.assertEqual(len(list(self.out.iterdir())), 2)

    def test_guards_restart_active_and_scheduled_midnight(self):
        self.enable()
        self.scheduler(lambda: True).tick()
        self.now = datetime(2026, 12, 27, 23, 56)
        self.scheduler().tick()
        self.assertFalse(self.out.exists())

    def test_corrupt_backup_replaced_but_not_deleted(self):
        self.enable()
        old = self.snapshot()
        with (old / "SCUM.db").open("ab") as f:
            f.write(b"corruption")
        self.scheduler().tick()
        self.assertTrue(old.exists())
        self.assertEqual(len(list(self.out.iterdir())), 2)

    def test_retention_never_removes_unknown_or_invalid(self):
        old = self.snapshot(datetime(2026, 12, 24, 3, 15))
        invalid = self.snapshot(datetime(2026, 12, 25, 3, 15))
        with (invalid / "SCUM.db").open("ab") as f:
            f.write(b"invalid")
        middle = self.snapshot(datetime(2026, 12, 26, 3, 15))
        newest = self.snapshot()
        unknown = self.out / "personal.db"; unknown.write_bytes(b"keep")
        m.prune_backups(self.out, self.source.resolve(), 2, self.logger)
        self.assertFalse(old.exists())
        for p in (middle, newest, invalid, unknown):
            self.assertTrue(p.exists())

    def test_bad_settings_refused(self):
        self.enable(keep_copies=1)
        with self.assertRaises(ValueError):
            self.scheduler().tick()
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
