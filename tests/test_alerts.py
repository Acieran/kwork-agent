"""Тесты алертов о тихих отказах."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kwork_agent.alerts import check_alerts, evaluate
from kwork_agent.config import Config
from kwork_agent.db import DB


class StubNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_alert(self, title: str, body: str, **_: object) -> dict[str, str]:
        self.sent.append((title, body))
        return {"bark": "sent"}


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


class AlertsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "alerts.db")
        self.notifier = StubNotifier()
        self.config = Config(
            {
                "alerts": {
                    "enabled": True,
                    "scan_stale_minutes": 45,
                    "no_new_orders_hours": 72,
                    "cooldown_minutes": 360,
                }
            },
            None,
        )
        self.now = datetime.now(timezone.utc)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _project(self, first_seen: datetime) -> None:
        self.db.conn.execute(
            "INSERT INTO projects(source, external_id, title, first_seen_at, last_seen_at)"
            " VALUES('kwork', 'x1', 'тест', ?, ?)",
            (_iso(first_seen), _iso(first_seen)),
        )
        self.db.conn.commit()

    def test_scan_error_sent_once_within_cooldown(self) -> None:
        self.db.set_meta("last_error", "HTTP 429")
        self.db.set_meta("last_scan_at", _iso(self.now))
        first = check_alerts(self.config, self.db, self.notifier)
        second = check_alerts(self.config, self.db, self.notifier)
        self.assertIn("sent:scan_error", first)
        self.assertEqual(second, [])
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("HTTP 429", self.notifier.sent[0][1])

    def test_changed_error_resends(self) -> None:
        self.db.set_meta("last_error", "HTTP 429")
        self.db.set_meta("last_scan_at", _iso(self.now))
        check_alerts(self.config, self.db, self.notifier)
        self.db.set_meta("last_error", "stateData not found")
        actions = check_alerts(self.config, self.db, self.notifier)
        self.assertIn("sent:scan_error", actions)
        self.assertEqual(len(self.notifier.sent), 2)

    def test_recovery_sent(self) -> None:
        self.db.set_meta("last_error", "HTTP 500")
        self.db.set_meta("last_scan_at", _iso(self.now))
        check_alerts(self.config, self.db, self.notifier)
        self.db.set_meta("last_error", "")
        actions = check_alerts(self.config, self.db, self.notifier)
        self.assertIn("recovered:scan_error", actions)
        self.assertEqual(len(self.notifier.sent), 2)
        self.assertIn("снова в норме", self.notifier.sent[1][0])

    def test_no_new_orders(self) -> None:
        old = self.now - timedelta(hours=100)
        self._project(old)
        self.db.set_meta("last_scan_at", _iso(self.now))
        actions = check_alerts(self.config, self.db, self.notifier)
        self.assertIn("sent:no_new_orders", actions)

    def test_stale_scan(self) -> None:
        self._project(self.now)
        self.db.set_meta("last_scan_at", _iso(self.now - timedelta(minutes=90)))
        actions = check_alerts(self.config, self.db, self.notifier)
        self.assertIn("sent:scan_stale", actions)

    def test_dry_run_does_not_mutate(self) -> None:
        self.db.set_meta("last_error", "boom")
        self.db.set_meta("last_scan_at", _iso(self.now))
        actions = check_alerts(self.config, self.db, self.notifier, dry_run=True)
        self.assertIn("sent:scan_error", actions)
        self.assertEqual(self.notifier.sent, [])
        self.assertIsNone(self.db.get_meta("alert.scan_error.state"))

    def test_disabled_sends_nothing(self) -> None:
        config = Config({"alerts": {"enabled": False}}, None)
        self.db.set_meta("last_error", "boom")
        self.assertEqual(check_alerts(config, self.db, self.notifier), [])
        self.assertEqual(evaluate(config, self.db)[0].active, True)


if __name__ == "__main__":
    unittest.main()
