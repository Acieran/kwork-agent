"""Тесты оркестрации скана: инкрементальная остановка и рассылка уведомлений."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from kwork_agent.config import Config
from kwork_agent.db import DB
from kwork_agent.models import Project
from kwork_agent.pipeline import Pipeline, ScanResult
from kwork_agent.source_kwork import KworkPage

ROOT = Path(__file__).resolve().parent.parent


def make_project(external_id: str, title: str = "Заказ", category_id: str = "37") -> Project:
    return Project(
        source="kwork",
        external_id=external_id,
        title=title,
        description="Kubernetes, Terraform, Prometheus, CI/CD",
        category_id=category_id,
        category_name="Сервера и хостинг",
        budget=30000.0,
        deadline_days=14,
        offers_count=2,
    )


class FakeSource:
    """Отдаёт заранее заданные страницы и считает обращения."""

    def __init__(self, pages: list[list[Project]]) -> None:
        self.pages = pages
        self.max_pages = 99
        self.fetched_pages = 0

    def iter_pages(self):
        for index, projects in enumerate(self.pages, start=1):
            self.fetched_pages += 1
            yield KworkPage(page=index, total=len(projects), last_page=len(self.pages),
                            category=None, projects=projects)


class ScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        shutil.copy(ROOT / "profile.toml", self.root / "profile.toml")
        (self.root / "config.toml").write_text(
            """
[general]
data_dir = "data"

[source.kwork]
categories = []
stop_after_known_pages = 2

[scoring]
profile_path = "profile.toml"
notify_threshold = 55
""",
            encoding="utf-8",
        )
        self.config = Config.load(self.root / "config.toml")
        self.pipeline = Pipeline(self.config)

    def tearDown(self) -> None:
        self.pipeline.db.close()
        self.tmp.cleanup()

    def test_incremental_stop_after_known_pages(self) -> None:
        known = [make_project(f"k{i}") for i in range(3)]
        for project in known:
            self.pipeline.db.upsert_project(project)

        source = FakeSource([known, known, [make_project("new1")], [make_project("new2")]])
        self.pipeline.source = source
        result = self.pipeline.scan()
        # Две страницы без новинок подряд -> до свежих страниц не доходим.
        self.assertEqual(source.fetched_pages, 2)
        self.assertEqual(result.new, 0)
        self.assertGreaterEqual(result.updated, 3)

    def test_scores_new_projects(self) -> None:
        source = FakeSource([[make_project("a1"), make_project("a2")], []])
        self.pipeline.source = source
        result = self.pipeline.scan()
        self.assertEqual(result.new, 2)
        self.assertEqual(result.scored, 2)
        rows = self.pipeline.db.list_projects(min_score=50)
        self.assertEqual(len(rows), 2)
        self.assertGreater(rows[0]["score"], 50)

    def test_notify_pending_respects_threshold_and_dedupe(self) -> None:
        source = FakeSource([[make_project("b1")], []])
        self.pipeline.source = source
        self.pipeline.scan()
        sent = self.pipeline.notify_pending(threshold=50)
        self.assertEqual(sent, 1)
        # Повторно то же уведомление не уходит.
        self.assertEqual(self.pipeline.notify_pending(threshold=50), 0)

    def test_notify_pending_skips_low_scores(self) -> None:
        project = make_project("c1")
        project.title = "Вёрстка лендинга на WordPress"
        project.description = "Вёрстка, дизайн, WordPress"
        project.budget = 500.0
        project.offers_count = 50
        self.pipeline.source = FakeSource([[project], []])
        self.pipeline.scan()
        self.assertEqual(self.pipeline.notify_pending(threshold=55), 0)

    def test_draft_does_not_mark_project_as_notified(self) -> None:
        self.pipeline.source = FakeSource([[make_project("d1")], []])
        self.pipeline.scan()
        project_id = int(self.pipeline.db.list_projects(limit=1)[0]["id"])

        text, model = self.pipeline.draft(project_id)
        self.assertTrue(text)
        self.assertEqual(model, "offline-template")
        # Руководство: черновик не должен гасить будущее уведомление.
        self.assertFalse(self.pipeline.db.already_notified(project_id, "file"))
        self.assertEqual(self.pipeline.notify_pending(threshold=50), 1)

        inbox = self.root / "data" / "inbox.md"
        self.assertTrue(inbox.exists())
        self.assertIn("Заказ", inbox.read_text(encoding="utf-8"))

    def test_draft_without_note_skips_inbox(self) -> None:
        self.pipeline.source = FakeSource([[make_project("d2")], []])
        self.pipeline.scan()
        project_id = int(self.pipeline.db.list_projects(limit=1)[0]["id"])
        self.pipeline.draft(project_id, note=False)
        self.assertFalse((self.root / "data" / "inbox.md").exists())

    def test_draft_unknown_project_raises(self) -> None:
        with self.assertRaises(KeyError):
            self.pipeline.draft(999999)

    def test_scan_result_summary(self) -> None:
        result = ScanResult(fetched=10, new=3, updated=7, scored=3)
        text = result.summary()
        self.assertIn("получено 10", text)
        self.assertIn("новых 3", text)
        self.assertNotIn("ошибок", text)


if __name__ == "__main__":
    unittest.main()
