"""Тесты супервизора: PID-файл, порт, systemd-юнит (без запуска службы)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kwork_agent.config import Config
from kwork_agent.service import ServiceManager, pid_file_alive

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "profile.toml"


class ServiceManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config.toml").write_text(
            f"""
[general]
data_dir = "data"

[scoring]
profile_path = "{PROFILE}"

[web]
host = "127.0.0.1"
port = 0

[service]
log_path = "data/agent.log"
""",
            encoding="utf-8",
        )
        self.config = Config.load(self.root / "config.toml")
        self.manager = ServiceManager(self.config)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_not_running_without_pid_file(self) -> None:
        self.assertFalse(self.manager.is_running())
        self.assertIsNone(self.manager.pid())

    def test_stale_pid_file_ignored(self) -> None:
        self.manager.pid_path.parent.mkdir(parents=True, exist_ok=True)
        self.manager.pid_path.write_text("999999")
        self.assertIsNone(self.manager.pid())
        self.assertFalse(self.manager.is_running())

    def test_foreign_pid_file_ignored(self) -> None:
        # Свой PID жив, но это не kwork-agent (нет в cmdline).
        self.manager.pid_path.parent.mkdir(parents=True, exist_ok=True)
        self.manager.pid_path.write_text(str(os.getpid()))
        self.assertIsNone(self.manager.pid())

    def test_garbage_pid_file(self) -> None:
        self.manager.pid_path.parent.mkdir(parents=True, exist_ok=True)
        self.manager.pid_path.write_text("не число")
        self.assertIsNone(self.manager.pid())

    def test_stop_without_process(self) -> None:
        ok, message = self.manager.stop()
        self.assertFalse(ok)
        self.assertIn("не запущен", message)

    def test_unit_text_has_required_directives(self) -> None:
        text = self.manager.unit_text()
        self.assertIn("[Unit]", text)
        self.assertIn("[Service]", text)
        self.assertIn("[Install]", text)
        self.assertIn("WorkingDirectory=", text)
        self.assertIn("ExecStart=", text)
        self.assertIn("kwork_agent serve --dashboard", text)
        self.assertIn("Restart=always", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertIn("EnvironmentFile=-", text)

    def test_install_systemd_writes_unit_to_home(self) -> None:
        target = self.root / "kwork-agent.service"
        with mock.patch.object(ServiceManager, "systemd_unit_path", return_value=target), \
                mock.patch.object(ServiceManager, "systemd_available", return_value=False):
            ok, message = self.manager.install_systemd()
        self.assertTrue(ok)
        self.assertTrue(target.exists())
        self.assertIn("systemctl --user daemon-reload", message)
        self.assertIn("недоступна", message)

    def test_status_shape(self) -> None:
        data = self.manager.status()
        for key in ("pid", "running", "port_open", "url", "log_path", "systemd_available", "snapshot"):
            self.assertIn(key, data)
        self.assertFalse(data["running"])
        self.assertEqual(data["snapshot"]["health"], "stopped")

    def test_logs_without_file(self) -> None:
        self.assertIn("лог-файла нет", self.manager.logs())

    def test_logs_tail(self) -> None:
        self.manager.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.manager.log_path.write_text("\n".join(f"строка {i}" for i in range(100)), encoding="utf-8")
        tail = self.manager.logs(3)
        self.assertEqual(tail.splitlines(), ["строка 97", "строка 98", "строка 99"])

    def test_start_refuses_busy_port(self) -> None:
        with mock.patch.object(ServiceManager, "port_open", return_value=True):
            ok, message = self.manager.start()
        self.assertFalse(ok)
        self.assertIn("занят", message)
        self.assertFalse(self.manager.pid_path.exists())

    def test_pid_file_alive_helper(self) -> None:
        path = self.root / "x.pid"
        self.assertFalse(pid_file_alive(path))
        path.write_text("abc")
        self.assertFalse(pid_file_alive(path))
        path.write_text("123")
        self.assertTrue(pid_file_alive(path))


if __name__ == "__main__":
    unittest.main()
