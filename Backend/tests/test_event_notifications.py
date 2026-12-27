"""Event notification tests: temporary files, fake clock, no real RCON traffic."""
import unittest
from unittest.mock import Mock, patch
from datetime import datetime
from test_settings_backup import SchedulerTests, Clock, module, NORMAL, EVENT, EVENT2

class NotificationTests(SchedulerTests):
    def setUp(self):
        super().setUp()
        self.messages = []
        self.s.running = True
        self.s.notification_sender = lambda msg, guard: self.messages.append((msg, guard))
        self.routine["notifications"] = dict(enabled=True, interval_minutes=60,
            start_message="Inicio", repeat_message="Ativo", end_message="Fim")
        self.s.save_routines([self.routine])

    def restart_scheduler(self):
        self.s.running = False
        self.s = self.new_scheduler()
        self.s.running = True
        self.s.notification_sender = lambda msg, guard: self.messages.append((msg, guard))
        self.s.reconcile()

    def test_notification_lifecycle(self):
        self.start_event()
        self.assertEqual([x[0] for x in self.messages], ["Inicio"])
        self.assertTrue(self.messages[0][1]())
        self.s.reconcile()
        self.restart_scheduler()
        Clock.current = datetime(2026,12,25,1,0)
        self.s.reconcile()
        self.assertEqual(len(self.messages), 1)
        Clock.current = datetime(2026,12,25,1,1)
        self.s.reconcile()
        self.assertEqual([x[0] for x in self.messages], ["Inicio","Ativo"])
        self.restart_scheduler()
        self.assertEqual(len(self.messages), 2)
        self.end_event()
        self.assertEqual([x[0] for x in self.messages], ["Inicio","Ativo","Fim"])
        self.assertEqual(self.live.read_bytes(), NORMAL)
        self.assertFalse(self.messages[1][1]())
        self.restart_scheduler()
        self.assertEqual(len(self.messages), 3)

    def test_no_burst_after_downtime(self):
        self.start_event()
        Clock.current = datetime(2026,12,25,8,12)
        self.restart_scheduler()
        self.assertEqual([x[0] for x in self.messages], ["Inicio","Ativo"])

    def test_disabled_and_empty_messages(self):
        self.routine["notifications"]["enabled"] = False
        self.s.save_routines([self.routine])
        self.start_event()
        self.end_event()
        self.assertEqual(self.messages, [])
        self.assertEqual(self.live.read_bytes(), NORMAL)

    def test_notification_failure_does_not_block_restore(self):
        self.s.notification_sender = Mock(side_effect=RuntimeError("RCON unavailable"))
        self.start_event()
        self.end_event()
        self.assertEqual(self.live.read_bytes(), NORMAL)
        self.assertFalse(self.s.state_file.exists())

    def test_invalid_notification_settings_do_not_block_event(self):
        self.routine["notifications"]["interval_minutes"] = -1
        self.s.save_routines([self.routine])
        self.start_event()
        self.end_event()
        self.assertEqual(self.live.read_bytes(), NORMAL)
        self.assertFalse(self.messages)

    def test_disable_scheduler_ends_notifications(self):
        self.start_event()
        self.s.set_enabled(False)
        self.assertEqual([x[0] for x in self.messages], ["Inicio","Fim"])
        self.assertFalse(self.messages[0][1]())

    def test_transition(self):
        self.s.save_routines([dict(self.routine,end_time="12:00"),
            dict(self.routine,id="b",start_time="12:00",preset_file="event2.ini")])
        self.start_event()
        Clock.current = datetime(2026,12,25,12,0)
        self.s.reconcile()
        self.assertEqual([x[0] for x in self.messages], ["Inicio","Fim","Inicio"])
        self.assertEqual(self.live.read_bytes(), EVENT2)
        self.end_event()
        self.assertEqual(self.live.read_bytes(), NORMAL)

    def test_validation(self):
        for val in ({"enabled":"true"}, {"interval_minutes":True}, {"interval_minutes":0},
                    {"interval_minutes":1441}, {"start_message":"hello\nDestroyVehicle 1"},
                    {"repeat_message":"x"*241}):
            with self.assertRaises(ValueError):
                module.normalize_event_notifications(val)
        self.assertEqual(module.normalize_event_notifications({})["interval_minutes"],60)

    def test_sender_uses_broadcast_and_guard(self):
        q = Mock()
        q.is_circuit_open.return_value = (False, 0)
        q.config_path = str(self.data / "config.json")
        valid = Mock(return_value=True)
        sender = module.EventNotificationSender(q, None, self.logger)

        with patch("utils.rcon_client.load_rcon_config_from_file", return_value={"enabled": True}), patch("utils.restart_guard.is_restart_active", return_value=False):
            sender("Aten\u00e7\u00e3o! Avia\u00e7\u00e3o 5x est\u00e1 ativa!", valid)
            q.enqueue_command.assert_called_once()
            args, kwargs = q.enqueue_command.call_args
            self.assertEqual(args[0], "Announce Atencao! Aviacao 5x esta ativa!")
            self.assertTrue(kwargs["should_send"]())
            valid.return_value = False
            self.assertFalse(kwargs["should_send"]())
            sender("\U0001f680", valid)
            q.enqueue_command.assert_called_once()


# Only run the new methods here; the original backup suite is run independently.
if __name__ == "__main__":
    suite = unittest.TestSuite(NotificationTests(n) for n in (
        "test_notification_lifecycle", "test_no_burst_after_downtime", "test_disabled_and_empty_messages",
        "test_notification_failure_does_not_block_restore", "test_invalid_notification_settings_do_not_block_event",
        "test_disable_scheduler_ends_notifications", "test_transition", "test_validation", "test_sender_uses_broadcast_and_guard"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
