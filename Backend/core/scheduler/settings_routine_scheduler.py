#!/usr/bin/env python3
"""
Settings Routine Scheduler - Agendador programado para troca de ServerSettings.ini
"""

import os
import hashlib
import base64
import tempfile
import json
import time
import shutil
import threading
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional
from utils.logger import StructuredLogger

def normalize_event_notifications(value):
    """Validate only the optional notification settings; old events stay silent."""
    if not isinstance(value, dict):
        raise ValueError("Notificações: objeto inválido.")
    enabled = value.get("enabled", False)
    interval = value.get("interval_minutes", 60)
    if type(enabled) is not bool or type(interval) is not int or not 1 <= interval <= 1440:
        raise ValueError("Notificações: intervalo deve ser um inteiro entre 1 e 1440 minutos.")
    result = {"enabled": enabled, "interval_minutes": interval}
    for key in ("start_message", "repeat_message", "end_message"):
        message = value.get(key, "")
        if not isinstance(message, str) or len(message) > 240 or any(ord(c) < 32 or ord(c) == 127 for c in message):
            raise ValueError("Notificações: mensagens de até 240 caracteres, sem quebras de linha.")
        result[key] = message.strip()
    return result


class EventNotificationSender:
    """Use the existing RCON queue, not the shared Notifications.json file."""
    def __init__(self, queue, db_path, logger):
        self.queue, self.db_path, self.logger = queue, db_path, logger

    def __call__(self, message, valid):
        import unicodedata
        from utils.restart_guard import is_restart_active
        from utils.rcon_client import load_rcon_config_from_file
        if not load_rcon_config_from_file(self.queue.config_path).get("enabled", False):
            self.logger.warn("Notificação de evento ignorada: RCON desativado.")
            return
        if is_restart_active() or self.queue.is_circuit_open()[0]:
            self.logger.warn("Notificação de evento ignorada: RCON/restart indisponível.")
            return
        message = message.replace("\u2013", "-").replace("\u2014", "-")
        message = message.replace('"', "'").replace(chr(92), "/")
        message = unicodedata.normalize("NFKD", message).encode("ascii", "ignore").decode("ascii")
        message = "".join(ch for ch in message if 32 <= ord(ch) <= 126).strip()

        if not message:
            return

        expires = time.monotonic() + 45
        self.queue.enqueue_command(
            f"Announce {message}", delay_after=0.05,
            priority=10, origin="SETTINGS_EVENT",
            should_send=lambda: time.monotonic() < expires and valid() and not is_restart_active()
                and not self.queue.is_circuit_open()[0],
        )


