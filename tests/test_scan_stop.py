"""Тесты прерывания скана по SIGTERM: контейнер должен останавливаться быстро."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from kwork_agent.config import Config
from kwork_agent.models import Project
from kwork_agent.pipeline import Pipeline
from kwork_agent.source_kwork import KworkPage

ROOT = Path(__file__).resolve().parent.parent


def make_project(external_id: str) -> Project:
    return Project(
        source="kwork",
        external_id=external_id,
        title="Kubernetes и мониторинг",
        description="Terraform, Prometheus",
        category_id="37",
        category_name="Сервера и хостинг",
        budget=30000.0,
        offers_count=2,
    )


class FakeSource:
    def __init__(self, pages: list[list[Project]]) -> None:
        self.pages = pages
        self.max_pages = 99
        self.yielded = 0

    def iter_pages(self):
        for index, projects in enumerate(self.pages, start=1):
            self.yielded += 1
            yield KworkPage(page=index, total=len(projects), last_page=len(self.pages),
                            category=None, projects=projects)


class ScanStopTests(unittest.TestCase):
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
stop_after_known_pages = 0

[scoring]
profile_path = "profile.toml"
""",
            encoding="utf-8",
        )
        self.config = Config.load(self.root / "config.toml")
        self.pipeline = Pipeline(self.config)

    def tearDown(self) -> None:
        self.pipeline.db.close()
        self.tmp.cleanup()

    def test_stop_before_first_page(self) -> None:
        source = FakeSource([[make_project("a1")], [make_project("a2")]])
        self.pipeline.source = source
        result = self.pipeline.scan(should_stop=lambda: True)
        self.assertEqual(result.fetched, 0)
        self.assertEqual(source.yielded, 0)
        events = [
            row["kind"]
            for row in self.pipeline.db.conn.execute("SELECT kind FROM events")
        ]
        self.assertIn("scan_aborted", events)

    def test_stop_after_first_page_keeps_data(self) -> None:
        pages = [
            [make_project("p1a"), make_project("p1b")],
            [make_project("p2a")],
            [make_project("p3a")],
        ]
        source = FakeSource(pages)
        self.pipeline.source = source
        calls = {"n": 0}

        def should_stop() -> bool:
            # Останавливаемся после первой страницы: первый вызов — до неё,
            # затем по одному на каждый проект первой страницы.
            calls["n"] += 1
            return calls["n"] > 3

        result = self.pipeline.scan(should_stop=should_stop)
        self.assertEqual(result.fetched, 2, "данные первой страницы должны сохраниться")
        self.assertEqual(result.new, 2)
        self.assertEqual(source.yielded, 1)
        self.assertEqual(self.pipeline.db.stats()["projects"], 2)

    def test_stop_mid_page_saves_partial(self) -> None:
        project = [make_project(f"m{i}") for i in range(5)]
        source = FakeSource([project, [make_project("next")]])
        self.pipeline.source = source
        calls = {"n": 0}

        def should_stop() -> bool:
            calls["n"] += 1
            return calls["n"] > 3  # до страницы + 2 проекта внутри

        result = self.pipeline.scan(should_stop=should_stop)
        self.assertEqual(result.fetched, 2)
        self.assertEqual(source.yielded, 1)

    def test_without_callback_scans_everything(self) -> None:
        pages = [[make_project("x1")], [make_project("x2")], [make_project("x3")]]
        source = FakeSource(pages)
        self.pipeline.source = source
        result = self.pipeline.scan()
        self.assertEqual(result.fetched, 3)
        self.assertEqual(source.yielded, 3)


if __name__ == "__main__":
    unittest.main()
