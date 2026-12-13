"""Каналы уведомлений: рабочий стол, файл-инбокс, Bark, Telegram, webhook.

Все каналы опциональны и перечисляются в конфиге `notify.channels`.
Ошибка отправки не роняет скан: пишем статус в БД и продолжаем.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Config
from .db import DB

CHANNEL_ORDER = ("desktop", "file", "bark", "telegram", "webhook")


def _money(value: float | None) -> str:
    if not value:
        return "бюджет не указан"
    return f"{value:,.0f} ₽".replace(",", " ")


def _clean(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass
class Notice:
    project: dict[str, Any]
    score: float
    matched: list[str]
    reasons: list[str]

    @property
    def title(self) -> str:
        return _clean(self.project.get("title") or "", 120)

    @property
    def url(self) -> str:
        return self.project.get("url") or ""

    def short_line(self) -> str:
        budget = _money(self.project.get("budget"))
        offers = self.project.get("offers_count") or 0
        deadline = self.project.get("deadline_days")
        deadline_txt = f" · {deadline} дн." if deadline else ""
        return f"{budget} · откликов: {offers}{deadline_txt}"

    def body(self) -> str:
        parts = [
            f"Скор {self.score:g}/100 — {self.title}",
            self.short_line(),
        ]
        category = self.project.get("category_name")
        if category:
            parts.append(f"Категория: {category}")
        if self.matched:
            parts.append(f"Совпало: {', '.join(self.matched[:6])}")
        if self.url:
            parts.append(self.url)
        return "\n".join(parts)

    def markdown(self) -> str:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        lines = [
            f"### [{self.score:g}] {self.title}",
            f"`{stamp}` · {self.short_line()}",
        ]
        if self.project.get("category_name"):
            lines.append(f"Категория: {self.project['category_name']}")
        if self.matched:
            lines.append(f"Совпало: {', '.join(self.matched[:8])}")
        if self.reasons:
            lines.append("")
            lines.append("Почему: " + "; ".join(self.reasons[:8]))
        description = _clean(self.project.get("description") or "", 300)
        if description:
            lines += ["", description]
        if self.url:
            lines += ["", f"[Открыть заказ]({self.url})"]
        return "\n".join(lines) + "\n\n---\n"

    # --- для пуш-каналов (Bark): заголовок и тело покороче ----------------
    def push_title(self) -> str:
        return _clean(f"[{self.score:g}] {self.title}", 60)

    def push_body(self) -> str:
        parts = [self.short_line()]
        category = self.project.get("category_name")
        if category:
            parts.append(_clean(str(category), 40))
        if self.matched:
            parts.append("Матч: " + ", ".join(self.matched[:5]))
        description = _clean(self.project.get("description") or "", 180)
        if description:
            parts.append(description)
        return "\n".join(parts)


class Notifier:
    def __init__(self, config: Config, db: DB) -> None:
        self.config = config
        self.db = db
        self.channels = [
            c for c in (config.get("notify.channels") or ["desktop", "file"])
            if c in CHANNEL_ORDER
        ]

    # ------------------------------------------------------------------
    def append_note(self, notice: Notice) -> None:
        """Дописать карточку в файл-инбокс, не помечая заказ как уведомлённый.

        Используется командой `draft`: ручная генерация черновика не должна
        гасить будущие уведомления о том же заказе.
        """
        if not self.config.get("notify.file.enabled", True):
            return
        ok, error = self._file(notice)
        self.db.log_event(
            "inbox_note",
            project_id=int(notice.project.get("id") or 0) or None,
            payload={"ok": ok, "error": error},
        )

    def send(self, notice: Notice, channels: list[str] | None = None) -> dict[str, str]:
        """Отправляет уведомление во все каналы. Возвращает channel -> status."""
        results: dict[str, str] = {}
        targets = channels or self.channels
        project_id = int(notice.project["id"])
        for channel in targets:
            if self.db.already_notified(project_id, channel):
                results[channel] = "already"
                continue
            try:
                ok, error = self._dispatch(channel, notice)
            except Exception as exc:  # noqa: BLE001 - канал не должен ронять скан
                ok, error = False, f"{type(exc).__name__}: {exc}"
            status = "sent" if ok else f"error: {error}"
            self.db.mark_notified(project_id, channel, "sent" if ok else "error", error)
            self.db.log_event("notify", project_id=project_id, payload={"channel": channel, "ok": ok})
            results[channel] = status
        return results

    # --- служебные алерты (вне заказов) --------------------------------
    def send_alert(
        self,
        title: str,
        body: str,
        *,
        url: str = "",
        group: str = "kwork-alerts",
        channels: list[str] | None = None,
    ) -> dict[str, str]:
        """Уведомление о состоянии агента.

        Не пишет в `notifications` (там внешний ключ на заказ) и не зависит от
        порога скоринга — иначе алерт о поломке сам упирался бы в фильтр.
        """
        results: dict[str, str] = {}
        for channel in channels or self.channels:
            try:
                ok, error = self._dispatch_alert(channel, title, body, url, group)
            except Exception as exc:  # noqa: BLE001 - алерт не должен ронять цикл
                ok, error = False, f"{type(exc).__name__}: {exc}"
            results[channel] = "sent" if ok else f"error: {error}"
            self.db.log_event(
                "alert_notify",
                payload={"channel": channel, "ok": ok, "title": _clean(title, 60)},
            )
        return results

    def _dispatch_alert(
        self, channel: str, title: str, body: str, url: str, group: str
    ) -> tuple[bool, str | None]:
        if channel == "bark":
            return self._bark_alert(title, body, url, group)
        if channel == "file":
            return self._file_alert(title, body)
        if channel == "desktop":
            return self._desktop_alert(title, body)
        if channel == "webhook":
            return self._webhook_alert(title, body, url)
        return False, f"канал {channel} не поддерживает алерты"

    def _bark_alert(
        self, title: str, body: str, url: str, group: str
    ) -> tuple[bool, str | None]:
        if not self.config.get("notify.bark.enabled", False):
            return False, "канал выключен"
        device_key = self.config.secret("notify.bark.device_key_env")
        if not device_key:
            return False, "не задан BARK_DEVICE_KEY"
        endpoint = str(self.config.get("notify.bark.endpoint", "https://api.day.app/push"))
        payload: dict[str, Any] = {
            "device_key": device_key,
            "title": _clean(title, 60),
            "body": _clean(body, 220),
            "group": group,
            "level": "active",
            "ttl": 0,
        }
        if url:
            payload["url"] = url
        return self._post_json_checked(endpoint, payload, timeout=15)

    def _file_alert(self, title: str, body: str) -> tuple[bool, str | None]:
        if not self.config.get("notify.file.enabled", True):
            return False, "канал выключен"
        path = Path(str(self.config.get("notify.file.path", "data/inbox.md")))
        if not path.is_absolute():
            path = self.config.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"### ⚠️ {title}\n`{stamp}` · служебный алерт\n\n{body}\n\n---\n")
        return True, None

    def _desktop_alert(self, title: str, body: str) -> tuple[bool, str | None]:
        if not self.config.get("notify.desktop.enabled", True):
            return False, "канал выключен"
        binary = shutil.which("notify-send")
        if not binary:
            return False, "notify-send не найден"
        try:
            proc = subprocess.run(
                [binary, "-a", "kwork-agent", "-u", "critical", "-t", "0", title, body],
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        if proc.returncode != 0:
            return False, (proc.stderr or "").strip()[:200] or f"код {proc.returncode}"
        return True, None

    def _webhook_alert(self, title: str, body: str, url: str) -> tuple[bool, str | None]:
        if not self.config.get("notify.webhook.enabled", False):
            return False, "канал выключен"
        target = self.config.secret("notify.webhook.url_env")
        if not target:
            return False, "не задан KWORK_WEBHOOK_URL"
        payload = {"type": "alert", "title": title, "text": body, "url": url}
        return self._post_json(target, payload, timeout=15)

    def _dispatch(self, channel: str, notice: Notice) -> tuple[bool, str | None]:
        if channel == "desktop":
            return self._desktop(notice)
        if channel == "file":
            return self._file(notice)
        if channel == "bark":
            return self._bark(notice)
        if channel == "telegram":
            return self._telegram(notice)
        if channel == "webhook":
            return self._webhook(notice)
        return False, f"неизвестный канал {channel}"

    # --- desktop --------------------------------------------------------
    def _desktop(self, notice: Notice) -> tuple[bool, str | None]:
        if not self.config.get("notify.desktop.enabled", True):
            return False, "канал выключен"
        binary = shutil.which("notify-send")
        if not binary:
            return False, "notify-send не найден"
        loud = self.config.get("notify.desktop.urgency_threshold", 75)
        urgency = "critical" if notice.score >= float(loud) else "normal"
        try:
            proc = subprocess.run(
                [binary, "-a", "kwork-agent", "-u", urgency, "-t", "12000",
                 f"Kwork {notice.score:g}/100 — заказ", notice.body()],
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        if proc.returncode != 0:
            return False, (proc.stderr or "").strip()[:200] or f"код {proc.returncode}"
        return True, None

    # --- file -----------------------------------------------------------
    def _file(self, notice: Notice) -> tuple[bool, str | None]:
        if not self.config.get("notify.file.enabled", True):
            return False, "канал выключен"
        raw_path = str(self.config.get("notify.file.path", "data/inbox.md"))
        path = Path(raw_path)
        if not path.is_absolute():
            path = self.config.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(notice.markdown())
        return True, None

    # --- bark (iOS, api.day.app) ----------------------------------------
    def _bark(self, notice: Notice) -> tuple[bool, str | None]:
        """Пуш через Bark: POST JSON на endpoint с device_key.

        Тап по уведомлению открывает заказ (параметр `url`), если включено.
        """
        if not self.config.get("notify.bark.enabled", False):
            return False, "канал выключен"
        device_key = self.config.secret("notify.bark.device_key_env")
        if not device_key:
            return False, "не задан BARK_DEVICE_KEY"
        endpoint = str(self.config.get("notify.bark.endpoint", "https://api.day.app/push"))

        high_threshold = float(self.config.get("notify.bark.level_high_threshold", 85))
        level = str(self.config.get("notify.bark.level", "active"))
        if notice.score >= high_threshold:
            level = str(self.config.get("notify.bark.level_high", level))

        payload: dict[str, Any] = {
            "device_key": device_key,
            "title": notice.push_title(),
            "body": notice.push_body(),
            "group": str(self.config.get("notify.bark.group", "kwork")),
            "ttl": int(self.config.get("notify.bark.ttl", 600)),
            "level": level,
        }
        if self.config.get("notify.bark.open_url", True) and notice.url:
            payload["url"] = notice.url
        sound = str(self.config.get("notify.bark.sound", "") or "")
        if sound:
            payload["sound"] = sound

        return self._post_json_checked(endpoint, payload, timeout=15)

    # --- telegram -------------------------------------------------------
    def _telegram(self, notice: Notice) -> tuple[bool, str | None]:
        if not self.config.get("notify.telegram.enabled", False):
            return False, "канал выключен"
        token = self.config.secret("notify.telegram.token_env")
        chat_id = self.config.secret("notify.telegram.chat_id_env")
        if not token or not chat_id:
            return False, "не заданы KWORK_TG_TOKEN / KWORK_TG_CHAT_ID"
        payload = {
            "chat_id": chat_id,
            "text": notice.body(),
            "disable_web_page_preview": True,
        }
        return self._post_json(
            f"https://api.telegram.org/bot{token}/sendMessage", payload, timeout=15
        )

    # --- webhook --------------------------------------------------------
    def _webhook(self, notice: Notice) -> tuple[bool, str | None]:
        if not self.config.get("notify.webhook.enabled", False):
            return False, "канал выключен"
        url = self.config.secret("notify.webhook.url_env")
        if not url:
            return False, "не задан KWORK_WEBHOOK_URL"
        payload = {
            "score": notice.score,
            "title": notice.title,
            "url": notice.url,
            "budget": notice.project.get("budget"),
            "matched": notice.matched,
            "reasons": notice.reasons,
        }
        return self._post_json(url, payload, timeout=15)

    @staticmethod
    def _post_json(url: str, payload: dict[str, Any], timeout: float) -> tuple[bool, str | None]:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if 200 <= response.status < 300:
                    return True, None
                return False, f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, str(exc)

    @staticmethod
    def _post_json_checked(
        url: str, payload: dict[str, Any], timeout: float
    ) -> tuple[bool, str | None]:
        """POST с разбором тела ответа.

        Bark отвечает HTTP 200/400 и телом `{"code": 200, "message": "..."}`,
        поэтому одного статуса мало — смотрим ещё и `code`.
        """
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        body = ""
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            detail = _bark_detail(body)
            return False, f"HTTP {exc.code}{': ' + detail if detail else ''}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, str(exc)

        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return True, None  # не JSON, но HTTP 2xx — считаем доставленным
        code = data.get("code")
        if code in (None, 200):
            return True, None
        return False, f"code {code}: {data.get('message', '')}"


def _bark_detail(body: str) -> str:
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return body[:200]
    return str(data.get("message") or data.get("code") or "")[:200]


def notice_from_row(row: dict[str, Any]) -> Notice:
    matched = _json_list(row.get("matched"))
    reasons = _json_list(row.get("reasons"))
    return Notice(
        project=row,
        score=float(row.get("score") or 0),
        matched=matched,
        reasons=reasons,
    )


def _json_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [str(v) for v in parsed] if isinstance(parsed, list) else []
