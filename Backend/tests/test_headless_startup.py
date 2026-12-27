"""Headless startup: no real SCUM, Flask or RCON connections."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gui.headless_runner import serve_existing_backend


class HeadlessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.stop = self.data / "headless-backend.stop"
        self.config = {"api": {"host": "127.0.0.1", "port": 3000}}
        (self.data / "config.json").write_text(json.dumps(self.config), encoding="utf-8")
        self.main = SimpleNamespace(DATA_DIR=self.data, app=object(), config=self.config,
                                    init_components=Mock(), schedule_initial_syncs=Mock(),
                                    cleanup_components=Mock())
        self.server = Mock()
        self.server.handle_request.side_effect = lambda: self.stop.touch()
        self.bind = Mock(return_value=self.server)

    def run_backend(self):
        serve_existing_backend(self.main, self.bind, self.stop)

    def test_normal_start_and_graceful_stop(self):
        self.run_backend()
        self.bind.assert_called_once_with("127.0.0.1", 3000, self.main.app, threaded=True)
        self.main.init_components.assert_called_once_with(allow_gui_call=True)
        self.main.schedule_initial_syncs.assert_called_once()
        self.server.handle_request.assert_called_once()
        self.server.server_close.assert_called_once()
        self.main.cleanup_components.assert_called_once()
        self.assertFalse(self.stop.exists())

    def test_port_in_use_never_starts_workers(self):
        self.bind.side_effect = OSError("port in use")
        with self.assertRaises(OSError):
            self.run_backend()
        self.main.init_components.assert_not_called()

    def test_initialization_error_never_serves(self):
        self.main.init_components.side_effect = RuntimeError("init failed")
        with self.assertRaises(RuntimeError):
            self.run_backend()
        self.server.handle_request.assert_not_called()
        self.server.server_close.assert_called_once()
        self.main.cleanup_components.assert_called_once()

    def test_changed_api_address_never_serves(self):
        self.main.config = {"api": {"host": "127.0.0.1", "port": 3001}}
        with self.assertRaises(RuntimeError):
            self.run_backend()
        self.server.handle_request.assert_not_called()
        self.main.cleanup_components.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
