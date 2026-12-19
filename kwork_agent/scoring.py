"""Скоринг заказов под профиль исполнителя.

Детерминированный, объяснимый, без внешних зависимостей: набор навыков с
весами + бонусы (категория, бюджет, свежесть) + штрафы (негативные темы,
перегрев откликами). Каждое слагаемое попадает в reasons — иначе порог
невозможно откалибровать.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import Project, Score, normalize_text

WORD_CHARS = "0-9a-zа-я"


@dataclass(slots=True)
class Skill:
    name: str
    weight: float
    aliases: list[str] = field(default_factory=list)
    _patterns: list[re.Pattern[str]] = field(default_factory=list, repr=False)

    def compile(self) -> None:
        seen: set[str] = set()
        patterns: list[re.Pattern[str]] = []
        for alias in [self.name, *self.aliases]:
            normalized = normalize_text(alias)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            if normalized.endswith("*"):
                # «сервер*» ловит сервер, сервера, серверов, сервере и т.п.
                stem = normalized[:-1]
                if not stem:
                    continue
                patterns.append(
                    re.compile(
                        rf"(?<![{WORD_CHARS}]){re.escape(stem)}[0-9a-zа-я]{{0,5}}"
                        rf"(?![{WORD_CHARS}])"
                    )
                )
            else:
                patterns.append(
                    re.compile(
                        rf"(?<![{WORD_CHARS}]){re.escape(normalized)}(?![{WORD_CHARS}])"
                    )
                )
        self._patterns = patterns

    def matches(self, text: str) -> bool:
        return any(p.search(text) for p in self._patterns)


@dataclass(slots=True)
class NegativeTerm:
    term: str
    penalty: float
    _pattern: re.Pattern[str] | None = field(default=None, repr=False)

    def compile(self) -> None:
        normalized = normalize_text(self.term)
        self._pattern = re.compile(
            rf"(?<![{WORD_CHARS}]){re.escape(normalized)}(?![{WORD_CHARS}])"
        )

    def matches(self, text: str) -> bool:
        return bool(self._pattern and self._pattern.search(text))


@dataclass(slots=True)
class Profile:
    name: str = "Исполнитель"
    summary: str = ""
    skills: list[Skill] = field(default_factory=list)
    negative: list[NegativeTerm] = field(default_factory=list)
    price_min: float = 0.0

    @property
    def max_raw(self) -> float:
        return sum(s.weight for s in self.skills) or 1.0

    @classmethod
    def load(cls, path: str | Path) -> "Profile":
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"Профиль не найден: {path}")
        with path.open("rb") as fh:
            raw = tomllib.load(fh)

        meta = raw.get("profile", {}) or {}
        skills = []
        for item in raw.get("skill", []) or []:
            skill = Skill(
                name=str(item.get("name", "")).strip(),
                weight=float(item.get("weight", 1)),
                aliases=[str(a) for a in (item.get("aliases") or [])],
            )
            if skill.name:
                skill.compile()
                skills.append(skill)

        negatives = []
        for item in raw.get("negative_term", []) or []:
            term = NegativeTerm(
                term=str(item.get("term", "")).strip(),
                penalty=float(item.get("penalty", 10)),
            )
            if term.term:
                term.compile()
                negatives.append(term)

        return cls(
            name=str(meta.get("name", "Исполнитель")),
            summary=str(meta.get("summary", "")),
            skills=skills,
            negative=negatives,
            price_min=float(meta.get("price_min", 0)),
        )


@dataclass(slots=True)
class ScoringSettings:
    preferred_categories: set[int] = field(default_factory=set)
    offer_overflow: int = 25
    price_min: float = 0.0
    saturation: float = 45.0   # сколько «веса навыков» считать полным покрытием
    core_weight: float = 8.0   # навык с таким весом считается профильным
    skill_scale: float = 70.0  # максимум баллов, которые дают навыки

    @classmethod
    def from_config(cls, config: Any) -> "ScoringSettings":
        return cls(
            preferred_categories={
                int(c) for c in (config.get("scoring.preferred_categories") or [])
            },
            offer_overflow=int(config.get("scoring.penalize_offer_overflow", 25)),
            price_min=float(config.get("scoring.price_min", 0) or 0),
            saturation=float(config.get("scoring.saturation", 45) or 45),
            core_weight=float(config.get("scoring.core_weight", 8) or 8),
            skill_scale=float(config.get("scoring.skill_scale", 70) or 70),
        )


def score_project(
    project: Project, profile: Profile, settings: ScoringSettings | None = None
) -> Score:
    """Считает релевантность заказа профилю: 0..100 + объяснение."""
    settings = settings or ScoringSettings()
    text = normalize_text(project.text_blob())
    title = normalize_text(project.title)

    matched: list[str] = []
    core_matched: list[str] = []
    reasons: list[str] = []
    raw = 0.0

    for skill in profile.skills:
        if not skill.matches(text):
            continue
        matched.append(skill.name)
        gained = skill.weight
        raw += gained
        if skill.weight >= settings.core_weight:
            core_matched.append(skill.name)
        reasons.append(f"+{gained:g} навык «{skill.name}»")
        if skill.matches(title):
            raw += gained * 0.4
            reasons.append(f"+{gained * 0.4:g} «{skill.name}» в заголовке")

    # Навыки дают до skill_scale баллов; saturation — «полное покрытие».
    coverage = min(1.0, raw / settings.saturation) if settings.saturation > 0 else 0.0
    score = settings.skill_scale * coverage
    if raw:
        reasons.append(
            f"покрытие профиля {coverage * 100:.0f}% ({raw:g} из {settings.saturation:g} веса)"
        )

    # --- бонусы ---------------------------------------------------------
    try:
        category_id = int(project.category_id)
    except (TypeError, ValueError):
        category_id = -1
    if category_id in settings.preferred_categories:
        score += 8
        reasons.append("+8 приоритетная категория")

    budget = project.budget or 0
    if budget >= 20000:
        score += 10
        reasons.append(f"+10 бюджет {budget:,.0f} ₽".replace(",", " "))
    elif budget >= 8000:
        score += 6
        reasons.append(f"+6 бюджет {budget:,.0f} ₽".replace(",", " "))
    elif budget >= 3000:
        score += 3
        reasons.append(f"+3 бюджет {budget:,.0f} ₽".replace(",", " "))
    elif budget and budget < 1500:
        score -= 12
        reasons.append(f"-12 слишком дёшево ({budget:,.0f} ₽)".replace(",", " "))

    low_price = settings.price_min or profile.price_min
    if budget and low_price and budget < low_price:
        score -= 10
        reasons.append(f"-10 бюджет ниже моего минимума ({low_price:,.0f} ₽)".replace(",", " "))

    offers = project.offers_count or 0
    if offers <= 3:
        score += 5
        reasons.append(f"+5 мало откликов ({offers})")
    elif offers > settings.offer_overflow:
        score -= 10
        reasons.append(f"-10 перегрев откликами ({offers})")

    if project.deadline_days and 3 <= project.deadline_days <= 30:
        score += 2
        reasons.append(f"+2 адекватный срок ({project.deadline_days} дн.)")

    # --- штрафы ---------------------------------------------------------
    for term in profile.negative:
        if term.matches(text):
            score -= term.penalty
            reasons.append(f"-{term.penalty:g} стоп-тема «{term.term}»")

    # --- предохранители -------------------------------------------------
    if not matched:
        score = min(score, 15)
        reasons.append("нет пересечений с профилем — не выше 15")
    elif not core_matched:
        score = min(score, 45)
        reasons.append("нет профильных навыков — не выше 45")

    score = max(0.0, min(100.0, score))
    return Score(
        project_id=0,
        score=round(score, 1),
        matched=matched,
        reasons=reasons,
    )


def score_all(
    projects: list[Project],
    profile: Profile,
    settings: ScoringSettings | None = None,
) -> list[Score]:
    return [score_project(p, profile, settings) for p in projects]
