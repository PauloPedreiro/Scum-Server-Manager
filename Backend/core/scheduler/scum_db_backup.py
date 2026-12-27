"""Opt-in, consistent daily backups of the live SCUM SQLite database.

Only the destination is written. SQLite's online backup API includes committed
WAL data. Never use immutable=1 on the source, copy raw live files, or restore
automatically. The runtime controls this separate job via scum_db_backup.json.
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from utils.restart_guard import is_restart_active

FORMAT = "ssm-scum-db-backup-v1"
NAME = re.compile(r"daily-(\d{4}-\d{2}-\d{2})-\d{6}-[0-9a-f]{8}$")
REQUIRED_TABLES = {"user_profile", "entity"}


def sha256(path, cancelled=lambda: False):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            if cancelled():
                raise InterruptedError("Verificacao de hash interrompida")
            digest.update(block)
    return digest.hexdigest()


def write_json(path, value):
    with path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_options(path):
    if not path.exists():
        return None
    options = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(options, dict) or type(options.get("enabled", False)) is not bool:
        raise ValueError("enabled deve ser booleano")
    if not options.get("enabled"):
        return None
    daily_time = options.get("daily_time", "03:15")
    if not isinstance(daily_time, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", daily_time):
        raise ValueError("daily_time deve ser HH:mm")
    keep = options.get("keep_copies", 14)
    if type(keep) is not int or not 2 <= keep <= 365:
        raise ValueError("keep_copies deve ser inteiro de 2 a 365")
    target = options.get("destination")
    if not isinstance(target, str) or not Path(target).is_absolute():
        raise ValueError("destination deve ser caminho absoluto privado")
    return Path(target), daily_time, keep


def near_restart(now, config):
    scheduler = config.get("scheduler", {})
    if not scheduler.get("enabled", True):
        return False
    for value in scheduler.get("restart_times", []):
        try:
            hh, mm = map(int, value.split(":")[:2])
            if not (0 <= hh < 24 and 0 <= mm < 60):
                raise ValueError()
        except (ValueError, AttributeError, TypeError):
            # Fail closed for a malformed configured restart clock.
            raise ValueError("restart_times invalido")
        at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if any(abs((at + timedelta(days=delta) - now).total_seconds()) <= 600 for delta in (-1, 0, 1)):
            return True
    return False


def check_layout(folder, source):
    """Only recognize self-contained, verified-format snapshots, not other files."""
    if folder.is_symlink() or not folder.is_dir() or not NAME.fullmatch(folder.name):
        return None
    try:
        if {p.name for p in folder.iterdir()} != {"SCUM.db", "manifest.json"}:
            return None
        db, manifest = folder / "SCUM.db", folder / "manifest.json"
        if any(p.is_symlink() or not p.is_file() for p in (db, manifest)):
            return None
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        if (meta.get("format") != FORMAT or meta.get("integrity_check") != "ok"
            or os.path.normcase(meta.get("source", "")) != os.path.normcase(str(source))
            or meta.get("date") != NAME.fullmatch(folder.name).group(1)
            or meta.get("size_bytes") != db.stat().st_size
            or not re.fullmatch(r"[0-9a-f]{64}", meta.get("sha256", ""))):
            return None
        return meta
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def valid_snapshot(folder, source, cancelled=lambda: False):
    meta = check_layout(folder, source)
    return bool(meta and sha256(folder / "SCUM.db", cancelled) == meta["sha256"])


def publish_backup(source, destination, now, cancelled, *, timeout=120, min_free=1024**3):
    """Publish a directory containing only a standalone DB and its manifest."""
    source = Path(source)
    if source.name.lower() != "scum.db" or not source.is_file():
        raise ValueError("SCUM.db original ausente ou caminho incorreto")
    source = source.resolve(strict=True)
    destination = Path(destination).resolve()
    # Do not write anything into the source database tree / SaveFiles directory.
    if destination == source.parent or source.parent in destination.parents:
        raise ValueError("Destino de backup nao pode ficar dentro da pasta do banco original")
    if not source.stat().st_size:
        raise ValueError("SCUM.db vazio")
    if cancelled():
        raise InterruptedError("Backup adiado: reinicio ou encerramento")
    destination.mkdir(parents=True, exist_ok=True)
    wal = Path(str(source) + "-wal")
    wal_bytes = wal.stat().st_size if wal.exists() else 0
    if shutil.disk_usage(destination).free < max(min_free, 2 * (source.stat().st_size + wal_bytes) + 128 * 1024**2):
        raise OSError("Espaco insuficiente para backup seguro")
    staging = Path(tempfile.mkdtemp(prefix=".ssm-db-partial-", dir=destination))
    deadline = time.monotonic() + timeout

    def check():
        if cancelled() or time.monotonic() >= deadline:
            raise InterruptedError("Backup cancelado por restart/stop/tempo limite")

    def progress(status, remaining, total):
        check()

    try:
        db = staging / "SCUM.db"
        # Do not set journal mode, checkpoint or run SQL writes against source.
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as src:
            with closing(sqlite3.connect(db, timeout=1.0)) as dst:
                src.backup(dst, pages=128, progress=progress, sleep=0.1)
                dst.commit()
                if dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "delete":
                    raise RuntimeError("Nao foi possivel tornar a copia independente do WAL")
        check()
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as conn:
            conn.set_progress_handler(lambda: int(cancelled() or time.monotonic() >= deadline), 10000)
            tables = {name.lower() for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not REQUIRED_TABLES.issubset(tables):
                raise ValueError("Banco nao possui tabelas essenciais do SCUM")
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("PRAGMA integrity_check falhou")
        check()
        if {p.name for p in staging.iterdir()} != {"SCUM.db"}:
            raise RuntimeError("Copia depende de arquivos auxiliares SQLite")
        # Flush the standalone database before publishing.
        with db.open("r+b") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        digest = sha256(db, lambda: cancelled() or time.monotonic() >= deadline)
        check()
        meta = {"format": FORMAT, "source": str(source), "date": now.date().isoformat(),
                "created_local": datetime.now().astimezone().isoformat(),
                "size_bytes": db.stat().st_size, "sha256": digest, "integrity_check": "ok"}
        write_json(staging / "manifest.json", meta)
        final = destination / f"daily-{now:%Y-%m-%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
        check()
        staging.rename(final)  # Same-volume publication; never replace existing snapshots.
        return final
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def prune_backups(destination, source, keep, logger, *, cancelled=lambda: False):
    """Prune only exact-format, hash-checked copies after creating a good new copy."""
    valid = []
    for folder in sorted(destination.iterdir(), reverse=True):
        if cancelled():
            return
        try:
            if valid_snapshot(folder, source, cancelled):
                valid.append(folder)
        except OSError as exc:
            logger.warn(f"[SCUM DB BACKUP] Copia preservada: {exc}")
    for folder in valid[keep:]:
        if cancelled():
            return
        # Recognized files only. No recursive deletion of published folders.
        if valid_snapshot(folder, source, cancelled):
            try:
                (folder / "SCUM.db").unlink()
                (folder / "manifest.json").unlink()
                folder.rmdir()
                logger.info(f"[SCUM DB BACKUP] Retencao: {folder.name}")
            except OSError as exc:
                logger.warn(f"[SCUM DB BACKUP] Retencao incompleta: {exc}")


class ScumDbBackupScheduler:
    def __init__(self, source, data_dir, logger, *, restart_check=is_restart_active, clock=datetime.now):
        self.source = Path(source)
        self.data_dir = Path(data_dir)
        self.settings = self.data_dir / "scum_db_backup.json"
        self.status = self.data_dir / "scum_db_backup_status.json"
        self.logger = logger
        self.restart_check = restart_check
        self.clock = clock
        self.stop_event = threading.Event()
        self.thread = None
        self.last_key = None
        self.last_wait_key = None
        self.last_error = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="SCUM-DB-backup", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=8)
            if self.thread.is_alive():
                self.logger.warn("[SCUM DB BACKUP] Aguardando encerramento da copia; nenhuma nova sera iniciada.")

    def busy(self):
        return self.stop_event.is_set() or self.restart_check()

    def _status(self, state, **extra):
        # Status is private and advisory. An error must never invalidate a good backup.
        tmp = self.status.with_name(self.status.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            write_json(tmp, {"state": state, "updated_local": self.clock().astimezone().isoformat(), **extra})
            os.replace(tmp, self.status)
        except OSError as exc:
            self.logger.warn(f"[SCUM DB BACKUP] Status indisponivel: {exc}")
        finally:
            tmp.unlink(missing_ok=True)

    def tick(self):
        opts = read_options(self.settings)
        if not opts or self.busy():
            return
        destination, daily_time, keep = opts
        now = self.clock()
        config = json.loads((self.data_dir / "config.json").read_text(encoding="utf-8-sig"))
        if near_restart(now, config):
            return
        source = self.source.resolve(strict=True)
        key = (destination.resolve(), now.date(), source)
        if self.last_key == key or (self.last_wait_key == key and now.strftime("%H:%M") < daily_time):
            return
        # Only one valid snapshot per local calendar day; verify if already made.
        existing = sorted(destination.glob("daily-*"), reverse=True) if destination.is_dir() else []
        good = None
        for folder in existing:
            if self.busy():
                return
            if valid_snapshot(folder, source, self.busy):
                good = folder
                break
        if good:
            day = NAME.fullmatch(good.name).group(1)
            if day == now.date().isoformat():
                self.last_key = key
                self._status("ok", backup=str(good), verified_existing=True)
                return
            # After a long outage, catch up immediately; otherwise wait for the daily time.
            yesterday = (now.date() - timedelta(days=1)).isoformat()
            if day == yesterday and now.strftime("%H:%M") < daily_time:
                self.last_wait_key = key
                return
            if day > now.date().isoformat():
                raise ValueError("Backup no futuro: confira o relogio do Windows")
        # No previous valid snapshot -> first backup immediately, outside restart window.
        self._status("running")
        folder = publish_backup(source, destination, now, self.busy)
        self.last_key = key
        self._status("ok", backup=str(folder))
        self.logger.info(f"[SCUM DB BACKUP] Verificado: {folder}")
        prune_backups(destination, source, keep, self.logger, cancelled=self.busy)

    def _run(self):
        # Do not compete with startup synchronization.
        if self.stop_event.wait(60):
            return
        while not self.stop_event.is_set():
            try:
                self.tick()
                self.last_error = None
            except Exception as exc:
                msg = str(exc)
                self._status("error", error=msg)
                if msg != self.last_error:
                    self.logger.warn(f"[SCUM DB BACKUP] {msg}")
                    self.last_error = msg
            if self.stop_event.wait(300):
                break
