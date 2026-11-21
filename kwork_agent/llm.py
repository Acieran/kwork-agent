"""Клиент OpenAI-совместимого API (DeepSeek и аналоги) на stdlib.

Без SDK: один POST на /chat/completions. Если ключа нет или включён offline —
все методы возвращают None, и вызывающий код переходит на шаблоны.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .config import Config


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.enabled = bool(config.get("llm.enabled", False))
        self.base_url = str(config.get("llm.base_url", "https://api.deepseek.com/v1")).rstrip("/")
        self.model = str(config.get("llm.model", "deepseek-chat"))
        self.max_tokens = int(config.get("llm.max_tokens", 700))
        self.temperature = float(config.get("llm.temperature", 0.6))
        self.timeout = float(config.get("llm.timeout_seconds", 60))
        self.api_key = config.secret("llm.api_key_env")

    @property
    def available(self) -> bool:
        return bool(self.enabled and self.api_key)

    # ------------------------------------------------------------------
    def chat(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str | None:
        if not self.available:
            return None
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens or self.max_tokens,
            "temperature": self.temperature if temperature is None else temperature,
            "stream": False,
        }
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:500]
            raise LLMError(f"LLM HTTP {exc.code}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"LLM недоступен: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError(f"LLM вернул не-JSON: {exc}") from exc

        try:
            return str(data["choices"][0]["message"]["content"]).strip()
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"Неожиданный формат ответа LLM: {data}") from exc
