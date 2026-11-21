"""Тесты отчётов: генерация markdown без сети."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kwork_agent.config import Config
from kwork_agent.db import DB
from kwork_agent.models import Project, Score
from kwork_agent.report import build_cards, build_report, collect_keywords
from kwork_agent.scoring import Profile

ROOT = Path(__file__).resolve().parent.parent
PROFILE = Profile.load(ROOT / "profile.toml")


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config.toml").write_text(
            '[general]\ndata_dir = "data"\nreports_dir = "reports"\n', encoding="utf-8"
        )
        self.config = Config.load(self.root / "config.toml")
        self.db = DB(self.config.db_path)
        samples = [
            ("1", "Настройка Kubernetes и мониторинга", "Kubernetes, Prometheus, Grafana", 40000.0),
            ("2", "Настройка CI/CD пайплайна", "GitLab CI, Docker, деплой", 20000.0),
            ("3", "Вёрстка лендинга", "WordPress, вёрстка, дизайн", 3000.0),
        ]
        for external_id, title, description, budget in samples:
            project_id, _ = self.db.upsert_project(
                Project(
                    source="kwork",
                    external_id=external_id,
                    title=title,
                    description=description,
                    category_id="37",
                    category_name="Сервера и хостинг",
                    budget=budget,
                    deadline_days=14,
                    offers_count=2,
                )
            )
            self.db.save_score(
                project_id,
                Score(project_id=project_id, score=80.0 if external_id != "3" else 5.0,
                      matched=["kubernetes"] if external_id == "1" else []),
            )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_build_report_writes_sections(self) -> None:
        path = build_report(self.config, self.db, PROFILE, days=30)
        self.assertTrue(path.exists())
        text = path.read_text(encoding="utf-8")
        for section in ("## Итоги", "## Бюджеты", "## Категории", "## Что чаще всего просят"):
            self.assertIn(section, text)
        self.assertIn("Сервера и хостинг", text)

    def test_build_cards_writes_file(self) -> None:
        path = build_cards(self.config, self.db, PROFILE, days=30, limit=3)
        self.assertTrue(path.exists())
        text = path.read_text(encoding="utf-8")
        self.assertIn("Черновики карточек", text)
        self.assertIn("Стоимость", text)

    def test_collect_keywords_weights_titles(self) -> None:
        rows = [{"title": "kubernetes кластер", "description": "kubernetes и docker"}]
        counter = collect_keywords(rows)
        self.assertEqual(counter["kubernetes"], 4)  # 3 за заголовок + 1 за описание
        self.assertEqual(counter["docker"], 1)


if __name__ == "__main__":
    unittest.main()
