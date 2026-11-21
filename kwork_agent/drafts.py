"""Генерация текстов: отклик на заказ и карточка кворка.

Два режима:
  * online  — LLM (DeepSeek/OpenAI-совместимый), с few-shot из прошлых откликов;
  * offline — шаблон из данных заказа и профиля. Работает без ключа и без сети.

В обоих случаях текст НЕ отправляется автоматически: это черновик, решает человек.
"""

from __future__ import annotations

import re
from typing import Any

from .llm import LLMClient, LLMError
from .models import Project
from .scoring import Profile, score_project

MAX_REPLY_CHARS = 1500

REPLY_SYSTEM = """Ты — инженер-DevOps, пишешь отклик на заказ на фриланс-бирже.
Правила:
- русский язык, живой и конкретный, без воды, без самопохвалы, без «уважаемый клиент»;
- первое предложение — по сути задачи, показываешь что понял проблему;
- 1 короткий кейс «делал похожее» из профиля, без названий банков и клиентов;
- план работ 3-4 пункта в виде «- »;
- один уточняющий вопрос, который реально влияет на оценку;
- срок и стоимость — если в заказе есть бюджет, ориентируйся на него;
- максимум {limit} символов, без markdown-заголовков и списков с нумерацией."""


def _short(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _money(value: float | None) -> str:
    if not value:
        return "не указан"
    return f"{value:,.0f} ₽".replace(",", " ")


# ---------------------------------------------------------------------------
# Промпт для LLM
# ---------------------------------------------------------------------------
def build_reply_prompt(
    project: Project,
    profile: Profile,
    examples: list[str] | None = None,
) -> tuple[str, str]:
    """Возвращает (system, user) для LLM."""
    matched = ", ".join(project_matched(project, profile)) or "пересечений мало"
    system = REPLY_SYSTEM.format(limit=MAX_REPLY_CHARS)

    blocks = [
        f"ЗАКАЗ: {project.title}",
        f"КАТЕГОРИЯ: {project.category_name or '—'}",
        f"БЮДЖЕТ: {_money(project.budget)}",
        f"СРОК: {project.deadline_days or '—'} дн.",
        f"ОТКЛИКОВ УЖЕ: {project.offers_count or 0}",
        "",
        "ОПИСАНИЕ:",
        _short(project.description, 2500),
    ]
    if examples:
        blocks += ["", "ПРИМЕРЫ МОИХ УДАЧНЫХ ОТКЛИКОВ (тон и структура):"]
        blocks += [f"---\n{_short(e, 600)}" for e in examples[:3]]
    blocks += [
        "",
        f"МОЙ ПРОФИЛЬ: {profile.name}",
        _short(profile.summary, 600),
        f"РЕЛЕВАНТНЫЕ НАВЫКИ: {matched}",
        "",
        "Напиши отклик.",
    ]
    return system, "\n".join(blocks)


def project_matched(project: Project, profile: Profile) -> list[str]:
    return score_project(project, profile).matched


# ---------------------------------------------------------------------------
# Offline-шаблон
# ---------------------------------------------------------------------------
def offline_reply(project: Project, profile: Profile) -> str:
    """Черновик без LLM: аккуратная заготовка, которую надо доточить руками."""
    matched = project_matched(project, profile)
    skills_line = ", ".join(matched[:5])
    deadline = project.deadline_days or 14
    budget = project.budget

    plan = [
        "уточню доступы и текущую конфигурацию (без изменений в проде);",
        "соберу план работ и согласую окно на изменения;",
        "выполню работы по шагам с проверкой после каждого;",
        "оставлю инструкцию и, если нужно, автоматизирую рутину скриптом/пайплайном.",
    ]

    lines = [
        f"Здравствуйте! Задача «{_short(project.title, 90)}» понятна.",
        "",
        f"По профилю совпадает: {skills_line or 'нужно уточнить детали'}.",
        "Похожие задачи делал: настройка/миграция инфраструктуры, CI/CD и мониторинга "
        "в нагруженной среде — без простоев для пользователей.",
        "",
        "План:",
    ]
    lines += [f"- {step}" for step in plan]
    lines += [
        "",
        "Уточню: какие ограничения по окну работ и доступам? Это влияет на оценку.",
        "",
        f"Срок: около {deadline} дн."
        + (f" Стоимость: ориентируюсь на бюджет {_money(budget)}." if budget else ""),
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Карточка кворка (то, что публикуется как услуга)
# ---------------------------------------------------------------------------
CARD_SYSTEM = """Ты помогаешь DevOps-инженеру упаковать услугу для биржи Kwork.
Напиши карточку услуги: заголовок + описание + что входит + чего не входит + цена.
Требования: конкретика вместо общих слов, без обещаний «24/7» и «любые задачи»,
без упоминания банков и клиентов, русский язык, до 1200 символов."""


PRETTY_TOPICS = {
    "python": "Python",
    "kubernetes": "Kubernetes",
    "terraform": "Terraform",
    "ansible": "Ansible",
    "docker": "Docker",
    "linux": "Linux",
    "gitlab": "GitLab",
    "kafka": "Kafka",
    "postgresql": "PostgreSQL",
    "nginx": "Nginx",
    "vault_secrets": "Vault и секреты",
    "ci/cd": "CI/CD",
    "sre": "SRE и отказоустойчивость",
    "cloud": "Облака и виртуализация",
    "banking": "Финтех-интеграции",
    "migration": "Миграции инфраструктуры",
    "monitoring": "Мониторинг и алертинг",
    "logging": "Логирование и сбор логов",
    "security": "Безопасность инфраструктуры",
}


def pretty_topic(topic: str) -> str:
    key = (topic or "").strip().lower()
    if key in PRETTY_TOPICS:
        return PRETTY_TOPICS[key]
    return key[:1].upper() + key[1:] if key else "Услуга"


def offline_card(topic: str, profile: Profile, price: int) -> str:
    pretty = pretty_topic(topic)
    return "\n".join(
        [
            f"# {pretty}: настройка и сопровождение",
            "",
            "## Что сделаю",
            f"- разберу задачу и текущую конфигурацию по теме «{pretty}»;",
            "- предложу план работ и согласую окно изменений;",
            "- настрою, проверю результат на стенде и передам короткую инструкцию;",
            "- автоматизирую повторяющиеся шаги, если это оправдано.",
            "",
            "## Что нужно от вас",
            "- доступы и описание задачи;",
            "- окно на работы (для прода — согласованное).",
            "",
            "## Что не входит",
            "- разработка приложений и вёрстка;",
            "- закупка железа и лицензий.",
            "",
            "## Стоимость",
            f"от {price:,} ₽".replace(",", " "),
        ]
    )


# ---------------------------------------------------------------------------
# Фасад
# ---------------------------------------------------------------------------
def make_reply(
    project: Project,
    profile: Profile,
    *,
    llm: LLMClient | None = None,
    examples: list[str] | None = None,
) -> tuple[str, str]:
    """Возвращает (текст, модель). Модель 'offline-template' означает шаблон."""
    if llm and llm.available:
        system, user = build_reply_prompt(project, profile, examples)
        try:
            text = llm.chat(system, user)
            if text:
                return _short(text, MAX_REPLY_CHARS), llm.model
        except LLMError:
            pass
    return offline_reply(project, profile), "offline-template"


def make_card(
    topic: str,
    profile: Profile,
    price: int,
    *,
    llm: LLMClient | None = None,
    context: str = "",
) -> str:
    if llm and llm.available:
        try:
            text = llm.chat(
                CARD_SYSTEM,
                f"Тема услуги: {topic}\nМой профиль: {profile.name}\n"
                f"{profile.summary}\n\nРыночный контекст (что ищут):\n{context}\n\n"
                f"Цена от {price} ₽.",
            )
            if text:
                return text
        except LLMError:
            pass
    return offline_card(topic, profile, price)


def extract_problems(descriptions: list[str], limit: int = 12) -> list[tuple[str, int]]:
    """Грубый частотный анализ «болей» по описаниям заказов (для отчёта)."""
    stop = {
        "нужно", "надо", "нужен", "нужна", "есть", "сделать", "чтобы", "это",
        "для", "как", "что", "или", "все", "еще", "уже", "так", "тоже", "мне",
        "мы", "вы", "он", "она", "они", "по", "на", "из", "от", "до", "за",
        "с", "и", "в", "не", "а", "но", "же", "бы", "ли", "том", "этом",
        "который", "которая", "которые", "свой", "свои", "очень", "может",
        "будет", "будут", "нет", "да", "при", "без", "под", "над", "про",
    }
    counter: dict[str, int] = {}
    for text in descriptions:
        for word in re.findall(r"[а-яa-z]{5,}", (text or "").lower().replace("ё", "е")):
            if word in stop:
                continue
            counter[word] = counter.get(word, 0) + 1
    words = sorted(counter.items(), key=lambda kv: kv[1], reverse=True)[: limit * 3]
    return words[:limit]
