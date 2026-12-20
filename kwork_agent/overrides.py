"""Переопределения скоринга из дашборда.

Веб-интерфейс не редактирует `profile.toml` и `config.toml` (там комментарии и
ручные правки), а пишет отдельный файл в `data/`:

    [scoring]
    notify_threshold = 45
    price_min = 3000
    saturation = 40
    core_weight = 6
    skill_scale = 70

    [weights]
    python = 10
    sysadmin = 8

Приоритет: базовые файлы → этот файл. Удаление файла возвращает базовые
значения. Файл в git не попадает, входит в бэкап `data/`.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .scoring import Profile, ScoringSettings, Skill

SETTING_KEYS = (
    "notify_threshold",
    "price_min",
    "saturation",
    "core_weight",
    "skill_scale",
)

RANGES: dict[str, tuple[float, float]] = {
    "notify_threshold": (0.0, 100.0),
    "price_min": (0.0, 1_000_000.0),
    "saturation": (1.0, 500.0),
    "core_weight": (0.0, 50.0),
    "skill_scale": (0.0, 100.0),
}

WEIGHT_RANGE = (0.0, 30.0)


class OverrideError(ValueError):
    """Ошибка валидации переопределений."""


@dataclass
class ScoringOverrides:
    weights: dict[str, float] = field(default_factory=dict)
    settings: dict[str, float] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not self.weights and not self.settings


def load(path: str | Path) -> ScoringOverrides:
    path = Path(path)
    if not path.exists():
        return ScoringOverrides()
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise OverrideError(f"не читается {path}: {exc}") from exc
    weights_raw = raw.get("weights") or {}
    settings_raw = raw.get("scoring") or {}
    if not isinstance(weights_raw, dict) or not isinstance(settings_raw, dict):
        raise OverrideError("weights/scoring должны быть таблицами")
    try:
        weights = {str(k): float(v) for k, v in weights_raw.items()}
        settings = {str(k): float(v) for k, v in settings_raw.items()}
    except (TypeError, ValueError) as exc:
        raise OverrideError(f"значения должны быть числами: {exc}") from exc
    return ScoringOverrides(weights=weights, settings=settings)


def validate(profile: Profile, overrides: ScoringOverrides) -> list[str]:
    errors: list[str] = []
    names = {skill.name for skill in profile.skills}
    for name, weight in overrides.weights.items():
        if name not in names:
            errors.append(f"неизвестный навык: {name}")
            continue
        low, high = WEIGHT_RANGE
        if not (low <= weight <= high):
            errors.append(f"вес {name} вне диапазона {low:g}..{high:g}: {weight:g}")
    for key, value in overrides.settings.items():
        if key not in SETTING_KEYS:
            errors.append(f"неизвестный параметр: {key}")
            continue
        low, high = RANGES[key]
        if not (low <= value <= high):
            errors.append(f"{key} вне диапазона {low:g}..{high:g}: {value:g}")
    return errors


def from_payload(payload: Any) -> ScoringOverrides:
    """Собрать оверрайды из JSON-тела запроса (без валидации значений)."""
    if not isinstance(payload, dict):
        raise OverrideError("ожидался объект")
    weights_raw = payload.get("weights", {})
    settings_raw = payload.get("settings", {})
    if weights_raw is None:
        weights_raw = {}
    if settings_raw is None:
        settings_raw = {}
    if not isinstance(weights_raw, dict) or not isinstance(settings_raw, dict):
        raise OverrideError("weights/settings должны быть объектами")
    try:
        weights = {str(k): float(v) for k, v in weights_raw.items()}
        settings = {str(k): float(v) for k, v in settings_raw.items()}
    except (TypeError, ValueError) as exc:
        raise OverrideError(f"значения должны быть числами: {exc}") from exc
    return ScoringOverrides(weights=weights, settings=settings)


def apply(
    profile: Profile, settings: ScoringSettings, overrides: ScoringOverrides
) -> tuple[Profile, ScoringSettings]:
    """Новые Profile/ScoringSettings с учётом оверрайдов (базовые не мутируют)."""
    skills: list[Skill] = []
    for skill in profile.skills:
        weight = overrides.weights.get(skill.name, skill.weight)
        item = Skill(name=skill.name, weight=float(weight), aliases=list(skill.aliases))
        item.compile()
        skills.append(item)
    price_min = overrides.settings.get("price_min")
    new_profile = Profile(
        name=profile.name,
        summary=profile.summary,
        skills=skills,
        negative=profile.negative,
        price_min=float(price_min) if price_min is not None else profile.price_min,
    )
    changes: dict[str, float] = {}
    for key in ("price_min", "saturation", "core_weight", "skill_scale"):
        if key in overrides.settings:
            changes[key] = float(overrides.settings[key])
    new_settings = replace(settings, **changes)
    return new_profile, new_settings


def dump(overrides: ScoringOverrides) -> str:
    lines: list[str] = []
    if overrides.settings:
        lines.append("[scoring]")
        for key in SETTING_KEYS:
            if key in overrides.settings:
                lines.append(f"{key} = {overrides.settings[key]:g}")
        lines.append("")
    if overrides.weights:
        lines.append("[weights]")
        for name in sorted(overrides.weights):
            key = name if all(c.isalnum() or c in "_/" for c in name) else f'"{name}"'
            lines.append(f"{key} = {overrides.weights[name]:g}")
        lines.append("")
    return "\n".join(lines)


def save_atomic(path: str | Path, overrides: ScoringOverrides) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        backup.write_bytes(path.read_bytes())
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(dump(overrides), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def reset(path: str | Path) -> bool:
    path = Path(path)
    if path.exists():
        path.unlink()
        return True
    return False
