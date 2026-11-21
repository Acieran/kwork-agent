"""Тесты генерации текстов: офлайн-шаблон, промпт, деградация LLM."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from kwork_agent.config import Config
from kwork_agent.drafts import (
    MAX_REPLY_CHARS,
    build_reply_prompt,
    make_card,
    make_reply,
    offline_card,
    offline_reply,
    pretty_topic,
)
from kwork_agent.llm import LLMClient, LLMError
from kwork_agent.models import Project
from kwork_agent.scoring import Profile

ROOT = Path(__file__).resolve().parent.parent
PROFILE = Profile.load(ROOT / "profile.toml")


def devops_project() -> Project:
    return Project(
        source="kwork",
        external_id="1",
        title="Миграция Kubernetes-кластера",
        description="Нужен Kubernetes, Helm, Terraform, Prometheus, CI/CD в GitLab.",
        budget=40000.0,
        deadline_days=14,
        offers_count=2,
        category_id="37",
        category_name="Сервера и хостинг",
    )


class OfflineDraftTests(unittest.TestCase):
    def test_reply_contains_plan_and_skills(self) -> None:
        text = offline_reply(devops_project(), PROFILE)
        self.assertIn("План:", text)
        self.assertIn("kubernetes", text)
        self.assertIn("40 000", text)
        self.assertLessEqual(len(text), MAX_REPLY_CHARS)

    def test_reply_without_budget(self) -> None:
        project = devops_project()
        project.budget = None
        text = offline_reply(project, PROFILE)
        self.assertNotIn("Стоимость", text)

    def test_prompt_contains_task_and_examples(self) -> None:
        system, user = build_reply_prompt(
            devops_project(), PROFILE, examples=["пример отклика"]
        )
        self.assertIn(str(MAX_REPLY_CHARS), system)
        self.assertIn("Миграция Kubernetes", user)
        self.assertIn("пример отклика", user)
        self.assertIn("kubernetes", user.lower())

    def test_make_reply_falls_back_without_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Config.load(Path(tmp) / "missing.toml")  # дефолты, без ключа
            llm = LLMClient(config)
            self.assertFalse(llm.available)
            text, model = make_reply(devops_project(), PROFILE, llm=llm)
            self.assertEqual(model, "offline-template")
            self.assertTrue(text)

    def test_make_reply_falls_back_when_api_unreachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            config_path.write_text(
                '[llm]\nenabled = true\nbase_url = "http://127.0.0.1:9/v1"\ntimeout_seconds = 2\n',
                encoding="utf-8",
            )
            os.environ["KWORK_TEST_KEY"] = "test-key"
            try:
                config = Config.load(config_path)
                config.raw["llm"]["api_key_env"] = "KWORK_TEST_KEY"
                llm = LLMClient(config)
                self.assertTrue(llm.available)
                text, model = make_reply(devops_project(), PROFILE, llm=llm)
                self.assertEqual(model, "offline-template")
                self.assertTrue(text)
            finally:
                os.environ.pop("KWORK_TEST_KEY", None)

    def test_disabled_llm_makes_no_request_even_with_key(self) -> None:
        """Главный инвариант тестового режима: выключено значит ни одного вызова."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            config_path.write_text(
                '[llm]\nenabled = false\nbase_url = "http://127.0.0.1:9/v1"\n',
                encoding="utf-8",
            )
            os.environ["KWORK_DISABLED_KEY"] = "test-key"
            try:
                config = Config.load(config_path)
                config.raw["llm"]["api_key_env"] = "KWORK_DISABLED_KEY"
                llm = LLMClient(config)
                self.assertFalse(llm.available)
                with mock.patch.object(LLMClient, "chat") as patched:
                    text, model = make_reply(devops_project(), PROFILE, llm=llm)
                    patched.assert_not_called()
                self.assertEqual(model, "offline-template")
                self.assertTrue(text)
            finally:
                os.environ.pop("KWORK_DISABLED_KEY", None)

    def test_llm_error_raised_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            config_path.write_text(
                '[llm]\nenabled = true\nbase_url = "http://127.0.0.1:9/v1"\ntimeout_seconds = 2\n',
                encoding="utf-8",
            )
            os.environ["KWORK_TEST_KEY2"] = "test-key"
            try:
                config = Config.load(config_path)
                config.raw["llm"]["api_key_env"] = "KWORK_TEST_KEY2"
                with self.assertRaises(LLMError):
                    LLMClient(config).chat("system", "user")
            finally:
                os.environ.pop("KWORK_TEST_KEY2", None)


class CardTests(unittest.TestCase):
    def test_pretty_topic(self) -> None:
        self.assertEqual(pretty_topic("ci/cd"), "CI/CD")
        self.assertEqual(pretty_topic("kubernetes"), "Kubernetes")
        self.assertEqual(pretty_topic("неизвестное"), "Неизвестное")

    def test_offline_card_structure(self) -> None:
        card = offline_card("kubernetes", PROFILE, 15000)
        self.assertIn("Kubernetes", card)
        self.assertIn("Что сделаю", card)
        self.assertIn("15 000", card)

    def test_make_card_offline(self) -> None:
        card = make_card("monitoring", PROFILE, price=8000)
        self.assertIn("Мониторинг", card)


if __name__ == "__main__":
    unittest.main()
