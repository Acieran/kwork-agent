"""Управление фоновым процессом: start/stop/restart/status + systemd-юнит.

Два режима, потому что среда бывает разной:
  * PID-супервизор — работает всегда, не требует systemd (в песочнице, в WSL,
    на машине без user-сессии);
  * systemd --user — правильный вариант для обычного десктопа/сервера:
    автозапуск, рестарт при падении, логи в journald.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .config import Config
from .db import DB
from .status import pid_alive, process_matches, snapshot

PROJECT_ROOT = Path(__file__).resolve().parent.parent

CONTAINER_HINT = (
    "внутри контейнера процессом управляет Docker: нужен restart policy и "
    "`docker compose logs`, а PID-супервизор только помешает. "
    "Команды `service start|stop|restart|install` здесь не применяются."
)


def in_container() -> bool:
    """Определяет контейнер. Env-переменная нужна для тестов и для exotic runtime."""
    if os.environ.get("KWORK_FORCE_CONTAINER") == "1":
        return True
    return Path("/.dockerenv").exists()


class ServiceError(RuntimeError):
    pass


class ServiceManager:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.root = config.root
        self.pid_path = config.data_dir / "kwork-agent.pid"
        self.log_path = self._resolve(str(config.get("service.log_path", "data/agent.log")))
        self.host = str(config.get("web.host", "127.0.0.1"))
        self.port = int(config.get("web.port", 8099))

    def _resolve(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.root / value

    # --- состояние ------------------------------------------------------
    def pid(self) -> int | None:
        if not self.pid_path.exists():
            return None
        try:
            pid = int(self.pid_path.read_text().strip())
        except (ValueError, OSError):
            return None
        if pid_alive(pid) and process_matches(pid):
            return pid
        return None

    def is_running(self) -> bool:
        return self.pid() is not None

    def port_open(self) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            return sock.connect_ex((self.host, self.port)) == 0

    def systemd_available(self) -> bool:
        """Не только наличие бинаря, но и живой user-bus.

        В песочницах и контейнерах `systemctl --user` обычно падает с
        «Failed to connect to bus», хотя socket на диске лежит — поэтому probe.
        """
        if shutil.which("systemctl") is None:
            return False
        try:
            proc = subprocess.run(  # noqa: S603
                ["systemctl", "--user", "is-system-running"],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        state = (proc.stdout or "").strip()
        return proc.returncode == 0 and state in {
            "running", "degraded", "starting", "initializing", "maintenance",
        }

    def systemd_unit_path(self) -> Path:
        return Path.home() / ".config" / "systemd" / "user" / "kwork-agent.service"

    # --- запуск/остановка ----------------------------------------------
    def start(self, *, wait: float = 15.0) -> tuple[bool, str]:
        if in_container():
            return False, CONTAINER_HINT
        pid = self.pid()
        if pid:
            return False, f"уже запущен (pid {pid})"
        if self.port_open():
            # Порт занят, а нашего PID нет: второй экземпляр не запускаем —
            # иначе он молча умрёт на bind и мы соврём про успешный старт.
            return False, (
                f"порт {self.port} уже занят другим процессом "
                f"(дашборд другого агента?) — смени web.port в config.toml"
            )
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        cmd = [
            sys.executable,
            "-m",
            "kwork_agent",
            "serve",
            "--dashboard",
        ]
        with self.log_path.open("ab") as log:
            process = subprocess.Popen(  # noqa: S603 - команда собрана из sys.executable
                cmd,
                cwd=str(PROJECT_ROOT),
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
        self.pid_path.write_text(str(process.pid))
        self.pid_path.chmod(0o644)

        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.pid_path.unlink(missing_ok=True)
                tail = self.logs(20)
                return False, f"процесс завершился при старте:\n{tail}"
            if self.port_open() and process.poll() is None:
                return True, f"запущен (pid {process.pid}, http://{self.host}:{self.port})"
            time.sleep(0.4)
        return True, (
            f"запущен (pid {process.pid}), но порт {self.port} ещё не отвечает — "
            f"проверь `service logs`"
        )

    def stop(self, *, timeout: float = 15.0) -> tuple[bool, str]:
        pid = self.pid()
        if not pid:
            self.pid_path.unlink(missing_ok=True)
            return False, "не запущен"
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            self.pid_path.unlink(missing_ok=True)
            return True, "процесс уже завершился"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not pid_alive(pid):
                self.pid_path.unlink(missing_ok=True)
                return True, "остановлен"
            time.sleep(0.3)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.pid_path.unlink(missing_ok=True)
        return True, "не отвечал на SIGTERM, убит SIGKILL"

    def restart(self) -> tuple[bool, str]:
        if self.is_running():
            self.stop()
        return self.start()

    # --- диагностика ----------------------------------------------------
    def logs(self, lines: int = 50) -> str:
        if not self.log_path.exists():
            return f"лог-файла нет ({self.log_path})"
        with self.log_path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            data = fh.read().decode("utf-8", errors="replace")
        return "\n".join(data.splitlines()[-lines:])

    def status(self) -> dict[str, Any]:
        db = DB(self.config.db_path)
        try:
            snap = snapshot(self.config, db)
        finally:
            db.close()
        pid = self.pid()
        return {
            "pid": pid,
            "running": pid is not None,
            "port_open": self.port_open() if pid else False,
            "url": f"http://{self.host}:{self.port}",
            "log_path": str(self.log_path),
            "pid_path": str(self.pid_path),
            "systemd_available": self.systemd_available(),
            "snapshot": snap,
        }

    # --- systemd --------------------------------------------------------
    def unit_text(self) -> str:
        python = sys.executable or "/usr/bin/python3"
        env_file = self.root / ".env"
        return f"""[Unit]
