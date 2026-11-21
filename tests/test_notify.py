"""Тесты уведомлений и оркестрации (без сети и без реального Telegram)."""

from __future__ import annotations

import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
