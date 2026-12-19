"""Загрузка конфигурации: TOML (stdlib tomllib) + переменные окружения."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "general": {
        "data_dir": "data",
        "reports_dir": "reports",
        "rate_file": "data/rate_limit.json",
    },
    "source": {
        "kwork": {
            "enabled": True,
            "base_url": "https://kwork.ru/projects",
            "categories": [],
            "max_pages": 30,
            "stop_after_known_pages": 2,
            "per_page": 12,
            "request_delay_seconds": 3.0,
            "jitter_seconds": 2.0,
            "max_retries": 3,
            "timeout_seconds": 25,
            "user_agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        }
    },
    "scoring": {
        "profile_path": "profile.toml",
        "notify_threshold": 45,
        "autodraft_threshold": 75,
        "preferred_categories": [11, 37, 38, 39, 40, 41, 80, 113, 255],
        "penalize_offer_overflow": 25,
        "saturation": 40,
        "core_weight": 6,
        "skill_scale": 70,
    },
    "notify": {
        "channels": ["desktop", "file"],
        "max_age_hours": 72,
        "desktop": {"enabled": True, "urgency_threshold": 75},
        "file": {"enabled": True, "path": "data/inbox.md"},
        "bark": {
            "enabled": False,
            "endpoint": "https://api.day.app/push",
            "device_key_env": "BARK_DEVICE_KEY",
            "group": "kwork",
            "ttl": 600,
            "level": "active",
            "level_high": "timeSensitive",
            "level_high_threshold": 85,
            "open_url": True,
            "sound": "",
        },
        "telegram": {
            "enabled": False,
            "token_env": "KWORK_TG_TOKEN",
            "chat_id_env": "KWORK_TG_CHAT_ID",
        },
        "webhook": {"enabled": False, "url_env": "KWORK_WEBHOOK_URL"},
    },
    "llm": {
        # По умолчанию выключено: пока это тестовый режим, запросы в API не нужны.
        "enabled": False,
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "max_tokens": 700,
        "temperature": 0.6,
        "timeout_seconds": 60,
        "daily_budget_rub": 0,
    },
    "web": {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 8099,
        "token_env": "KWORK_WEB_TOKEN",
        "allow_scan": True,
    },
    "service": {
        "log_path": "data/agent.log",
    },
    "scheduler": {
        "interval_seconds": 600,
        "quiet_hours": ["23:30", "08:00"],
        "notify_on_quiet_only_above": 85,
    },
}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _load_dotenv(path: Path) -> None:
    """Подхватывает .env рядом с конфигом. Уже заданные переменные не трогает."""
    if not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


class Config:
    """Обёртка над вложенным dict с доступом по точечному пути."""

    def __init__(self, raw: dict[str, Any], path: Path | None = None) -> None:
        self.raw = raw
        self.path = path
        # Абсолютный корень: от него строятся пути в systemd-юните,
        # логах и PID-файле, а относительные пути там недопустимы.
        self.root = (path.parent if path else Path.cwd()).resolve()

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Config":
        path = Path(path) if path else Path.cwd() / "config.toml"
        # Если рабочего конфига нет — берём пример, чтобы проект работал «из коробки».
        if not path.exists():
            example = path.with_name("config.example.toml")
            if example.exists():
                path = example
        raw = dict(DEFAULTS)
        if path.exists():
            with path.open("rb") as fh:
                user = tomllib.load(fh)
            raw = _merge(raw, user)
            _load_dotenv(path.parent / ".env")
            return cls(raw, path)
        _load_dotenv(Path.cwd() / ".env")
        return cls(raw, None)

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    # --- пути -----------------------------------------------------------
    def _resolve(self, value: str) -> Path:
        p = Path(value)
        return p if p.is_absolute() else (self.root / p)

    @property
    def data_dir(self) -> Path:
        d = self._resolve(str(self.get("general.data_dir", "data")))
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def reports_dir(self) -> Path:
        d = self._resolve(str(self.get("general.reports_dir", "reports")))
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kwork.db"

    @property
    def profile_path(self) -> Path:
        """Путь к профилю; если профиля нет — берём profile.example.toml."""
        raw = str(self.get("scoring.profile_path", "profile.toml"))
        path = Path(raw)
        path = path if path.is_absolute() else self.root / raw
        if not path.exists():
            example = path.with_name("profile.example.toml")
            if example.exists():
                return example
        return path

    # --- секреты --------------------------------------------------------
    def secret(self, dotted_env_key: str) -> str | None:
        """Значение из ENV по имени, указанному в конфиге (dotted path до *_env)."""
        env_name = self.get(dotted_env_key)
        if not env_name:
            return None
        value = os.environ.get(str(env_name))
        return value.strip() if value else None
