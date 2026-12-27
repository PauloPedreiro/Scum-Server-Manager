"""Kill feed regression tests. No real database, Discord or RCON calls."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch
from contextlib import nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import requests
except ImportError:
    sys.modules["requests"] = ModuleType("requests")
from importlib.util import spec_from_file_location, module_from_spec
spec = spec_from_file_location("kill_feed_under_test", Path(__file__).resolve().parents[1] / "core/logs/kill_processor.py")
module = module_from_spec(spec)
spec.loader.exec_module(module)
KillProcessor, DatabaseConnector = module.KillProcessor, module.DatabaseConnector


class KillFeedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.cfg = dict(enabled=True, mode="announce", npc_enabled=True, pvp_enabled=False)
        self.save()
        self.q = Mock()
        self.q.is_circuit_open.return_value = (False, 0)
        self.restart = Mock(return_value=False)
        qmodule = ModuleType("core.rcon_queue_manager")
        qmodule.RconQueueManager = Mock()
        qmodule.RconQueueManager.get_instance.return_value = self.q
        rmodule = ModuleType("utils.rcon_client")
        rmodule.load_rcon_config_from_file = Mock(return_value={"enabled": True})
        gmodule = ModuleType("utils.restart_guard")
        gmodule.is_restart_active = self.restart
        self.modules = patch.dict(sys.modules, {
            "core.rcon_queue_manager": qmodule,
            "utils.rcon_client": rmodule,
            "utils.restart_guard": gmodule,
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.processor = KillProcessor.__new__(KillProcessor)
        self.processor.config = {}
        self.processor.config_path = str(self.config_path)
        self.processor.db_manager = Mock()
        self.processor._get_random_kill_phrase = Mock(return_value="Teste")
        self.event = dict(event_type="kill", killer_is_npc=True, killer_profile_name="Bot",
                          victim_name="João", weapon="Weapon_Hunter85_V2_C", distance=5.75,
                          timestamp=datetime.now(timezone.utc).isoformat())

    def save(self):
        self.config_path.write_text(json.dumps({"kill_feed": self.cfg}), encoding="utf-8")

    def send(self):
        self.processor._send_in_game_feed(self.event)

    def test_npc_announce_and_ascii(self):
        self.send()
        self.q.enqueue_command.assert_called_once()
        args, kw = self.q.enqueue_command.call_args
        self.assertEqual(args[0], "Announce Joao foi morto por NPC Pro Player (Hunter85_V2 - 5.8m)")
        self.assertTrue(kw["should_send"]())
        self.cfg["npc_enabled"] = False
        self.save()
        self.assertFalse(kw["should_send"]())

    def test_npc_chat_only_valid_recipients(self):
        self.cfg.update(mode="chat", chat_type=4, npc_message_template="{victim}: {weapon}")
        self.save()
        conn = Mock()
        conn.cursor().fetchall.return_value = [("00000000000000001",), ("invalid",)]
        with patch.object(DatabaseConnector, "get_connection", return_value=nullcontext(conn)):
            self.send()
        self.q.enqueue_command.assert_called_once()
        self.assertEqual(self.q.enqueue_command.call_args.args[0],
                         'SendChat 4 "Joao: Hunter85_V2" 00000000000000001')

    def test_disabled_and_hidden(self):
        for changes in ({"npc_enabled": False}, {"enabled": False}, {"mode": "hidden"}):
            self.cfg = dict(enabled=True, mode="announce", npc_enabled=True)
            self.cfg.update(changes)
            self.save()
            self.send()
        self.q.enqueue_command.assert_not_called()

    def test_pvp_legacy_default_and_opt_out(self):
        self.event["killer_is_npc"] = False
        self.cfg = dict(enabled=True, mode="announce")
        self.save()
        self.send()
        self.q.enqueue_command.assert_called_once()
        self.q.reset_mock()
        self.cfg["pvp_enabled"] = False
        self.save()
        self.send()
        self.q.enqueue_command.assert_not_called()

    def test_npc_default_opt_in(self):
        del self.cfg["npc_enabled"]
        self.save()
        self.send()
        self.q.enqueue_command.assert_not_called()

    def test_no_old_events_or_suicide(self):
        self.event["timestamp"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.send()
        self.event["event_type"] = "suicide"
        self.event["timestamp"] = datetime.now(timezone.utc).isoformat()
        self.send()
        self.q.enqueue_command.assert_not_called()

    def test_restart_guard(self):
        self.restart.return_value = True
        self.send()
        self.q.enqueue_command.assert_not_called()

    def test_npc_flag_survives_missing_json_id(self):
        result = self.processor._enrich_kill_data(self.event, {"Killer": {"ServerLocation": {}}})
        self.assertTrue(result["killer_is_npc"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
