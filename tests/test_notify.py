"""Тесты уведомлений и оркестрации (без сети и без реального Telegram)."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

from kwork_agent.config import Config
from kwork_agent.db import DB
from kwork_agent.models import Project
from kwork_agent.notify import Notice, Notifier
from kwork_agent.pipeline import Pipeline, _row_to_project, quiet_now


def write_config(root: Path, body: str) -> Path:
    path = root / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


class NotifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        write_config(
            self.root,
            """
[notify]
channels = ["file"]

[notify.file]
enabled = true
path = "data/inbox.md"
""",
        )
        self.config = Config.load(self.root / "config.toml")
        self.db = DB(self.config.db_path)
        self.project_id, _ = self.db.upsert_project(
            Project(
                source="kwork",
                external_id="555",
                title="Настройка мониторинга Prometheus",
                description="Нужен мониторинг и алерты.",
                url="https://kwork.ru/projects/555/view",
                category_name="Сервера и хостинг",
                budget=12000.0,
                offers_count=3,
            )
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_file_channel_writes_card(self) -> None:
        row = dict(self.db.get_project(self.project_id))
        notice = Notice(project=row, score=80.0, matched=["monitoring"], reasons=["+8 навык"])
        results = Notifier(self.config, self.db).send(notice)
        self.assertEqual(results["file"], "sent")
        inbox = self.root / "data" / "inbox.md"
        self.assertTrue(inbox.exists())
        text = inbox.read_text(encoding="utf-8")
        self.assertIn("Настройка мониторинга Prometheus", text)
        self.assertIn("https://kwork.ru/projects/555/view", text)

    def test_second_send_is_skipped(self) -> None:
        row = dict(self.db.get_project(self.project_id))
        notice = Notice(project=row, score=80.0, matched=[], reasons=[])
        notifier = Notifier(self.config, self.db)
        self.assertEqual(notifier.send(notice)["file"], "sent")
        self.assertEqual(notifier.send(notice)["file"], "already")

    def test_disabled_channel_reports_error(self) -> None:
        row = dict(self.db.get_project(self.project_id))
        notice = Notice(project=row, score=80.0, matched=[], reasons=[])
        results = Notifier(self.config, self.db).send(notice, channels=["telegram"])
        self.assertIn("error", results["telegram"])


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        write_config(
            self.root,
            """
[scoring]
notify_threshold = 55
autodraft_threshold = 75

[scheduler]
quiet_hours = ["23:30", "08:00"]
""",
        )
        self.config = Config.load(self.root / "config.toml")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_quiet_hours_wrap_midnight(self) -> None:
        self.assertTrue(quiet_now(self.config, datetime(2026, 1, 1, 1, 0)))
        self.assertTrue(quiet_now(self.config, datetime(2026, 1, 1, 23, 45)))
        self.assertFalse(quiet_now(self.config, datetime(2026, 1, 1, 12, 0)))
        self.assertFalse(quiet_now(self.config, datetime(2026, 1, 1, 8, 0)))

    def test_row_to_project_roundtrip(self) -> None:
        db = DB(self.config.db_path)
        original = Project(
            source="kwork", external_id="42", title="Тест", description="d",
            url="u", category_id="37", category_name="Сервера", budget=1000.0,
        )
        project_id, _ = db.upsert_project(original)
        restored = _row_to_project(db.get_project(project_id))
        db.close()
        self.assertEqual(restored.external_id, "42")
        self.assertEqual(restored.category_name, "Сервера")
        self.assertEqual(restored.budget, 1000.0)


class BarkChannelTests(unittest.TestCase):
    """Bark: проверяем формирование запроса, без реальной отправки на телефон."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config.toml").write_text(
            """
[notify]
channels = ["bark"]

[notify.bark]
enabled = true
device_key_env = "BARK_TEST_KEY"
group = "kwork-test"
ttl = 300
level = "active"
level_high = "critical"
level_high_threshold = 85
open_url = true
""",
            encoding="utf-8",
        )
        self.config = Config.load(self.root / "config.toml")
        self.db = DB(self.config.db_path)
        self.project_id, _ = self.db.upsert_project(
            Project(
                source="kwork",
                external_id="bark-1",
                title="Настройка Kubernetes и мониторинга",
                description="Нужен кластер и алерты в Prometheus.",
                url="https://kwork.ru/projects/bark-1/view",
                category_name="Сервера и хостинг",
                budget=20000.0,
                offers_count=1,
                deadline_days=10,
            )
        )

    def tearDown(self) -> None:
        os.environ.pop("BARK_TEST_KEY", None)
        self.db.close()
        self.tmp.cleanup()

    def _notice(self, score: float = 70) -> Notice:
        return Notice(
            project=dict(self.db.get_project(self.project_id)),
            score=score,
            matched=["kubernetes", "monitoring"],
            reasons=["+12 навык «kubernetes»"],
        )

    def test_payload_shape(self) -> None:
        os.environ["BARK_TEST_KEY"] = "device-key-123"
        with mock.patch.object(
            Notifier, "_post_json_checked", return_value=(True, None)
        ) as patched:
            results = Notifier(self.config, self.db).send(self._notice())
            self.assertEqual(results["bark"], "sent")
            url, payload = patched.call_args.args
            self.assertEqual(patched.call_args.kwargs["timeout"], 15)
        self.assertTrue(url.endswith("/push"))
        self.assertEqual(payload["device_key"], "device-key-123")
        self.assertEqual(payload["group"], "kwork-test")
        self.assertEqual(payload["ttl"], 300)
        self.assertEqual(payload["url"], "https://kwork.ru/projects/bark-1/view")
        self.assertEqual(payload["level"], "active")
        self.assertIn("Kubernetes", payload["title"])
        self.assertIn("20 000", payload["body"])

    def test_high_score_raises_level(self) -> None:
        os.environ["BARK_TEST_KEY"] = "device-key-123"
        with mock.patch.object(
            Notifier, "_post_json_checked", return_value=(True, None)
        ) as patched:
            Notifier(self.config, self.db).send(self._notice(score=95))
            payload = patched.call_args.args[1]
        self.assertEqual(payload["level"], "critical")

    def test_missing_device_key_reports_error(self) -> None:
        os.environ.pop("BARK_TEST_KEY", None)
        results = Notifier(self.config, self.db).send(self._notice(), channels=["bark"])
        self.assertIn("BARK_DEVICE_KEY", results["bark"])

    def test_disabled_channel(self) -> None:
        config = Config.load(self.root / "config.toml")
        config.raw["notify"]["bark"]["enabled"] = False
        results = Notifier(config, self.db).send(self._notice(), channels=["bark"])
        self.assertIn("выключен", results["bark"])


if __name__ == "__main__":
    unittest.main()
