"""Доменные модели. Чистые dataclass-ы, без зависимостей от БД и сети."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class Project:
    """Заказ (want) с площадки, нормализованный к общему виду."""

    source: str
    external_id: str
    title: str
    description: str = ""
    url: str = ""
    category_id: str = ""
    category_name: str = ""
    budget: float | None = None
    budget_max: float | None = None
    deadline_days: int | None = None
    offers_count: int | None = None
    buyer: str = ""
    buyer_url: str = ""
    published_at: str = ""
    expires_at: str = ""
    views: int | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def to_row(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("raw", None)
        return d

    def text_blob(self) -> str:
        return f"{self.title}\n{self.description}".strip()


@dataclass(slots=True)
class Score:
    project_id: int
    score: float
    matched: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "matched": self.matched,
            "reasons": self.reasons,
        }


_WS_RE = re.compile(r"[ \t\u00a0]+")


def normalize_text(text: str) -> str:
    """Приводит текст к виду, удобному для ключевого матчинга."""
    text = (text or "").lower().replace("ё", "е")
    text = _WS_RE.sub(" ", text)
    return text.strip()
