"""Источник данных Kwork: заказы лежат JSON-ом внутри HTML в window.stateData.

Стратегия: тянем обычную HTML-страницу /projects (с пагинацией и фильтром
по категориям), вытаскиваем встроенный JSON, не парсим DOM. Это устойчиво
к смене вёрстки и не требует браузера.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator

from .config import Config
from .http import FetchError, ParseError, PoliteFetcher
from .models import Project

STATE_RE = re.compile(r"window\.stateData\s*=\s*\{")
PROJECT_URL = "https://kwork.ru/projects/{}/view"


@dataclass
class KworkPage:
    page: int
    total: int
    last_page: int
    category: int | None = None
    projects: list[Project] = field(default_factory=list)


def extract_state(html: str) -> dict[str, Any]:
    """Достаёт объект window.stateData из HTML."""
    decoder = json.JSONDecoder()
    for match in STATE_RE.finditer(html):
        start = match.start() + len("window.stateData=")
        try:
            obj, _ = decoder.raw_decode(html[start:])
        except ValueError:
            continue
        if isinstance(obj, dict) and "wantsListData" in obj:
            return obj
    raise ParseError("window.stateData с wantsListData не найден — изменилась вёрстка")


def build_category_map(categories: Any) -> dict[str, str]:
    """id категории -> человекочитаемое имя (верхний уровень + подкатегории)."""
    mapping: dict[str, str] = {}
    if not isinstance(categories, dict):
        return mapping

    def walk(node: dict[str, Any]) -> None:
        cat_id = node.get("id") or node.get("CATID")
        name = node.get("name")
        if cat_id is not None and name:
            mapping[str(cat_id)] = str(name)
        for child in node.get("cats") or []:
            if isinstance(child, dict):
                walk(child)

    for value in categories.values():
        if isinstance(value, dict):
            walk(value)
    return mapping


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _iso(value: Any) -> str:
    """'2026-11-21 18:03:27' -> '2026-11-21T18:03:27' (как есть, без сдвигов TZ)."""
    if not value:
        return ""
    text = str(value).strip().replace(" ", "T")
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return ""
    return text


def parse_project(item: dict[str, Any], categories: dict[str, str]) -> Project:
    """Один элемент pagination.data -> Project."""
    category_id = str(item.get("category_id") or "")
    user = item.get("user") or {}
    buyer = str(user.get("username") or "")
    external_id = str(item.get("id") or "")
    return Project(
        source="kwork",
        external_id=external_id,
        title=str(item.get("name") or "").strip(),
        description=str(item.get("description") or "").strip(),
        url=PROJECT_URL.format(external_id),
        category_id=category_id,
        category_name=categories.get(category_id, ""),
        budget=_as_float(item.get("priceLimit")),
        budget_max=_as_float(item.get("possiblePriceLimit")),
        deadline_days=_as_int(item.get("max_days")),
        offers_count=_as_int(item.get("getWantsActiveCount")),
        buyer=buyer,
        buyer_url=str(item.get("wantUserGetProfileUrl") or ""),
        published_at=_iso(item.get("date_create")),
        expires_at=_iso(item.get("date_expire")),
        views=_as_int(item.get("views_dirty")),
        raw=item,
    )


def parse_page(html: str) -> KworkPage:
    state = extract_state(html)
    wants = state.get("wantsListData") or {}
    pagination = wants.get("pagination") or {}
    categories = build_category_map(state.get("categories"))
    rows = pagination.get("data") or []
    projects = [
        parse_project(row, categories) for row in rows if isinstance(row, dict)
    ]
    return KworkPage(
        page=_as_int(pagination.get("current_page")) or 1,
        total=_as_int(pagination.get("total")) or len(projects),
        last_page=_as_int(pagination.get("last_page")) or 1,
        projects=projects,
    )


class KworkSource:
    """Загрузчик страниц Kwork с соблюдением темпа запросов."""

    name = "kwork"

    def __init__(self, config: Config) -> None:
        self.config = config
        settings = config.get("source.kwork", {}) or {}
        self.base_url = str(settings.get("base_url", "https://kwork.ru/projects"))
        self.categories = [int(c) for c in settings.get("categories", [11]) or []]
        self.max_pages = int(settings.get("max_pages", 5))
        self.fetcher = PoliteFetcher(
            user_agent=str(settings.get("user_agent", "Mozilla/5.0")),
            timeout=float(settings.get("timeout_seconds", 25)),
            retries=int(settings.get("max_retries", 3)),
            delay=float(settings.get("request_delay_seconds", 3.0)),
            jitter=float(settings.get("jitter_seconds", 2.0)),
        )

    # ------------------------------------------------------------------
    def url_for(self, page: int, category: int | None = None) -> str:
        params: list[str] = []
        if category is not None:
            params.append(f"c={category}")
        if page > 1:
            params.append(f"page={page}")
        query = "&".join(params)
        return f"{self.base_url}?{query}" if query else self.base_url

    def fetch_page(self, page: int, category: int | None = None) -> KworkPage:
        html = self.fetcher.get(self.url_for(page, category))
        return parse_page(html)

    def iter_pages(self) -> Iterator[KworkPage]:
        """Идёт по страницам: сначала общий список, затем категории из конфига.

        Выдача отсортирована по свежести, поэтому вызывающий код может
        остановиться, как только пошли уже известные заказы.
        """
        seen_projects = 0
        for category in self.categories or [None]:
            for page in range(1, self.max_pages + 1):
                fetched = self.fetch_page(page, category)
                fetched.category = category
                if not fetched.projects:
                    break
                seen_projects += len(fetched.projects)
                yield fetched
                if page >= fetched.last_page:
                    break
        if seen_projects == 0:
            raise FetchError("Ни одного проекта не получено — вероятно, изменился формат")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
