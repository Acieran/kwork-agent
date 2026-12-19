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

    def test_beget_site_recovery_example_passes(self) -> None:
        project = make(
            title="Поднять сайт после сбоя на Бегет",
            description=(
                "Шаг 1. Подготовка нового сервера. Создайте новый VPS (в панели Beget "
                "в разделе «Облако» → «Создать» либо на сторонней площадке). "
                "Выберите тот же дистрибутив Linux (например, Ubuntu или Debian), "
                "который использовался на прежнем сервере. Установите и настройте "
                "базовый стек ПО: веб-сервер (Nginx / Apache), СУБД "
                "(MySQL / MariaDB / PostgreSQL), язык программирования и "
                "интерпретаторы (PHP, Node.js, Python и т. д.)."
            ),
            category_id="38",
            category_name="Доработка и настройка сайта",
            budget=3000.0,
            offers_count=5,
            deadline_days=7,
        )
        score = score_project(project, PROFILE, ScoringSettings(price_min=3000))
        self.assertGreaterEqual(score.score, 70, msg=score.reasons)
        for skill in ("sysadmin", "site_ops", "postgresql", "webstack", "nodejs"):
            self.assertIn(skill, score.matched, msg=score.reasons)
        self.assertNotIn("ниже моего минимума", " ".join(score.reasons))

    def test_russian_word_forms_match(self) -> None:
        project = make(
            title="Нужно настроить сервера",
            description="Перенос сайта, бэкапы, MySQL, Apache, PHP, Node.js, базы данных",
            category_id="38",
            budget=5000.0,
        )
        score = score_project(project, PROFILE, ScoringSettings(price_min=3000))
        for skill in ("sysadmin", "site_ops", "postgresql", "webstack", "nodejs"):
            self.assertIn(skill, score.matched, msg=score.reasons)

    def test_wordpress_site_recovery_passes_with_server_stack(self) -> None:
        project = make(
            title="Восстановить сайт на WordPress после сбоя на сервере",
            description=(
                "Нужно перенести сайт на новый VPS, настроить Ubuntu, Nginx, PHP, MySQL, "
                "сделать бэкап и восстановить работу сайта."
            ),
            category_id="38",
            budget=4000.0,
            offers_count=4,
            deadline_days=7,
        )
        score = score_project(project, PROFILE, ScoringSettings(price_min=3000))
        self.assertGreaterEqual(score.score, 45, msg=score.reasons)

    def test_cheap_vps_setup_stays_low(self) -> None:
        project = make(
            title="Настройка VPS",
            description="Нужно настроить VPS, поставить панель.",
            category_id="255",
            category_name="Сервера и хостинг",
            budget=500.0,
            offers_count=5,
        )
        score = score_project(project, PROFILE, ScoringSettings(price_min=3000))
        self.assertLess(score.score, 45, msg=score.reasons)

    def test_profile_has_skills(self) -> None:
        self.assertGreater(len(PROFILE.skills), 10)
        self.assertGreater(PROFILE.max_raw, 0)


if __name__ == "__main__":
    unittest.main()