Description=kwork-agent — поиск заказов Kwork и уведомления
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={self.root}
ExecStart={python} -m kwork_agent serve --dashboard
EnvironmentFile=-{env_file}
Restart=always
RestartSec=10
StandardOutput=append:{self.log_path}
StandardError=append:{self.log_path}

[Install]
WantedBy=default.target
"""

    def install_systemd(self, *, start: bool = False) -> tuple[bool, str]:
        if in_container():
            return False, CONTAINER_HINT
        unit_path = self.systemd_unit_path()
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(self.unit_text(), encoding="utf-8")
        notes = [f"юнит записан: {unit_path}"]
        if not self.systemd_available():
            notes.append(
                "systemd user-сессия недоступна из этого окружения "
                "(нет /run/user/<uid>/systemd/private). Запусти вручную в своей сессии:\n"
                "  systemctl --user daemon-reload\n"
                "  systemctl --user enable --now kwork-agent"
            )
            return True, "\n".join(notes)
        commands = [["systemctl", "--user", "daemon-reload"]]
        if start:
            commands.append(["systemctl", "--user", "enable", "--now", "kwork-agent"])
        for cmd in commands:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)  # noqa: S603
            if proc.returncode != 0:
                notes.append(f"{' '.join(cmd)}: {(proc.stderr or '').strip()[:300]}")
                return False, "\n".join(notes)
        notes.append("готово" + (", служба включена" if start else ""))
        return True, "\n".join(notes)

    def uninstall_systemd(self) -> tuple[bool, str]:
        unit_path = self.systemd_unit_path()
        if self.systemd_available():
            subprocess.run(  # noqa: S603
                ["systemctl", "--user", "disable", "--now", "kwork-agent"],
                capture_output=True, text=True, timeout=30,
            )
        if unit_path.exists():
            unit_path.unlink()
            if self.systemd_available():
                subprocess.run(  # noqa: S603
                    ["systemctl", "--user", "daemon-reload"],
                    capture_output=True, text=True, timeout=30,
                )
            return True, f"удалён {unit_path}"
        return False, "юнит не установлен"


def pid_file_alive(path: Path) -> bool:
    return path.exists() and path.read_text().strip().isdigit()
