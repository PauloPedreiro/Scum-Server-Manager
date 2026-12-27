"""Opt-in background backend mode for Windows Task Scheduler.
Uses the same component initialization and license validation as the desktop.
"""
import json
import sys
import traceback
from pathlib import Path


def serve_existing_backend(main, make_server, stop_file):
    """Bind configured port before starting workers. Never start a second server."""
    config_path = main.DATA_DIR / "config.json"
    with config_path.open(encoding="utf-8-sig") as handle:
        api = json.load(handle).get("api", {})
    host, port = api.get("host", "127.0.0.1"), int(api.get("port", 3000))
    server = make_server(host, port, main.app, threaded=True)
    initialized = False
    try:
        # Explicit startup (not a GUI license-validation callback).
        # This is the same call made by the desktop's Start button.
        initialized = True
        main.init_components(allow_gui_call=True)
        configured = main.config.get("api", {})
        if (configured.get("host", "127.0.0.1"), int(configured.get("port", 3000))) != (host, port):
            raise RuntimeError("API address changed during startup; restart required")
        main.schedule_initial_syncs()
        print(f"SSM background backend listening on {host}:{port}", flush=True)
        server.timeout = 1
        while not stop_file.exists():
            server.handle_request()
    finally:
        server.server_close()
        if initialized:
            main.cleanup_components()
        stop_file.unlink(missing_ok=True)


def run_headless_mode():
    from utils.app_data_dir import get_runtime_data_dir
    from utils.single_instance import ensure_single_instance

    frozen = bool(getattr(sys, "frozen", False))
    root = Path(sys.executable).resolve().parent if frozen else Path(__file__).resolve().parents[1]
    data = get_runtime_data_dir(is_exe=frozen, exe_dir=root, project_root=root)
    if not all((data / name).is_file() for name in ("config.json", "webhooks.json", "SSM.db", "SSM_public.db")):
        return 2  # Never provision a new installation in unattended mode.

    locks = []
    try:
        # Share the original desktop mutex as well as the API mutex.
        for name in ("ssm_backend_gui", "ssm_backend_api"):
            lock = ensure_single_instance(name)
            if lock is None:
                return 3
            locks.append(lock)
        stop_file = data / "headless-backend.stop"
        stop_file.unlink(missing_ok=True)
        log_dir = data / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "headless-backend.log").open("a", encoding="utf-8", buffering=1) as stream:
            old_stdout, old_stderr = sys.stdout, sys.stderr
            sys.stdout = sys.stderr = stream
            try:
                import main
                from werkzeug.serving import make_server
                if main.DATA_DIR.resolve() != data.resolve():
                    raise RuntimeError("Unexpected runtime data directory")
                serve_existing_backend(main, make_server, stop_file)
                return 0
            except Exception:
                traceback.print_exc()
                return 1
            finally:
                sys.stdout, sys.stderr = old_stdout, old_stderr
    finally:
        for lock in reversed(locks):
            lock.release()
