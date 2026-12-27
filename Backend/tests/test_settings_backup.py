"""Regression tests only use temporary directories and a fake clock."""
import json
import sys
import tempfile
import unittest
from datetime import datetime as RealDateTime
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import importlib.util
spec = importlib.util.spec_from_file_location("settings_routine_scheduler", Path(__file__).resolve().parents[1] / "core/scheduler/settings_routine_scheduler.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

NORMAL = b"[General]\nscum.ServerName=ALCATRAZ\n[Vehicles]\nscum.LaikaMaxAmount=20\n"
OLD = b"[General]\nscum.ServerName=ILHA DO SOL\n[Vehicles]\nscum.LaikaMaxAmount=50\n"
EVENT = NORMAL + b"[Skills]\nscum.RunningSkillMultiplier=8\n"
EVENT2 = NORMAL + b"[Skills]\nscum.RunningSkillMultiplier=4\n"

class Clock(RealDateTime):
    current = RealDateTime(2026, 12, 25, 0, 0)
    @classmethod
    def now(cls, tz=None):
        return cls.current

class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / 'data'
        self.config_dir = Path(self.tmp.name) / 'game'
        self.config_dir.mkdir()
        self.live = self.config_dir / 'ServerSettings.ini'
        self.live.write_bytes(NORMAL)
        self.helper = Mock()
        self.helper.get_application_path.return_value = self.data
        self.helper.get_scum_server_path.return_value = self.config_dir
        self.cfg = {'settings_scheduler': {'enabled': True}}
        self.logger = Mock()
        clock = patch.object(module, 'datetime', Clock)
        clock.start()
        self.addCleanup(clock.stop)
        Clock.current = RealDateTime(2026, 12, 25, 0, 0)
        self.s = self.new_scheduler()
        self.default = self.s.presets_dir / 'default.ini'
        self.default.write_bytes(OLD)
        (self.s.presets_dir / 'event.ini').write_bytes(EVENT)
        (self.s.presets_dir / 'event2.ini').write_bytes(EVENT2)
        self.routine = dict(id='a', enabled=True, days_of_week=[4], start_time='00:01', end_time='23:58', preset_file='event.ini')
        self.s.save_routines([self.routine])
    def new_scheduler(self):
        return module.SettingsRoutineScheduler(self.cfg, self.helper, self.logger)
    def start_event(self):
        Clock.current = RealDateTime(2026, 12, 25, 0, 1)
        self.s.reconcile()
        self.assertEqual(self.live.read_bytes(), EVENT)
    def end_event(self):
        Clock.current = RealDateTime(2026, 12, 25, 23, 58)
        self.s.reconcile()
    def test_stale_default_never_overwrites_idle(self):
        self.s.reconcile()
        self.assertEqual(self.live.read_bytes(), NORMAL)
        self.assertEqual(self.default.read_bytes(), OLD)
        self.assertEqual(self.s.backup_status()['state'], 'different')
    def test_event_restores_exact_pre_event_bytes(self):
        changed = NORMAL.replace(b'20', b'21')
        self.live.write_bytes(changed)
        self.start_event()
        self.end_event()
        self.assertEqual(self.live.read_bytes(), changed)
        self.assertFalse(self.s.state_file.exists())
        self.assertEqual(self.default.read_bytes(), OLD)
    def test_restart_during_event(self):
        self.start_event()
        self.s = self.new_scheduler()
        self.s.reconcile()
        self.assertEqual(self.live.read_bytes(), EVENT)
        self.end_event()
        self.assertEqual(self.live.read_bytes(), NORMAL)
    def test_restart_after_event(self):
        self.start_event()
        self.s = self.new_scheduler()
        self.end_event()
        self.assertEqual(self.live.read_bytes(), NORMAL)
    def test_disable_active_event(self):
        self.start_event()
        self.s.set_enabled(False)
        self.assertEqual(self.live.read_bytes(), NORMAL)
    def test_daily_backup_not_event(self):
        self.start_event()
        self.assertEqual((self.s.backup_dir / 'daily-2026-12-25.ini').read_bytes(), NORMAL)
        Clock.current = RealDateTime(2026, 12, 26, 0, 1)
        self.s.reconcile()
        self.assertEqual((self.s.backup_dir / 'daily-2026-12-26.ini').read_bytes(), NORMAL)
    def test_default_update_and_archive(self):
        result = self.s.update_default_backup()
        self.assertTrue(result['success'])
        self.assertEqual(self.default.read_bytes(), NORMAL)
        self.assertEqual(self.s.backup_status()['state'], 'synced')
        self.assertEqual(next(self.s.backup_dir.glob('previous-default-*')).read_bytes(), OLD)
    def test_protect_default(self):
        self.start_event()
        self.assertFalse(self.s.update_default_backup()['success'])
        self.assertFalse(self.s.upload_preset(EVENT, 'DEFAULT.INI')['success'])
        self.assertFalse(self.s.clone_current_as_preset('default.ini')['success'])
        self.assertEqual(self.default.read_bytes(), OLD)
    def test_corrupt_state_never_overwrites(self):
        self.start_event()
        self.s.state_file.write_text('invalid')
        self.end_event()
        self.assertEqual(self.live.read_bytes(), EVENT)
        self.assertTrue(self.s.backup_status()['error'])
    def test_old_event_without_state_blocks(self):
        self.live.write_bytes(EVENT)
        self.s.reconcile()
        self.assertEqual(self.live.read_bytes(), EVENT)
        self.assertFalse(self.s.update_default_backup()['success'])
        self.assertFalse(self.s.state_file.exists())
    def test_corrupt_routine_file_no_restore(self):
        self.start_event()
        self.s.routines_file.write_text('invalid')
        self.end_event()
        self.assertEqual(self.live.read_bytes(), EVENT)
        self.assertTrue(self.s.state_file.exists())
    def test_consecutive_events_preserve_normal(self):
        self.s.save_routines([dict(self.routine, end_time='12:00'), dict(self.routine, id='b', start_time='12:00', preset_file='event2.ini')])
        self.start_event()
        Clock.current = RealDateTime(2026, 12, 25, 12, 0)
        self.s.reconcile()
        self.assertEqual(self.live.read_bytes(), EVENT2)
        self.end_event()
        self.assertEqual(self.live.read_bytes(), NORMAL)
    def test_snapshot_failure_prevents_event(self):
        Clock.current = RealDateTime(2026, 12, 25, 0, 1)
        original = self.s._atomic_write
        def fail_state(path, data):
            if path == self.s.state_file:
                raise OSError('disk error')
            return original(path, data)
        with patch.object(self.s, '_atomic_write', side_effect=fail_state):
            self.s.reconcile()
        self.assertEqual(self.live.read_bytes(), NORMAL)
        self.assertTrue(self.s.last_error)
    def test_same_size_mismatch(self):
        self.default.write_bytes(NORMAL.replace(b'20', b'50'))
        self.assertEqual(self.s.backup_status()['state'], 'different')
    def test_disabled_scheduler_daily_backup(self):
        self.s.set_enabled(False)
        self.assertTrue((self.s.backup_dir / 'daily-2026-12-25.ini').exists())
        self.assertEqual(self.live.read_bytes(), NORMAL)
    def test_event_same_hour_overnight(self):
        r = dict(self.routine, start_time='23:50', end_time='23:10')
        self.assertTrue(self.s.is_time_in_routine(RealDateTime(2026, 12, 26, 12), r))

if __name__ == '__main__':
    unittest.main()
