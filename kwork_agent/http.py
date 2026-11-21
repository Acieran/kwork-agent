"""Вежливый HTTP-клиент: ретраи, бэкофф, ограничение частоты, счётчик ошибок.

Намеренно только stdlib: проект должен запускаться без установки зависимостей.
"""

from __future__ import annotations

import gzip
import random
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field


class FetchError(RuntimeError):
    """Базовая ошибка загрузки."""


class RateLimited(FetchError):
    """Площадка явно просит сбавить темп (403/429)."""


class ParseError(RuntimeError):
    """Не удалось разобрать ответ."""


@dataclass
class PoliteFetcher:
    user_agent: str
    timeout: float = 25.0
    retries: int = 3
    delay: float = 3.0
    jitter: float = 2.0
    accept_language: str = "ru-RU,ru;q=0.9,en;q=0.5"
    _last_request_at: float = field(default=0.0, init=False, repr=False)
    failure_streak: int = field(default=0, init=False)

    # ------------------------------------------------------------------
    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": self.accept_language,
            "Accept-Encoding": "gzip, deflate",
            "Connection": "close",
        }
        if extra:
            headers.update(extra)
        return headers

    def _sleep_between(self) -> None:
        """Пауза между запросами: базовая задержка + джиттер + догон."""
        gap = self.delay + random.uniform(0, max(self.jitter, 0))
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < gap:
            time.sleep(gap - elapsed)
        self._last_request_at = time.monotonic()

    # ------------------------------------------------------------------
    def get(self, url: str, extra_headers: dict[str, str] | None = None) -> str:
        """Загружает URL как текст (UTF-8), соблюдая темп и ретраи."""
        last_error: Exception | None = None
        for attempt in range(1, max(self.retries, 1) + 1):
            self._sleep_between()
            request = urllib.request.Request(url, headers=self._headers(extra_headers))
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                    encoding = response.headers.get("Content-Encoding", "")
                    raw = _decompress(raw, encoding)
                    self.failure_streak = 0
                    return raw.decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code in (403, 429):
                    self.failure_streak += 1
                    if attempt >= self.retries:
                        raise RateLimited(
                            f"HTTP {exc.code} на {url}: площадка ограничивает доступ"
                        ) from exc
                    backoff = max(self.delay, 5.0) * (2 ** attempt)
                    time.sleep(min(backoff, 120.0))
                elif 400 <= exc.code < 500:
                    raise FetchError(f"HTTP {exc.code} на {url}: {exc.reason}") from exc
                else:
                    if attempt >= self.retries:
                        raise FetchError(
                            f"HTTP {exc.code} на {url} после {attempt} попыток"
                        ) from exc
                    time.sleep(2.0 ** attempt)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt >= self.retries:
                    raise FetchError(f"Сеть недоступна: {url}: {exc}") from exc
                time.sleep(2.0 ** attempt)
        raise FetchError(f"Не удалось загрузить {url}: {last_error}")


def _decompress(raw: bytes, encoding: str) -> bytes:
    encoding = (encoding or "").lower()
    if "gzip" in encoding:
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    if "deflate" in encoding:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS) if raw else raw
    return raw
