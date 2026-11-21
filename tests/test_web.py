"""Тесты веб-дашборда и API управления."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from kwork_agent.config import Config
from kwork_agent.models import Project
from kwork_agent.pipeline import Pipeline, ScanResult
from kwork_agent.web import start_dashboard

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "profile.toml"


def make_config(root: Path, *, token_env: str = "WEB_TEST_TOKEN") -> Config:
    (root / "config.toml").write_text(
        f"""
[general]
data_dir = "data"

[scoring]
profile_path = "{PROFILE}"
notify_threshold = 55

[notify]
channels = ["file"]

[notify.file]
path = "data/inbox.md"

[web]
enabled = true
host = "127.0.0.1"
port = 0
token_env = "{token_env}"
allow_scan = true

[service]
log_path = "data/agent.log"
""",
        encoding="utf-8",
    )
    return Config.load(root / "config.toml")


class DashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.pipeline = Pipeline(self.config)
        project_id, _ = self.pipeline.db.upsert_project(
            Project(
                source="kwork", external_id="w1", title="CI/CD и Kubernetes",
                description="GitLab CI, Docker", url="https://kwork.ru/projects/w1/view",
                category_id="37", category_name="Сервера и хостинг", budget=25000.0,
            )
        )
        from kwork_agent.models import Score
        self.pipeline.db.save_score(project_id, Score(project_id=project_id, score=77.0))
        self.server, self.thread = start_dashboard(self.config, self.pipeline)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.pipeline.db.close()
        os.environ.pop("WEB_TEST_TOKEN", None)
        self.tmp.cleanup()

    # --- helpers --------------------------------------------------------
    def get(self, path: str, *, token: str | None = None) -> tuple[int, str]:
        request = urllib.request.Request(self.base + path)
        if token:
            request.add_header("X-Token", token)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def post(self, path: str, payload: dict | None = None, *, token: str | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if token:
            request.add_header("X-Token", token)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            body = exc.read()
            return exc.code, json.loads(body) if body else {}

    # --- тесты ----------------------------------------------------------
    def test_index_page(self) -> None:
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("kwork-agent", body)
        self.assertIn("/api/status", body)

    def test_status_api(self) -> None:
        status, body = self.get("/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["db"]["projects"], 1)
        self.assertEqual(payload["scores"]["above_threshold"], 1)
        self.assertEqual(payload["recent_matches"][0]["score"], 77.0)
        self.assertIn("text", payload)

    def test_pause_and_resume(self) -> None:
        status, payload = self.post("/api/pause", {"minutes": 30, "reason": "тест"})
        self.assertEqual(status, 200)
        self.assertIn("until", payload)
        _, body = self.get("/api/status")
        self.assertTrue(json.loads(body)["control"]["paused"])

        status, _ = self.post("/api/resume")
        self.assertEqual(status, 200)
        _, body = self.get("/api/status")
        self.assertFalse(json.loads(body)["control"]["paused"])

    def test_scan_returns_accepted_and_records_result(self) -> None:
        fake = ScanResult(fetched=12, new=2, updated=10, scored=2)
        with mock.patch.object(Pipeline, "scan", return_value=fake), \
                mock.patch.object(Pipeline, "notify_pending", return_value=1):
            status, payload = self.post("/api/scan")
            self.assertEqual(status, 202)
            self.assertIn("запущен", payload["status"])
            deadline = time.monotonic() + 5
            result_text = ""
            while time.monotonic() < deadline:
                _, body = self.get("/api/status")
                control = json.loads(body)["control"]
                if not control["scan_running"]:
                    result_text = control.get("scan_result") or ""
                    break
                time.sleep(0.05)
        self.assertIn("новых 2", result_text)
        self.assertIn("уведомлений: 1", result_text)

    def test_doctor_api(self) -> None:
        status, body = self.get("/api/doctor")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("checks", payload)
        names = {item["name"] for item in payload["checks"]}
        self.assertIn("profile", names)

    def test_logs_endpoint(self) -> None:
        log_path = self.root / "data" / "agent.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("строка 1\nстрока 2\n", encoding="utf-8")
        status, body = self.get("/api/logs?lines=1")
        self.assertEqual(status, 200)
        self.assertEqual(body.strip(), "строка 2")

    def test_unknown_route(self) -> None:
        status, body = self.get("/api/nope")
        self.assertEqual(status, 404)
        self.assertIn("error", json.loads(body))

    def test_token_required_when_configured(self) -> None:
        os.environ["WEB_TEST_TOKEN"] = "s3cret"
        status, _ = self.get("/api/status")
        self.assertEqual(status, 401)
        status, _ = self.get("/api/status", token="wrong")
        self.assertEqual(status, 401)
        status, _ = self.get("/api/status", token="s3cret")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
