"""Тесты скоринга: релевантный заказ проходит порог, мусор — нет."""

from __future__ import annotations

import unittest
from pathlib import Path

from kwork_agent.models import Project
from kwork_agent.scoring import Profile, ScoringSettings, score_project

ROOT = Path(__file__).resolve().parent.parent
PROFILE = Profile.load(ROOT / "profile.toml")


def make(**kwargs) -> Project:
    base = dict(
        source="kwork",
        external_id="1",
        title="",
        description="",
        category_id="37",
        category_name="Сервера и хостинг",
        budget=30000.0,
        deadline_days=14,
        offers_count=3,
    )
    base.update(kwargs)
    return Project(**base)


class ScoreTests(unittest.TestCase):
    def test_devops_job_scores_high(self) -> None:
        project = make(
            title="Миграция Kubernetes-кластера и настройка мониторинга",
            description=(
                "Нужно перевести прод на новый кластер Kubernetes, настроить Helm, "
                "Terraform для инфраструктуры, Prometheus и Grafana, описать CI/CD "
                "в GitLab CI. Docker и Linux обязательны, Kafka и PostgreSQL плюсом."
            ),
        )
        score = score_project(project, PROFILE, ScoringSettings(preferred_categories={37}))
        self.assertGreaterEqual(score.score, 70, msg=score.reasons)
        self.assertIn("kubernetes", score.matched)
        self.assertIn("terraform", score.matched)
        self.assertTrue(score.reasons)

    def test_irrelevant_job_scores_low(self) -> None:
        project = make(
            title="Напишите произведение ремейк дорамы",
            description="Здравствуйте, напишите произведение ремейк дорамы про бессмертных.",
            category_id="73",
            budget=70000.0,
            offers_count=2,
            deadline_days=10,
        )
        score = score_project(project, PROFILE, ScoringSettings(preferred_categories={37}))
        self.assertLessEqual(score.score, 20, msg=score.reasons)
        self.assertEqual(score.matched, [])

    def test_junk_with_negative_terms_is_penalised(self) -> None:
        project = make(
            title="Вёрстка лендинга на WordPress, срочно и дёшево",
            description="Нужна вёрстка лендинга, WordPress, дизайн есть. Бюджет 800 рублей.",
            budget=800.0,
            offers_count=40,
            deadline_days=1,
        )
        score = score_project(project, PROFILE, ScoringSettings(preferred_categories={37}))
        self.assertLessEqual(score.score, 10, msg=score.reasons)

    def test_matches_whole_words_only(self) -> None:
        project = make(
            title="Kubernetes чек-лист для новичков",
            description="Опишите, что такое kubernetes.",
            category_id="5",
            budget=1000.0,
            offers_count=30,
            deadline_days=1,
        )
        score = score_project(project, PROFILE)
        self.assertIn("kubernetes", score.matched)
        # «k8s» не должно матчиться внутри других слов
        project2 = make(title="Продвижение k8sforever", description="текст")
        self.assertNotIn("kubernetes", score_project(project2, PROFILE).matched)

    def test_score_always_in_range(self) -> None:
        for budget in (None, 0.0, 800.0, 500_000.0):
            for offers in (None, 0, 3, 50):
                score = score_project(make(budget=budget, offers_count=offers), PROFILE)
                self.assertGreaterEqual(score.score, 0)
                self.assertLessEqual(score.score, 100)

    def test_profile_has_skills(self) -> None:
        self.assertGreater(len(PROFILE.skills), 10)
        self.assertGreater(PROFILE.max_raw, 0)


if __name__ == "__main__":
    unittest.main()
