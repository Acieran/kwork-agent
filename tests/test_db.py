"""Тесты хранилища: дедупликация заказов и уведомлений, выборки."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kwork_agent.db import DB
from kwork_agent.models import Project, Score


def project(external_id: str = "1", title: str = "Заказ", budget: float = 1000.0) -> Project:
    return Project(
        source="kwork",
        external_id=external_id,
        title=title,
        description="описание",
        url=f"https://kwork.ru/projects/{external_id}/view",
        category_id="37",
        category_name="Сервера и хостинг",
        budget=budget,
        deadline_days=10,
        offers_count=2,
        published_at="2026-11-21T10:00:00",
    )


class DBTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_upsert_is_idempotent(self) -> None:
        first_id, first_new = self.db.upsert_project(project())
        second_id, second_new = self.db.upsert_project(project())
        self.assertTrue(first_new)
        self.assertFalse(second_new)
        self.assertEqual(first_id, second_id)
        self.assertEqual(self.db.stats()["projects"], 1)

    def test_upsert_updates_fields(self) -> None:
        project_id, _ = self.db.upsert_project(project(title="старое"))
        self.db.upsert_project(project(title="новое", budget=5000.0))
        row = self.db.get_project(project_id)
        self.assertEqual(row["title"], "новое")
        self.assertEqual(row["budget"], 5000.0)

    def test_save_score_and_order(self) -> None:
        low_id, _ = self.db.upsert_project(project("1", "низкий"))
        high_id, _ = self.db.upsert_project(project("2", "высокий"))
        self.db.save_score(low_id, Score(project_id=low_id, score=10))
        self.db.save_score(high_id, Score(project_id=high_id, score=90))
        rows = self.db.list_projects(limit=10)
        self.assertEqual([r["id"] for r in rows], [high_id, low_id])
        self.assertEqual(rows[0]["score"], 90)

    def test_list_min_score_filter(self) -> None:
        low_id, _ = self.db.upsert_project(project("1", "низкий"))
        high_id, _ = self.db.upsert_project(project("2", "высокий"))
        self.db.save_score(low_id, Score(project_id=low_id, score=10))
        self.db.save_score(high_id, Score(project_id=high_id, score=90))
        rows = self.db.list_projects(min_score=50)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], high_id)

    def test_notification_dedupe(self) -> None:
        project_id, _ = self.db.upsert_project(project())
        self.assertFalse(self.db.already_notified(project_id, "file"))
        self.db.mark_notified(project_id, "file")
        self.assertTrue(self.db.already_notified(project_id, "file"))
        self.db.mark_notified(project_id, "file", status="error", error="сбой")
        count = self.db.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
        self.assertEqual(count, 1)

    def test_unnotified_above_respects_threshold(self) -> None:
        project_id, _ = self.db.upsert_project(project())
        self.db.save_score(project_id, Score(project_id=project_id, score=60))
        self.assertEqual(len(self.db.unnotified_above(50)), 1)
        self.assertEqual(len(self.db.unnotified_above(70)), 0)
        self.db.mark_notified(project_id, "file")
        self.assertEqual(len(self.db.unnotified_above(50)), 0)

    def test_unnotified_above_skips_old_projects(self) -> None:
        old_id, _ = self.db.upsert_project(project("old", "старый"))
        new_id, _ = self.db.upsert_project(project("new", "новый"))
        self.db.save_score(old_id, Score(project_id=old_id, score=90))
        self.db.save_score(new_id, Score(project_id=new_id, score=90))
        self.db.conn.execute(
            "UPDATE projects SET first_seen_at = datetime('now', '-100 hours') WHERE id=?",
            (old_id,),
        )
        self.db.conn.commit()
        rows = self.db.unnotified_above(50, max_age_hours=72)
        self.assertEqual([r["id"] for r in rows], [new_id])

    def test_search_projects_filters_and_search(self) -> None:
        a_id, _ = self.db.upsert_project(project("a", "Настройка сервера", budget=3000))
        b_id, _ = self.db.upsert_project(project("b", "Вёрстка лендинга", budget=10000))
        self.db.save_score(a_id, Score(project_id=a_id, score=80))
        self.db.save_score(b_id, Score(project_id=b_id, score=30))
        rows, total, truncated = self.db.search_projects(limit=10)
        self.assertEqual(total, 2)
        self.assertFalse(truncated)
        self.assertEqual([r["id"] for r in rows], [a_id, b_id])
        rows, total, _ = self.db.search_projects(min_score=50)
        self.assertEqual([r["id"] for r in rows], [a_id])
        rows, total, _ = self.db.search_projects(max_score=40)
        self.assertEqual([r["id"] for r in rows], [b_id])
        # поиск по кириллице без учёта регистра
        rows, total, _ = self.db.search_projects(search="НАСТРОЙКА")
        self.assertEqual([r["id"] for r in rows], [a_id])
        # фильтр по категории (у обоих project() category_id=37)
        rows, total, _ = self.db.search_projects(category_id="37")
        self.assertEqual(total, 2)
        rows, total, _ = self.db.search_projects(category_id="999")
        self.assertEqual(total, 0)
        # пагинация
        rows, total, _ = self.db.search_projects(limit=1, offset=1)
        self.assertEqual([r["id"] for r in rows], [b_id])
        self.assertEqual(total, 2)
        # order по дате не падает
        rows, total, _ = self.db.search_projects(order="date")
        self.assertEqual(total, 2)

    def test_search_projects_attaches_notifications(self) -> None:
        project_id, _ = self.db.upsert_project(project())
        self.db.save_score(project_id, Score(project_id=project_id, score=80))
        self.db.mark_notified(project_id, "bark")
        rows, _, _ = self.db.search_projects()
        self.assertIsNotNone(rows[0]["notified_at"])
        self.assertEqual(rows[0]["notified_channels"], ["bark:sent"])

    def test_notification_and_alert_history(self) -> None:
        project_id, _ = self.db.upsert_project(project())
        self.db.save_score(project_id, Score(project_id=project_id, score=77))
        self.db.mark_notified(project_id, "bark")
        self.db.mark_notified(project_id, "file", status="error", error="диск")
        self.db.log_event("alert_sent", payload={"name": "scan_error"})
        self.db.log_event("scan_done", payload={"new": 0})
        items, total = self.db.notification_history()
        self.assertEqual(total, 2)
        self.assertEqual({i["channel"] for i in items}, {"bark", "file"})
        self.assertEqual(next(i for i in items if i["channel"] == "bark")["title"], "Заказ")
        self.assertEqual(next(i for i in items if i["channel"] == "bark")["score"], 77)
        items, total = self.db.notification_history(channel="file", status="error")
        self.assertEqual(len(items), 1)
        alerts, total = self.db.alert_history()
        self.assertEqual(total, 1)
        self.assertEqual(alerts[0]["kind"], "alert_sent")

    def test_drafts_are_appended(self) -> None:
        project_id, _ = self.db.upsert_project(project())
        first = self.db.save_draft(project_id, "первый", model="offline-template")
        second = self.db.save_draft(project_id, "второй", model="deepseek-chat")
        self.assertNotEqual(first, second)
        latest = self.db.latest_draft(project_id)
        self.assertEqual(latest["text"], "второй")
        self.assertEqual(self.db.latest_draft(project_id + 999) , None)

    def test_meta_and_stats(self) -> None:
        self.db.set_last_scan("2026-11-21T12:00:00")
        self.assertEqual(self.db.stats()["last_scan"], "2026-11-21T12:00:00")


if __name__ == "__main__":
    unittest.main()
