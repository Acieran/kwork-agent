"""Тесты парсера: разбор встроенного JSON Kwork и устойчивость к поломкам."""

from __future__ import annotations

import unittest
from pathlib import Path

from kwork_agent.http import ParseError
from kwork_agent.source_kwork import (
    build_category_map,
    extract_state,
    parse_page,
    parse_project,
)

FIXTURE = Path(__file__).parent / "fixtures" / "projects_page.html"


class ParsePageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = FIXTURE.read_text(encoding="utf-8")
        self.page = parse_page(self.html)

    def test_pagination_meta(self) -> None:
        self.assertEqual(self.page.page, 1)
        self.assertEqual(self.page.total, 336)
        self.assertEqual(self.page.last_page, 28)

    def test_projects_count_and_order(self) -> None:
        self.assertEqual(len(self.page.projects), 3)
        self.assertEqual(self.page.projects[1].external_id, "900002")

    def test_project_fields(self) -> None:
        devops = self.page.projects[1]
        self.assertEqual(devops.source, "kwork")
        self.assertIn("Kubernetes", devops.title)
        self.assertEqual(devops.budget, 45000.0)
        self.assertEqual(devops.budget_max, 80000.0)
        self.assertEqual(devops.deadline_days, 21)
        self.assertEqual(devops.offers_count, 2)
        self.assertEqual(devops.category_id, "37")
        self.assertEqual(devops.category_name, "Сервера и хостинг")
        self.assertEqual(devops.url, "https://kwork.ru/projects/900002/view")
        self.assertEqual(devops.published_at, "2026-11-21T09:00:00")

    def test_empty_description_does_not_break(self) -> None:
        project = parse_project({"id": 1, "name": "Пустой заказ"}, {})
        self.assertEqual(project.description, "")
        self.assertIsNone(project.budget)
        self.assertEqual(project.category_name, "")


class ExtractStateTests(unittest.TestCase):
    def test_missing_state_raises(self) -> None:
        with self.assertRaises(ParseError):
            extract_state("<html><body>ничего нет</body></html>")

    def test_state_without_wants_raises(self) -> None:
        with self.assertRaises(ParseError):
            extract_state('<script>window.stateData={"a":1};</script>')

    def test_broken_json_is_skipped(self) -> None:
        html = (
            '<script>window.stateData={"broken": ;</script>'
            '<script>window.stateData={"wantsListData":{"pagination":{"data":[]}}};</script>'
        )
        state = extract_state(html)
        self.assertIn("wantsListData", state)


class CategoryMapTests(unittest.TestCase):
    def test_nested_categories(self) -> None:
        categories = {
            "11": {
                "id": "11",
                "name": "Разработка и IT",
                "cats": [{"id": "37", "name": "Сервера и хостинг", "cats": [
                    {"id": "3701", "name": "DevOps", "cats": []},
                ]}],
            }
        }
        mapping = build_category_map(categories)
        self.assertEqual(mapping["11"], "Разработка и IT")
        self.assertEqual(mapping["37"], "Сервера и хостинг")
        self.assertEqual(mapping["3701"], "DevOps")

    def test_bad_input_returns_empty(self) -> None:
        self.assertEqual(build_category_map(None), {})
        self.assertEqual(build_category_map([]), {})


if __name__ == "__main__":
    unittest.main()
