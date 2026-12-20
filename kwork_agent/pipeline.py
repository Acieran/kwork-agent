"""Оркестрация: скан -> сохранение -> скоринг -> уведомления -> черновики.

CLI и демон вызывают одни и те же методы — логика живёт здесь.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from .config import Config
from .db import DB
from .drafts import make_reply
from .http import FetchError, RateLimited
from .llm import LLMClient
from .models import Project
from .notify import Notifier, notice_from_row
from .overrides import OverrideError, ScoringOverrides, apply as apply_overrides, load as load_overrides
from .scoring import Profile, ScoringSettings, score_project
from .source_kwork import KworkSource, utc_now_iso
from .status import PAUSED_KEY, PAUSED_UNTIL_KEY, PAUSE_REASON_KEY, utc_now


@dataclass
class ScanResult:
    fetched: int = 0
    new: int = 0
    updated: int = 0
    scored: int = 0
    notified: int = 0
    errors: list[str] = field(default_factory=list)
    per_category: Counter = field(default_factory=Counter)

    def summary(self) -> str:
        parts = [
            f"получено {self.fetched}",
            f"новых {self.new}",
            f"обновлено {self.updated}",
            f"оценено {self.scored}",
            f"уведомлений {self.notified}",
        ]
        if self.errors:
            parts.append(f"ошибок {len(self.errors)}")
        return ", ".join(parts)


class Pipeline:
    def __init__(self, config: Config, db: DB | None = None) -> None:
        self.config = config
        self.db = db or DB(config.db_path)
        self._base_profile = Profile.load(self._profile_path())
        self._base_settings = ScoringSettings.from_config(config)
        self.overrides_path = config.data_dir / "scoring_overrides.toml"
        self.overrides = ScoringOverrides()
        self.profile = self._base_profile
        self.settings = self._base_settings
        self.reload_scoring()
        self.source = KworkSource(config)
        self.llm = LLMClient(config)
        self.notifier = Notifier(config, self.db)

    # ------------------------------------------------------------------
    def _profile_path(self) -> str:
        return str(self.config.profile_path)

    def reload_scoring(self) -> None:
        """Перечитать overrides и применить к профилю/настройкам."""
        try:
            self.overrides = load_overrides(self.overrides_path)
        except OverrideError as exc:
            log.warning("scoring overrides: %s", exc)
            self.overrides = ScoringOverrides()
        self.profile, self.settings = apply_overrides(
            self._base_profile, self._base_settings, self.overrides
        )

    @property
    def notify_threshold(self) -> float:
        override = self.overrides.settings.get("notify_threshold")
        if override is not None:
            return float(override)
        return float(self.config.get("scoring.notify_threshold", 45))

    @property
    def autodraft_threshold(self) -> float:
        return float(self.config.get("scoring.autodraft_threshold", 75))

    # ------------------------------------------------------------------
    def scan(
        self,
        *,
        max_pages: int | None = None,
        score: bool = True,
        should_stop: Callable[[], bool] | None = None,
    ) -> ScanResult:
        """Один проход по площадке.

        Инкрементальность: выдача отсортирована по свежести, поэтому если
        несколько страниц подряд не дали новых заказов — дальше не листаем.
        В установившемся режиме это 1–3 запроса на цикл вместо 28.

        `should_stop` проверяется между страницами и проектами: по SIGTERM
        контейнер останавливается за секунды, а не ждёт окончания скана.
        """
        result = ScanResult()
        if max_pages is not None:
            self.source.max_pages = max_pages
        stop_after = int(self.config.get("source.kwork.stop_after_known_pages", 2) or 0)
        known_streak = 0
        current_category: Any = object()
        aborted = False

        def stopping() -> bool:
            return bool(should_stop and should_stop())

        pages = self.source.iter_pages()
        try:
            while True:
                # Проверка ДО next(): иначе первая страница скачается даже
                # при уже полученном SIGTERM.
                if stopping():
                    aborted = True
                    break
                try:
                    page = next(pages)
                except StopIteration:
                    break
                if page.category != current_category:
                    current_category = page.category
                    known_streak = 0
                page_new = 0
                for project in page.projects:
                    if stopping():
                        aborted = True
                        break
                    project_id, is_new = self.db.upsert_project(project)
                    result.fetched += 1
                    result.per_category[project.category_name or project.category_id] += 1
                    if is_new:
                        result.new += 1
                        page_new += 1
                        if score:
                            self._score_one(project_id, project)
                            result.scored += 1
                    else:
                        result.updated += 1

                if aborted:
                    break
                if stop_after:
                    known_streak = 0 if page_new else known_streak + 1
                    if known_streak >= stop_after:
                        self.db.log_event(
                            "scan_incremental_stop",
                            payload={"page": page.page, "known_streak": known_streak},
                        )
                        break
        except RateLimited as exc:
            result.errors.append(f"лимит площадки: {exc}")
            self.db.log_event("scan_rate_limited", payload={"error": str(exc)})
        except FetchError as exc:
            result.errors.append(f"сеть: {exc}")
            self.db.log_event("scan_failed", payload={"error": str(exc)})
        finally:
            pages.close()

        if aborted:
            self.db.log_event("scan_aborted", payload={"fetched": result.fetched})

        self.db.set_last_scan(utc_now_iso())
        self.db.log_event(
            "scan_done",
            payload={
                "fetched": result.fetched,
                "new": result.new,
                "errors": result.errors,
                "aborted": aborted,
            },
        )
        return result

    def _score_one(self, project_id: int, project: Project) -> float:
        score = score_project(project, self.profile, self.settings)
        score.project_id = project_id
        self.db.save_score(project_id, score)
        return score.score

    def rescore_all(self, *, limit: int = 5000) -> int:
        """Пересчитать скоры после правки profile.toml."""
        rows = self.db.list_projects(limit=limit)
        count = 0
        for row in rows:
            project = _row_to_project(row)
            self._score_one(int(row["id"]), project)
            count += 1
        return count

    # ------------------------------------------------------------------
    def notify_pending(self, *, threshold: float | None = None, limit: int = 25) -> int:
        """Разослать уведомления по новым заказам выше порога."""
        threshold = self.notify_threshold if threshold is None else threshold
        max_age = float(self.config.get("notify.max_age_hours", 0) or 0)
        rows = self.db.unnotified_above(
            threshold, limit=limit, max_age_hours=max_age or None
        )
        sent = 0
        for row in rows:
            notice = notice_from_row(row)
            results = self.notifier.send(notice)
            if any(v == "sent" for v in results.values()):
                sent += 1
        return sent

    def draft(self, project_id: int, *, note: bool = True) -> tuple[str, str]:
        """Черновик отклика. Возвращает (текст, модель).

        При note=True карточка заказа дописывается в файл-инбокс, но заказ НЕ
        помечается уведомлённым — иначе последующие пушы о нём заглохнут.
        """
        row = self.db.get_project(project_id)
        if not row:
            raise KeyError(f"заказ {project_id} не найден")
        project = _row_to_project(row)
        examples = [d["text"] for d in self._recent_drafts()]
        text, model = make_reply(project, self.profile, llm=self.llm, examples=examples)
        self.db.save_draft(project_id, text, model=model)
        self.db.log_event("draft_created", project_id=project_id, payload={"model": model})
        if note:
            score_row = self.db.conn.execute(
                "SELECT score, matched, reasons FROM scores WHERE project_id=?",
                (project_id,),
            ).fetchone()
            notice = notice_from_row({**row, **(dict(score_row) if score_row else {})})
            self.notifier.append_note(notice)
        return text, model

    def _recent_drafts(self, limit: int = 3) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT text FROM drafts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    def is_quiet_now(self, now: datetime | None = None) -> bool:
        return quiet_now(self.config, now)

    # ------------------------------------------------------------------
    def is_paused(self) -> bool:
        """Пауза уведомлений. Истёкший срок паузы снимается сам."""
        if self.db.get_meta(PAUSED_KEY) != "1":
            return False
        until = self.db.get_meta(PAUSED_UNTIL_KEY)
        if until:
            try:
                deadline = datetime.fromisoformat(until)
            except ValueError:
                deadline = None
            if deadline and deadline <= utc_now():
                self.resume()
                return False
        return True

    def pause(self, minutes: int | None = None, reason: str = "") -> str:
        """Ставит уведомления на паузу. Возвращает момент окончания или ''."""
        until = (utc_now() + timedelta(minutes=minutes)).isoformat() if minutes else ""
        self.db.set_meta(PAUSED_KEY, "1")
        self.db.set_meta(PAUSED_UNTIL_KEY, until)
        self.db.set_meta(PAUSE_REASON_KEY, reason)
        self.db.log_event("paused", payload={"until": until, "reason": reason})
        return until

    def resume(self) -> None:
        self.db.set_meta(PAUSED_KEY, "0")
        self.db.set_meta(PAUSED_UNTIL_KEY, "")
        self.db.set_meta(PAUSE_REASON_KEY, "")
        self.db.log_event("resumed")


def quiet_now(config: Config, now: datetime | None = None) -> bool:
    """Попадает ли текущее время в «тихие часы» из конфига."""
    start, end = (config.get("scheduler.quiet_hours", ["23:30", "08:00"]) or [])[:2]
    current = (now or datetime.now()).strftime("%H:%M")
    if start > end:  # интервал через полночь
        return current >= start or current < end
    return start <= current < end


def _row_to_project(row: dict[str, Any]) -> Project:
    return Project(
        source=row.get("source") or "kwork",
        external_id=str(row.get("external_id") or ""),
        title=row.get("title") or "",
        description=row.get("description") or "",
        url=row.get("url") or "",
        category_id=str(row.get("category_id") or ""),
        category_name=row.get("category_name") or "",
        budget=row.get("budget"),
        budget_max=row.get("budget_max"),
        deadline_days=row.get("deadline_days"),
        offers_count=row.get("offers_count"),
        buyer=row.get("buyer") or "",
        buyer_url=row.get("buyer_url") or "",
        published_at=row.get("published_at") or "",
        expires_at=row.get("expires_at") or "",
        views=row.get("views"),
    )
