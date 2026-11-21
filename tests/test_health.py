"""Тесты health/readiness: контракт для Docker healthcheck и Uptime Kuma."""

from __future__ import annotations

import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from kwork_agent.config import Config
from kwork_agent.db import DB
from kwork_agent.pipeline import Pipeline
from kwork_agent.status import heartbeat, liveness, readiness, utc_now
from kwork_agent.web import start_dashboard

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "profile.toml"


def make_config(root: Path, *, interval: int = 60, token_env: str = "") -> Config:
    (root / "config.toml").write_text(
        f"""
[general]
data_dir = "data"

[scoring]
profile_path = "{PROFILE}"

[scheduler]
interval_seconds = {interval}

[notify]
channels = ["file"]

[notify.file]
path = "data/inbox.md"

[web]
enabled = true
host = "127.0.0.1"
port = 0
token_env = "{token_env}"

[service]
log_path = "data/agent.log"
""",
        encoding="utf-8",
    )
    return Config.load(root / "config.toml")


class LivenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(Path(self.tmp.name))
        self.db = DB(self.config.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_no_heartbeat_is_stale(self) -> None:
        ok, payload = liveness(self.config, self.db)
        self.assertFalse(ok)
        self.assertEqual(payload["status"], "stale")
        self.assertIsNone(payload["heartbeat_age_seconds"])

    def test_fresh_heartbeat_is_ok(self) -> None:
        heartbeat(self.db, pid=os.getpid(), started_at=utc_now().isoformat(), cycle=2)
        ok, payload = liveness(self.config, self.db)
        self.assertTrue(ok)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["cycle"], 2)

    def test_old_heartbeat_is_stale(self) -> None:
        heartbeat(self.db, pid=os.getpid(), started_at=utc_now().isoformat(), cycle=1)
        self.db.set_meta("heartbeat_at", "2020-01-01T00:00:00+00:00")
        ok, payload = liveness(self.config, self.db)
        self.assertFalse(ok)
        self.assertGreater(payload["heartbeat_age_seconds"], payload["limit_seconds"])


class ReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(Path(self.tmp.name))
        self.db = DB(self.config.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_never_scanned_is_not_ready(self) -> None:
        ok, payload = readiness(self.config, self.db)
        self.assertFalse(ok)
        self.assertEqual(payload["status"], "not_ready")
        self.assertIsNone(payload["last_scan_age_seconds"])

    def test_fresh_scan_is_ready(self) -> None:
        self.db.set_last_scan(utc_now().isoformat())
        ok, payload = readiness(self.config, self.db)
        self.assertTrue(ok)
        self.assertTrue(payload["database"])

    def test_old_scan_is_not_ready(self) -> None:
        self.db.set_last_scan("2020-01-01T00:00:00+00:00")
        ok, payload = readiness(self.config, self.db)
        self.assertFalse(ok)
        self.assertGreater(payload["last_scan_age_seconds"], payload["limit_seconds"])

    def test_closed_database_is_not_ready(self) -> None:
        self.db.close()
        ok, payload = readiness(self.config, self.db)
        self.assertFalse(ok)
        self.assertFalse(payload["database"])
        self.assertIn("database_error", payload)
        self.db = DB(self.config.db_path)  # чтобы tearDown не падал


class HealthEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # Токен задан: health-эндпоинты всё равно должны быть доступны без него.
        self.config = make_config(self.root, token_env="HEALTH_TEST_TOKEN")
        os.environ["HEALTH_TEST_TOKEN"] = "secret"
        self.pipeline = Pipeline(self.config)
        self.server, _thread = start_dashboard(self.config, self.pipeline)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.pipeline.db.close()
        os.environ.pop("HEALTH_TEST_TOKEN", None)
        self.tmp.cleanup()

    def get(self, path: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_health_ok_without_token(self) -> None:
        heartbeat(self.pipeline.db, pid=os.getpid(),
                  started_at=utc_now().isoformat(), cycle=1)
        status, body = self.get("/api/health")
        self.assertEqual(status, 200)
        self.assertIn('"ok"', body)

    def test_health_503_when_stale(self) -> None:
        self.pipeline.db.set_meta("heartbeat_at", "2020-01-01T00:00:00+00:00")
        status, body = self.get("/api/health")
        self.assertEqual(status, 503)
        self.assertIn("stale", body)

    def test_ready_200_after_scan(self) -> None:
        self.pipeline.db.set_last_scan(utc_now().isoformat())
        status, _ = self.get("/api/ready")
        self.assertEqual(status, 200)

    def test_ready_503_without_scan(self) -> None:
        status, _ = self.get("/api/ready")
        self.assertEqual(status, 503)

    def test_status_still_requires_token(self) -> None:
        status, _ = self.get("/api/status")
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