class SettingsRoutineScheduler:
    """Agendador de arquivos de configuração ServerSettings.ini"""

    def __init__(self, config: Dict[str, Any], path_helper: Any, logger: Optional[StructuredLogger] = None):
        self.config = config
        self.path_helper = path_helper
        self.logger = logger or StructuredLogger()
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.lock = threading.RLock()
        
        # Estado em memória do ID da rotina ativa
        self.active_routine_id: Optional[str] = None
        self.last_check_time: float = 0.0
        self.last_error: Optional[str] = None

        # Diretórios e caminhos
        self.data_dir = self._get_data_dir()
        self.presets_dir = self.data_dir / "server_settings_presets"
        self.routines_file = self.data_dir / "settings_routines.json"
        self.backup_dir = self.data_dir / "backups" / "server_settings"
        self.state_file = self.backup_dir / "active_event.json"
        self.notification_file = self.backup_dir / "event_notifications.json"
        self.notification_sender = None
        self._notification_epoch = 0
        self._notification_active_target = None

        # Executar auto-setup
        self._ensure_setup()

    def _get_data_dir(self) -> Path:
        """Obter diretório de dados"""
        # Tentar obter do path_helper
        if self.path_helper:
            try:
                return Path(self.path_helper.get_application_path("data_directory", "data"))
            except Exception:
                pass
        return Path("data")

    def _get_scum_settings_file(self) -> Optional[Path]:
        """Obter o caminho do ServerSettings.ini oficial do SCUM"""
        if self.path_helper:
            try:
                config_dir = self.path_helper.get_scum_server_path("config_directory")
                if config_dir:
                    return Path(config_dir) / "ServerSettings.ini"
            except Exception as e:
                self.logger.error(f"Erro ao obter caminho do ServerSettings.ini do SCUM: {e}")
        return None

    def _ensure_setup(self):
        """Auto-setup silencioso: criar diretórios e arquivos necessários"""
        try:
            # 1. Garantir pasta de presets
            self.presets_dir.mkdir(parents=True, exist_ok=True)

            # Não criar ou sobrescrever a configuração padrão sem validar o estado.
            self.backup_dir.mkdir(parents=True, exist_ok=True)

            # 3. Garantir arquivo de rotinas vazio
            if not self.routines_file.exists():
                try:
                    with open(self.routines_file, "w", encoding="utf-8") as f:
                        json.dump([], f, indent=2, ensure_ascii=False)
                    self.logger.info(f"Arquivo de rotinas de configurações criado: {self.routines_file}")
                except Exception as e:
                    self.logger.error(f"Erro ao criar arquivo de rotinas: {e}")

            # 4. Garantir chave no config.json
            if "settings_scheduler" not in self.config:
                self.config["settings_scheduler"] = {"enabled": False}
                self._save_config_file()

        except Exception as e:
            self.logger.error(f"Erro no auto-setup do SettingsRoutineScheduler: {e}")

    def _save_config_file(self):
        """Salvar configuração global no config.json"""
        try:
            config_path = self.data_dir / "config.json"
            # Fazer cópia limpa para salvar
            config_to_save = {}
            if config_path.exists():
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        config_to_save = json.load(f)
                except Exception:
                    config_to_save = self.config.copy()
            
            config_to_save["settings_scheduler"] = self.config.get("settings_scheduler", {"enabled": False})
            
            self._atomic_write(config_path, json.dumps(config_to_save, indent=2, ensure_ascii=False).encode("utf-8"))
        except Exception as e:
            self.logger.error(f"Erro ao salvar config.json: {e}")

    def load_routines(self) -> List[Dict[str, Any]]:
        """Carregar rotinas do arquivo JSON"""
        with self.lock:
            if not self.routines_file.exists():
                return []
            try:
                with open(self.routines_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                self.logger.error(f"Erro ao ler rotinas do arquivo JSON: {e}")
                return []

    def save_routines(self, routines: List[Dict[str, Any]]) -> bool:
        """Salvar rotinas no arquivo JSON"""
        with self.lock:
            try:
                self._atomic_write(self.routines_file, json.dumps(routines, indent=2, ensure_ascii=False).encode("utf-8"))
                return True
            except Exception as e:
                self.logger.error(f"Erro ao salvar rotinas no arquivo JSON: {e}")
                return False

    def is_enabled(self) -> bool:
        """Verificar se o agendador está habilitado globalmente"""
        return self.config.get("settings_scheduler", {}).get("enabled", False)

    def set_enabled(self, enabled: bool):
        """Habilitar ou desabilitar o agendador globalmente"""
        with self.lock:
            if "settings_scheduler" not in self.config:
                self.config["settings_scheduler"] = {}
            self.config["settings_scheduler"]["enabled"] = enabled
            self._save_config_file()
            self.logger.info(f"Agendador de configurações global {'HABILITADO' if enabled else 'DESABILITADO'}")
            self.reconcile()

    def start(self):
        """Iniciar a thread do agendador"""
        with self.lock:
            if self.running:
                return
            self.running = True
            self.thread = threading.Thread(target=self._run_loop, name="SettingsSchedulerThread", daemon=True)
            self.thread.start()
            self.logger.info("Agendador de ServerSettings iniciado com sucesso")

        # Reconciliar o estado atual imediatamente no startup
        self.reconcile()

    def stop(self):
        """Parar a thread do agendador"""
        with self.lock:
            if not self.running:
                return
            self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)
        self.logger.info("Agendador de ServerSettings parado")

    def _run_loop(self):
        """Loop principal de verificação"""
        while self.running:
            try:
                self.reconcile()
            except Exception as e:
                self.logger.error(f"Erro no loop de reconciliação do agendador de config: {e}")
            
            # Aguardar 60 segundos antes de verificar novamente
            time.sleep(60)

    def is_time_in_routine(self, now: datetime, routine: Dict[str, Any]) -> bool:
        """
        Verifica se a data/hora fornecida está dentro da janela da rotina
        Suporta eventos que cruzam a meia-noite (overnight)
        """
        if not routine.get("enabled", True):
            return False

        days = routine.get("days_of_week", [])
        if not days:
            return False

        start_str = routine.get("start_time", "")
        end_str = routine.get("end_time", "")
        if not start_str or not end_str:
            return False

        try:
            sh, sm = map(int, start_str.split(":"))
            eh, em = map(int, end_str.split(":"))
        except ValueError:
            return False

        today_weekday = now.weekday()

        # Caso 1: Verifica se começou HOJE
        if today_weekday in days:
            today_start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
            if (sh, sm) <= (eh, em):
                today_end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
                if today_start <= now < today_end:
                    return True
            else:
                # Cruza a meia-noite (overnight)
                today_end = (now + timedelta(days=1)).replace(hour=eh, minute=em, second=0, microsecond=0)
                if today_start <= now < today_end:
                    return True

        # Caso 2: Verifica se começou ONTEM (para eventos que cruzam a meia-noite)
        yesterday_weekday = (today_weekday - 1) % 7
        if yesterday_weekday in days:
            if (sh, sm) > (eh, em):  # Apenas se cruzar a meia-noite
                yesterday_start = (now - timedelta(days=1)).replace(hour=sh, minute=sm, second=0, microsecond=0)
                yesterday_end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
                if yesterday_start <= now < yesterday_end:
                    return True

        return False

    @staticmethod
    def _atomic_write(path: Path, data: bytes):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".ssm-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @staticmethod
    def _digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def _live(self):
        path = self._get_scum_settings_file()
        if not path or not path.is_file():
            raise RuntimeError("ServerSettings.ini não encontrado; nenhuma alteração aplicada.")
        data = path.read_bytes()
        if not data.strip():
            raise RuntimeError("ServerSettings.ini vazio; nenhuma alteração aplicada.")
        return path, data

    def _read_state(self):
        if not self.state_file.exists():
            return None
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        normal = base64.b64decode(state["normal"], validate=True)
        if not normal.strip() or self._digest(normal) != state["sha256"] or not state["routine_id"]:
            raise RuntimeError("Backup de evento inválido. Restauração automática bloqueada.")
        if not isinstance(state["live_path"], str):
            raise RuntimeError("Caminho do backup de evento inválido.")
        return state, normal

    def _matches_event(self, data):
        # Uma instalação antiga pode ter sido atualizada durante um evento.
        # Não assumir que um preset de evento já aplicado é a configuração normal.
        for p in self.presets_dir.glob("*.ini"):
            if p.name.lower() != "default.ini" and p.read_bytes() == data:
                return True
        return False

    def _capture_daily(self, data, now):
        path = self.backup_dir / f"daily-{now.date().isoformat()}.ini"
        if not path.exists():
            self._atomic_write(path, data)
            self.logger.info("Backup diário de ServerSettings.ini criado.")

    def _valid_preset(self, name):
        if not isinstance(name, str) or not name.lower().endswith(".ini") or name.lower() == "default.ini" or Path(name).name != name or "/" in name or chr(92) in name:
            raise RuntimeError("Preset de evento inválido ou reservado.")
        path = self.presets_dir / name
        if not path.is_file() or path.is_symlink():
            raise RuntimeError("Preset de evento não encontrado.")
        data = path.read_bytes()
        if not data.strip():
            raise RuntimeError("Preset de evento vazio.")
        return data

    def _target_routine(self, now):
        # Falhas de leitura não devem ser confundidas com uma lista vazia.
        routines = json.loads(self.routines_file.read_text(encoding="utf-8"))
        if not isinstance(routines, list) or any(not isinstance(r, dict) for r in routines):
            raise RuntimeError("Arquivo de rotinas inválido.")
        return next((r for r in routines if self.is_time_in_routine(now, r)), None) if self.is_enabled() else None

    def _event_notifications(self, target, now, occurrence):
        """Persist each attempted notification before dispatch; never block restoration."""
        self._notification_active_target = target
        if self.notification_sender is None:
            return
        try:
            old = None
            if self.notification_file.exists():
                old = json.loads(self.notification_file.read_text(encoding="utf-8"))
                if not isinstance(old, dict) or not isinstance(old.get("key"), list):
                    raise ValueError("Estado de notificações inválido.")
            settings = normalize_event_notifications(target.get("notifications", {})) if target else None
            key = [target["id"], occurrence] if target else None
            if old and old["key"] != key:
                # Reserve removal before dispatch, so a backend restart never repeats the end.
                self.notification_file.unlink()
                self._notification_epoch += 1
                previous = normalize_event_notifications(old)
                if previous["enabled"] and previous["end_message"]:
                    self._dispatch_event_message(previous["end_message"], lambda: self.running and not self.last_error)
                old = None
            if target is None:
                return
            if not settings["enabled"]:
                if old:
                    self.notification_file.unlink()
                    self._notification_epoch += 1
                return
            def persist(record):
                self._atomic_write(self.notification_file, json.dumps(record, ensure_ascii=False).encode("utf-8"))
            if not old:
                record = dict(settings, key=key, last_attempt=now.isoformat())
                persist(record)
                self._dispatch_active_message(settings["start_message"], target)
                return
            # Changes to an active event update its future reminders without repeating its start.
            if any(old.get(k) != v for k, v in settings.items()):
                old.update(settings)
                persist(old)
                self._notification_epoch += 1
            elapsed = (now - datetime.fromisoformat(old["last_attempt"])).total_seconds()
            if elapsed >= settings["interval_minutes"] * 60:
                old["last_attempt"] = now.isoformat()
                persist(old)
                self._dispatch_active_message(settings["repeat_message"], target)
        except Exception as e:
            self._notification_epoch += 1
            self.logger.error(f"Notificações de evento: {e}")

    def _dispatch_event_message(self, message, valid):
        if not message:
            return
        try:
            self.notification_sender(message, valid)
        except Exception as e:
            self.logger.error(f"Falha no envio de notificação de evento: {e}")

    def _dispatch_active_message(self, message, target):
        epoch = self._notification_epoch
        def valid():
            latest = self._notification_active_target
            return (self._notification_epoch == epoch and self.running and not self.last_error
                    and self.active_routine_id == target["id"] and self.is_enabled()
                    and latest is not None and latest["id"] == target["id"]
                    and self.is_time_in_routine(datetime.now(), latest))
        self._dispatch_event_message(message, valid)

    def reconcile(self):
        """Capturar configuração imediatamente antes do evento e restaurar somente essa cópia."""
        with self.lock:
            try:
                now = datetime.now()
                current = self._read_state()
                self.active_routine_id = current[0]["routine_id"] if current else None
                target = self._target_routine(now)
                path, live = self._live()
                if current:
                    state, normal = current
                    if state["live_path"] != str(path.resolve()):
                        raise RuntimeError("Caminho do servidor mudou durante evento; restauração bloqueada.")
                    if not target:
                        self._atomic_write(path, normal)
                        if path.read_bytes() != normal:
                            raise RuntimeError("Falha na verificação da restauração.")
                        self.state_file.unlink()
                        self.active_routine_id = None
                        self.logger.info("Configuração anterior ao evento restaurada com sucesso.")
                        self._capture_daily(normal, now)
                        self.last_error = None
                        self._event_notifications(None, now, None)
                    else:
                        preset = self._valid_preset(target["preset_file"])
                        if state["routine_id"] != target["id"]:
                            state["routine_id"] = target["id"]
                            # Persiste antes de aplicar, inclusive em transições entre eventos.
                            self._atomic_write(self.state_file, json.dumps(state).encode("utf-8"))
                        if live != preset:
                            self._atomic_write(path, preset)
                        self.active_routine_id = target["id"]
                        if path.read_bytes() != preset:
                            raise RuntimeError("Falha na verificação do preset.")
                        self.last_error = None
                        self._event_notifications(target, now, state["captured_at"])
                else:
                    if self._matches_event(live):
                        raise RuntimeError("Arquivo atual coincide com um preset de evento e não há backup de restauração ativo. Confirme a configuração normal antes de continuar.")
                    self._capture_daily(live, now)
                    default = self.presets_dir / "default.ini"
                    if not default.exists():
                        self._atomic_write(default, live)
                    if target:
                        preset = self._valid_preset(target["preset_file"])
                        stamp = now.strftime("%Y%m%d-%H%M%S-%f")
                        self._atomic_write(self.backup_dir / f"before-event-{stamp}.ini", live)
                        state = {"routine_id": target["id"], "normal": base64.b64encode(live).decode("ascii"),
                                 "sha256": self._digest(live), "captured_at": now.isoformat(),
                                 "live_path": str(path.resolve())}
                        self._atomic_write(self.state_file, json.dumps(state).encode("utf-8"))
                        self.active_routine_id = target["id"]
                        self._atomic_write(path, preset)
                        self.logger.info("Evento aplicado após backup da configuração normal.")
                        if path.read_bytes() != preset:
                            raise RuntimeError("Falha na verificação do preset.")
                        self.last_error = None
                        self._event_notifications(target, now, state["captured_at"])
                    else:
                        self.last_error = None
                        self._event_notifications(None, now, None)
                self.last_error = None
            except Exception as e:
                message = str(e)
                self._notification_epoch += 1
                if message != self.last_error:
                    self.logger.error(f"Hot-Swap protegido: {message}")
                self.last_error = message

    def backup_status(self):
        with self.lock:
            status = {"state": "unknown", "default_modified_at": None, "daily_modified_at": None,
                      "event_backup_at": None, "can_update": False, "error": self.last_error}
            try:
                current = self._read_state()
                path, live = self._live()
                default = self.presets_dir / "default.ini"
                daily = sorted(self.backup_dir.glob("daily-*.ini"))
                if daily:
                    status["daily_modified_at"] = datetime.fromtimestamp(daily[-1].stat().st_mtime).isoformat()
                if default.exists():
                    status["default_modified_at"] = datetime.fromtimestamp(default.stat().st_mtime).isoformat()
                if current:
                    status.update(state="active", event_backup_at=current[0]["captured_at"])
                elif self._target_routine(datetime.now()) or self._matches_event(live):
                    status["state"] = "blocked"
                else:
                    status.update(state="synced" if default.exists() and self._digest(default.read_bytes()) == self._digest(live) else "different",
                                  can_update=True)
            except Exception as e:
                status["error"] = str(e)
            return status

    def update_default_backup(self):
        with self.lock:
            try:
                if not self.backup_status()["can_update"]:
                    raise RuntimeError("Atualização do padrão bloqueada: evento ativo ou estado desconhecido.")
                _, data = self._live()
                if self._matches_event(data):
                    raise RuntimeError("Arquivo atual coincide com preset de evento.")
                default = self.presets_dir / "default.ini"
                if default.exists():
                    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                    self._atomic_write(self.backup_dir / f"previous-default-{stamp}.ini", default.read_bytes())
                self._atomic_write(default, data)
                self._capture_daily(data, datetime.now())
                return {"success": True, "backup": self.backup_status()}
            except Exception as e:
                return {"success": False, "error": str(e)}

    def get_presets(self) -> List[Dict[str, Any]]:
        """Listar todos os presets de configuração na pasta de presets"""
        presets = []
        try:
            for item in self.presets_dir.glob("*.ini"):
                stat = item.stat()
                presets.append({
                    "name": item.name,
                    "size_bytes": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat()
                })
        except Exception as e:
            self.logger.error(f"Erro ao listar presets: {e}")
        return presets

    def upload_preset(self, file_content: bytes, name: str) -> Dict[str, Any]:
        """Salvar um novo preset enviado pelo usuário"""
        # Sanitizar nome
        name = name.strip()
        if not name.lower().endswith(".ini"):
            name += ".ini"
        
        # Impedir caracteres ilegais para segurança de arquivos
        name = "".join(c for c in name if c.isalnum() or c in (".", "-", "_"))
        if name.lower() in ("", ".ini", "default.ini"):
            return {"success": False, "error": "Nome de preset inválido"}

        preset_path = self.presets_dir / name
        try:
            with self.lock:
                self._atomic_write(preset_path, file_content)
            self.logger.info(f"Novo preset '{name}' salvo via upload")
            return {"success": True, "name": name}
        except Exception as e:
            self.logger.error(f"Erro ao salvar preset '{name}' via upload: {e}")
            return {"success": False, "error": str(e)}

    def delete_preset(self, name: str) -> Dict[str, Any]:
        """Remover um preset físico da pasta"""
        name = os.path.basename(name)
        if name.lower() == "default.ini":
            return {"success": False, "error": "O preset padrão (default.ini) não pode ser excluído"}

        preset_path = self.presets_dir / name
        if not preset_path.exists():
            return {"success": False, "error": "Preset não encontrado"}

        try:
            preset_path.unlink()
            self.logger.info(f"Preset '{name}' excluído com sucesso")
            return {"success": True}
        except Exception as e:
            self.logger.error(f"Erro ao excluir preset '{name}': {e}")
            return {"success": False, "error": str(e)}

    def clone_current_as_preset(self, name: str) -> Dict[str, Any]:
        """Clonar o ServerSettings.ini oficial atual do jogo como um preset"""
        scum_settings = self._get_scum_settings_file()
        if not scum_settings or not scum_settings.exists():
            return {"success": False, "error": "ServerSettings.ini oficial do jogo não encontrado para clonar"}

        name = name.strip()
        if not name.lower().endswith(".ini"):
            name += ".ini"
        name = "".join(c for c in name if c.isalnum() or c in (".", "-", "_"))
        if name.lower() in ("", ".ini", "default.ini"):
            return {"success": False, "error": "Nome de preset inválido"}

        preset_path = self.presets_dir / name
        try:
            shutil.copy2(scum_settings, preset_path)
            self.logger.info(f"ServerSettings.ini oficial clonado como preset: {name}")
            return {"success": True, "name": name}
        except Exception as e:
            self.logger.error(f"Erro ao clonar ServerSettings.ini atual para preset '{name}': {e}")
            return {"success": False, "error": str(e)}
