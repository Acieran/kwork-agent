"""Тесты снимка состояния: статус, пауза, каналы, диагностика."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from kwork_agent.config import Config
from kwork_agent.db import DB
from kwork_agent.models import Project
from kwork_agent.pipeline import Pipeline
from kwork_agent.status import (
    PAUSED_KEY,
    PAUSED_UNTIL_KEY,
    doctor,
    doctor_ok,
    heartbeat,
    render_text,
    snapshot,
    utc_now,
)

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "profile.toml"


def make_config(root: Path, extra: str = "") -> Config:
    (root / "config.toml").write_text(
        f"""
[general]
data_dir = "data"

[scoring]
profile_path = "{PROFILE}"
notify_threshold = 55

[scheduler]
interval_seconds = 60

[notify]
channels = ["file"]

[notify.bark]
enabled = true
device_key_env = "STATUS_TEST_BARK"

[notify.file]
path = "data/inbox.md"
{extra}
""",
        encoding="utf-8",
    )
    return Config.load(root / "config.toml")


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.db = DB(self.config.db_path)
        project_id, _ = self.db.upsert_project(
            Project(
                source="kwork", external_id="s1", title="Kubernetes и мониторинг",
                description="Prometheus, Grafana, Terraform", url="https://kwork.ru/projects/s1/view",
                category_id="37", category_name="Сервера и хостинг", budget=30000.0,
            )
        )
        from kwork_agent.models import Score
        self.db.save_score(project_id, Score(project_id=project_id, score=80.0, matched=["kubernetes"]))

    def tearDown(self) -> None:
        self.db.close()
        os.environ.pop("STATUS_TEST_BARK", None)
        self.tmp.cleanup()

    def test_stopped_without_daemon(self) -> None:
        snap = snapshot(self.config, self.db)
        self.assertEqual(snap["health"], "stopped")
        self.assertFalse(snap["service"]["running"])
        self.assertEqual(snap["scores"]["above_threshold"], 1)
        self.assertEqual(len(snap["recent_matches"]), 1)

    def test_running_with_fresh_heartbeat(self) -> None:
        heartbeat(self.db, pid=os.getpid(), started_at=utc_now().isoformat(), cycle=7)
        snap = snapshot(self.config, self.db)
        self.assertTrue(snap["service"]["running"])
        self.assertEqual(snap["service"]["cycle"], 7)
        self.assertIn(snap["health"], ("ok", "degraded"))

    def test_foreign_pid_with_stale_heartbeat_is_not_running(self) -> None:
        # Свой PID жив, но heartbeat старый: процесс не наш демон.
        self.db.set_meta("daemon_pid", str(os.getpid()))
        self.db.set_meta("heartbeat_at", "2020-01-01T00:00:00+00:00")
        snap = snapshot(self.config, self.db)
        self.assertFalse(snap["service"]["running"])
        self.assertEqual(snap["health"], "stopped")

    def test_paused_flag_visible(self) -> None:
        heartbeat(self.db, pid=os.getpid(), started_at=utc_now().isoformat(), cycle=1)
        Pipeline(self.config).pause(30, "тест паузы")
        snap = snapshot(self.config, self.db)
        self.assertTrue(snap["control"]["paused"])
        self.assertEqual(snap["health"], "paused")
        self.assertIn("пауза", render_text(snap).lower())

    def test_expired_pause_is_ignored(self) -> None:
        self.db.set_meta(PAUSED_KEY, "1")
        self.db.set_meta(PAUSED_UNTIL_KEY, "2020-01-01 00:00:00")
        snap = snapshot(self.config, self.db)
        self.assertFalse(snap["control"]["paused"])

    def test_channel_ready_requires_key(self) -> None:
        bark = {c["name"]: c for c in snapshot(self.config, self.db)["channels"]}["bark"]
        self.assertTrue(bark["enabled"])
        self.assertFalse(bark["ready"])  # ключа ещё нет
        os.environ["STATUS_TEST_BARK"] = "key"
        bark = {c["name"]: c for c in snapshot(self.config, self.db)["channels"]}["bark"]
        self.assertTrue(bark["ready"])

    def test_render_text_has_sections(self) -> None:
        text = render_text(snapshot(self.config, self.db))
        self.assertIn("Статус:", text)
        self.assertIn("Каналы:", text)
        self.assertIn("Топ по скору:", text)


class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.db = DB(self.config.db_path)

    def tearDown(self) -> None:
        self.db.close()
        os.environ.pop("STATUS_TEST_BARK", None)
        self.tmp.cleanup()

    def test_doctor_reports_missing_bark_key_and_stopped_daemon(self) -> None:
        checks = doctor(self.config, self.db)
        levels = {name: level for level, name, _ in checks}
        self.assertEqual(levels["канал bark"], "error")
        self.assertEqual(levels["демон"], "error")
        self.assertEqual(levels["llm"], "ok")  # по умолчанию ИИ выключен
        self.assertFalse(doctor_ok(checks))

    def test_doctor_ok_when_everything_present(self) -> None:
        os.environ["STATUS_TEST_BARK"] = "key"
        heartbeat(self.db, pid=os.getpid(), started_at=utc_now().isoformat(), cycle=1)
        checks = doctor(self.config, self.db)
        errors = [name for level, name, _ in checks if level == "error"]
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
