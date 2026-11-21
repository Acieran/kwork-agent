"""Аналитика рынка: на что есть спрос и какие карточки услуг выставлять.

Отчёт отвечает на вопрос «за что тут платят», карточки — это уже почти
готовый текст для публикации кворка (человек правит и публикует руками).
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import Config
from .db import DB
from .drafts import make_card, pretty_topic
from .llm import LLMClient
from .scoring import Profile

STOPWORDS = {
    "нужно", "надо", "нужен", "нужна", "нужны", "есть", "сделать", "чтобы", "это",
    "для", "как", "что", "или", "все", "еще", "уже", "так", "тоже", "мне", "мы",
    "вы", "они", "по", "на", "из", "от", "до", "за", "с", "и", "в", "не", "а",
    "но", "же", "бы", "ли", "том", "этом", "который", "которая", "которые",
    "свой", "свои", "очень", "может", "будет", "будут", "нет", "да", "при",
    "без", "под", "над", "про", "также", "если", "когда", "после", "перед",
    "можете", "хочу", "хотел", "работа", "работать", "проект", "задача", "задачу",
    "срок", "цена", "деньги", "оплата", "помощь", "помочь", "совсем", "просто",
    "этого", "этому", "этим", "кроме", "между", "через", "более", "менее",
    "время", "форме", "форму", "сайт", "сайте", "сайта",
}


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    index = (len(ordered) - 1) * p
    low = int(index)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


def _money(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:,.0f} ₽".replace(",", " ")


def collect_keywords(rows: Iterable[dict[str, Any]], limit: int = 40) -> Counter:
    """Частотность значимых слов: заголовок весит втрое."""
    counter: Counter = Counter()
    for row in rows:
        title_words = re.findall(r"[а-яa-z]{4,}", (row.get("title") or "").lower().replace("ё", "е"))
        body_words = re.findall(r"[а-яa-z]{5,}", (row.get("description") or "").lower().replace("ё", "е"))
        for word in title_words:
            if word not in STOPWORDS and not word.isdigit():
                counter[word] += 3
        for word in body_words:
            if word not in STOPWORDS and not word.isdigit():
                counter[word] += 1
    return Counter(dict(counter.most_common(limit)))


def build_report(
    config: Config,
    db: DB,
    profile: Profile,
    *,
    days: int = 30,
    path: Path | None = None,
) -> Path:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    rows = db.recent_descriptions(since, limit=5000)
    stats = db.stats()
    threshold = float(config.get("scoring.notify_threshold", 55))

    budgets = [float(r["budget"]) for r in rows if r.get("budget")]
    keywords = collect_keywords(rows)
    categories = db.by_category(since)

    scored_rows = db.list_projects(limit=5000)
    relevant = [r for r in scored_rows if (r.get("score") or 0) >= threshold]
    skill_counter: Counter = Counter()
    for row in scored_rows:
        for skill in _json_list(row.get("matched")):
            skill_counter[skill] += 1

    lines: list[str] = [
        f"# Анализ рынка Kwork за {days} дней",
        "",
        f"Сформирован: {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        "",
        "## Итоги",
        "",
        f"- Всего заказов в базе: **{stats['projects']}**",
        f"- За период: **{len(rows)}**",
        f"- Релевантных профилю (скор ≥ {threshold:g}): **{len(relevant)}** "
        f"({_pct(len(relevant), len(scored_rows))})",
        f"- Средний скор: **{stats['avg_score']}**",
        f"- Последний скан: {stats['last_scan']}",
        "",
        "## Бюджеты",
        "",
    ]
    if budgets:
        lines += [
            "| Показатель | Значение |",
            "|---|---|",
            f"| Медиана | {_money(statistics.median(budgets))} |",
            f"| Средний | {_money(statistics.fmean(budgets))} |",
            f"| 75-й перцентиль | {_money(_percentile(budgets, 0.75))} |",
            f"| Максимум | {_money(max(budgets))} |",
            f"| Заказов с бюджетом | {len(budgets)} из {len(rows)} |",
            "",
        ]
    else:
        lines += ["_Бюджеты пока не собраны._", ""]

    lines += ["## Категории", "", "| Категория | Заказов | Средний бюджет |", "|---|---:|---:|"]
    for cat in categories:
        name = cat.get("category_name") or "(без категории)"
        lines.append(f"| {name} | {cat['n']} | {_money(cat.get('avg_budget'))} |")
    lines.append("")

    lines += ["## Что чаще всего просят", "", "| Слово | Вес |", "|---|---:|"]
    for word, count in keywords.most_common(25):
        lines.append(f"| {word} | {count} |")
    lines += [
        "",
        "_Вес = вхождения в описания + 3× вхождения в заголовки._",
        "",
        "## Навыки, которые чаще всего совпали",
        "",
    ]
    if skill_counter:
        for skill, count in skill_counter.most_common(15):
            lines.append(f"- **{skill}** — в {count} заказах")
    else:
        lines.append("_Скоры ещё не посчитаны._")
    lines.append("")

    lines += ["## Топ релевантных заказов", ""]
    for row in relevant[:10]:
        lines.append(
            f"- [{row.get('score'):g}] {row.get('title')} — {_money(row.get('budget'))} "
            f"([ссылка]({row.get('url')}))"
        )
    lines += ["", "## Что с этим делать", ""]
    lines += _recommendations(config, keywords, profile, budgets, threshold, len(relevant))

    target = Path(path) if path else config.reports_dir / f"market-{datetime.now():%Y-%m-%d}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def _recommendations(
    config: Config,
    keywords: Counter,
    profile: Profile,
    budgets: list[float],
    threshold: float,
    relevant_count: int,
) -> list[str]:
    median = statistics.median(budgets) if budgets else 5000
    skill_names = {s.name.lower() for s in profile.skills}
    hot = [word for word, _ in keywords.most_common(40) if any(w in word or word in w for w in skill_names)]
    out: list[str] = []
    if relevant_count == 0:
        out.append(
            "- Релевантных заказов нет: проверь `profile.toml` (веса/синонимы) или расширь "
            "категории в `config.toml` (`source.kwork.categories`)."
        )
    if hot:
        out.append(f"- Тёплые темы под мой профиль: {', '.join(hot[:8])}.")
    out += [
        f"- Медианный бюджет {_money(median)} — это базовая цена за карточку услуги.",
        "- Порог уведомлений подобран так, чтобы не тонуть в шуме; правь "
        "`scoring.notify_threshold` в `config.toml`.",
        "- Дальше: `python -m kwork_agent cards` — соберёт черновики карточек услуг "
        "под эти темы (правишь и публикуешь руками).",
    ]
    return out


def build_cards(
    config: Config,
    db: DB,
    profile: Profile,
    *,
    llm: LLMClient | None = None,
    days: int = 30,
    limit: int = 10,
    path: Path | None = None,
) -> Path:
    """Черновики карточек кворков под темы со спросом."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    rows = db.recent_descriptions(since, limit=5000)
    keywords = collect_keywords(rows)
    budgets = [float(r["budget"]) for r in rows if r.get("budget")]
    median = statistics.median(budgets) if budgets else 5000
    base_price = max(500, int(round(median / 500.0)) * 500)

    # темы: навыки профиля, которые реально встречаются в спросе
    topic_pool: list[tuple[str, int]] = []
    text_corpus = " ".join(
        f"{r.get('title','')} {r.get('description','')}" for r in rows
    ).lower()
    for skill in profile.skills:
        name = skill.name
        needle = name.split("/")[0].strip().lower()
        hits = text_corpus.count(needle)
        if hits:
            topic_pool.append((name, hits))
    topic_pool.sort(key=lambda kv: kv[1], reverse=True)
    if not topic_pool:
        topic_pool = [(s.name, 0) for s in profile.skills[:limit]]

    lines = [
        f"# Черновики карточек Kwork под спрос (за {days} дн.)",
        "",
        f"Базовая цена по рынку: **{_money(base_price)}** (медиана бюджетов).",
        "Проверь правила площадки и опубликуй вручную; текст — заготовка.",
        "",
        "---",
        "",
    ]
    for topic, hits in topic_pool[:limit]:
        price = base_price if hits < 5 else base_price * 2
        context = ", ".join(w for w, _ in keywords.most_common(12))
        card = make_card(topic, profile, price=price, llm=llm, context=context)
        lines += [
            f"## {pretty_topic(topic)}  ·  упоминаний в спросе: {hits}",
            "",
            card,
            "",
            "---",
            "",
        ]
    target = Path(path) if path else config.reports_dir / f"cards-{datetime.now():%Y-%m-%d}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def _pct(part: int, total: int) -> str:
    if not total:
        return "0%"
    return f"{100 * part / total:.0f}%"


def _json_list(value: Any) -> list[str]:
    import json

    if not value:
        return []
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return []
    return [str(v) for v in parsed] if isinstance(parsed, list) else []
