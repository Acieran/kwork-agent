"""Алерты о тихих отказах агента.

Идея: скан может «работать» и при этом не приносить заказов — ошибка площадки,
пустая выдача, зависший цикл. Обычные уведомления в этом случае молчат, поэтому
нужен отдельный контур: условия проверяются каждый цикл, а состояние хранится в
`meta`, чтобы не спамить и присылать «снова в норме».

Правила (все настраиваются в `[alerts]`):

- `scan_error` — в мете лежит `last_error`;
- `scan_stale` — последний скан старше `scan_stale_minutes`;
- `no_new_orders` — новых заказов нет дольше `no_new_orders_hours`.

Дедупликация: пока алерт «горит», повтор не чаще `cooldown_minutes`; при смене
текста ошибки — сразу. Когда условие ушло — одно сообщение о восстановлении.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Config
from .db import DB


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass(slots=True)
class AlertDecision:
    name: str
    active: bool
    title: str
    body: str


def _last_project_at(db: DB) -> datetime | None:
    row = db.conn.execute("SELECT max(first_seen_at) FROM projects").fetchone()
    return _parse(row[0]) if row and row[0] else None


def evaluate(config: Config, db: DB) -> list[AlertDecision]:
    """Считает условия. Ничего не отправляет и не меняет состояние."""
    decisions: list[AlertDecision] = []

    error = (db.get_meta("last_error") or "").strip()
    decisions.append(
        AlertDecision(
            name="scan_error",
            active=bool(error),
            title="kwork-agent: ошибка скана",
            body=error[:300],
        )
    )

    stale_minutes = float(config.get("alerts.scan_stale_minutes", 45))
    total = int(db.conn.execute("SELECT count(*) FROM projects").fetchone()[0])
    last_scan = _parse(db.get_meta("last_scan_at"))
    if last_scan is None:
        stale = total > 0
        age_text = "сканов ещё не было, а заказы в базе есть"
    else:
        age = (_now() - last_scan).total_seconds() / 60
        stale = age > stale_minutes
        age_text = f"последний скан {age:.0f} мин назад (порог {stale_minutes:.0f})"
    decisions.append(
        AlertDecision(
            name="scan_stale",
            active=stale,
            title="kwork-agent: скан не идёт",
            body=age_text,
        )
    )

    hours = float(config.get("alerts.no_new_orders_hours", 72))
    last_project = _last_project_at(db)
    if not total or last_project is None:
        idle = False
        idle_text = ""
    else:
        idle_hours = (_now() - last_project).total_seconds() / 3600
        idle = idle_hours > hours
        idle_text = f"{idle_hours:.0f} ч без новых заказов (порог {hours:.0f})"
    decisions.append(
        AlertDecision(
            name="no_new_orders",
            active=idle,
            title="kwork-agent: нет новых заказов",
            body=idle_text or "проверь выдачу Kwork и фильтр категорий",
        )
    )
    return decisions


def _fingerprint(decision: AlertDecision) -> str:
    return hashlib.sha1(decision.body.encode("utf-8")).hexdigest()[:12]


def check_alerts(
    config: Config,
    db: DB,
    notifier: Any,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> list[str]:
    """Проверяет условия и шлёт то, что положено. Возвращает список действий."""
    if not config.get("alerts.enabled", True):
        return []
    cooldown = timedelta(minutes=float(config.get("alerts.cooldown_minutes", 360)))
    now = _now()
    actions: list[str] = []

    for decision in evaluate(config, db):
        state_key = f"alert.{decision.name}.state"
        sent_key = f"alert.{decision.name}.sent_at"
        fp_key = f"alert.{decision.name}.fingerprint"
        state = db.get_meta(state_key) or "ok"
        sent_at = _parse(db.get_meta(sent_key))
        fingerprint = _fingerprint(decision) if decision.active else ""

        if decision.active:
            changed = fingerprint != (db.get_meta(fp_key) or "")
            expired = sent_at is None or (now - sent_at) >= cooldown
            if force or state != "firing" or changed or expired:
                if not dry_run:
                    notifier.send_alert(decision.title, decision.body, group="kwork-alerts")
                    db.set_meta(state_key, "firing")
                    db.set_meta(sent_key, now.isoformat())
                    db.set_meta(fp_key, fingerprint)
                    db.log_event("alert_sent", payload={"name": decision.name})
                actions.append(f"sent:{decision.name}")
        elif state == "firing":
            if not dry_run:
                notifier.send_alert(
                    "✅ kwork-agent: снова в норме",
                    f"Алерт «{decision.name}» снят",
                    group="kwork-alerts",
                )
                db.set_meta(state_key, "ok")
                db.log_event("alert_recovered", payload={"name": decision.name})
            actions.append(f"recovered:{decision.name}")

    return actions
