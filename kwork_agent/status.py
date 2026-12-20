"""Снимок состояния агента: то, что показывает `status`, `doctor` и дашборд.

Один источник правды для консоли и веба — чтобы не расходились показания.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Config
from .db import DB
from .scoring import Profile

HEARTBEAT_KEY = "heartbeat_at"
PID_KEY = "daemon_pid"
STARTED_KEY = "daemon_started_at"
CYCLE_KEY = "cycle_count"
ERROR_KEY = "last_error"
PAUSED_KEY = "paused"
PAUSED_UNTIL_KEY = "paused_until"
PAUSE_REASON_KEY = "pause_reason"


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_matches(pid: int) -> bool:
    """Защита от переиспользования PID: смотрим командную строку процесса."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"kwork_agent" in raw or b"kwork-agent" in raw


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _age_seconds(value: str | None) -> int | None:
    dt = _parse(value)
    if not dt:
        return None
    return int((utc_now() - dt).total_seconds())


def _human_age(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds} с назад"
    if seconds < 3600:
        return f"{seconds // 60} мин назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч назад"
    return f"{seconds // 86400} дн назад"


# ---------------------------------------------------------------------------
def channel_state(config: Config, db: DB) -> list[dict[str, Any]]:
    """Готовность каналов: включён, есть ли секрет, когда последний раз работал."""
    rows = {
        r["channel"]: dict(r)
        for r in db.conn.execute(
            """SELECT channel, status, error, MAX(created_at) AS created_at
               FROM notifications GROUP BY channel"""
        ).fetchall()
    }
    channels: list[dict[str, Any]] = []
    for name in ("bark", "file", "desktop", "telegram", "webhook"):
        enabled = bool(config.get(f"notify.{name}.enabled", name in ("file", "desktop")))
        secret_required = {"bark": "notify.bark.device_key_env",
                           "telegram": "notify.telegram.token_env",
                           "webhook": "notify.webhook.url_env"}.get(name)
        secret_ok = True
        if secret_required:
            secret_ok = bool(config.secret(secret_required))
        last = rows.get(name, {})
        channels.append(
            {
                "name": name,
                "enabled": enabled,
                "ready": enabled and secret_ok,
                "configured": bool(enabled),
                "last_status": last.get("status"),
                "last_error": last.get("error"),
                "last_at": last.get("created_at"),
            }
        )
    return channels


def _matches_since(config: Config) -> str | None:
    """Окно для «топа» на обзоре: старые заказы туда не попадают."""
    try:
        days = float(config.get("web.matches_days", 14) or 0)
    except (TypeError, ValueError):
        days = 14.0
    if days <= 0:
        return None
    return (utc_now() - timedelta(days=days)).replace(microsecond=0).isoformat()


def snapshot(config: Config, db: DB, *, recent: int = 10) -> dict[str, Any]:
    stats = db.stats()
    threshold = float(config.get("scoring.notify_threshold", 55))
    interval = int(config.get("scheduler.interval_seconds", 600))

    pid = db.get_meta(PID_KEY)
    heartbeat_age = _age_seconds(db.get_meta(HEARTBEAT_KEY))
    scan_age = _age_seconds(db.get_meta("last_scan_at"))

    alive = False
    if pid and pid.isdigit():
        candidate = int(pid)
        # PID мог достаться чужому процессу, поэтому смотрим ещё и heartbeat:
        # свежая отметка означает, что демон реально работает.
        fresh_heartbeat = heartbeat_age is not None and heartbeat_age <= max(interval * 2, 300)
        alive = pid_alive(candidate) and (process_matches(candidate) or fresh_heartbeat)

    paused = db.get_meta(PAUSED_KEY) == "1"
    paused_until = _parse(db.get_meta(PAUSED_UNTIL_KEY))
    if paused and paused_until and paused_until <= utc_now():
        paused = False  # срок паузы истёк

    if not alive:
        health = "stopped"
    elif heartbeat_age is None or heartbeat_age > max(interval * 2, 300):
        health = "stale"
    elif paused:
        health = "paused"
    elif scan_age is not None and scan_age > max(interval * 3, 900):
        health = "degraded"
    else:
        health = "ok"

    above = db.conn.execute(
        "SELECT COUNT(*) FROM scores WHERE score >= ?", (threshold,)
    ).fetchone()[0]
    pending = len(db.unnotified_above(threshold, limit=1000))

    return {
        "generated_at": utc_now().isoformat(),
        "health": health,
        "threshold": threshold,
        "interval_seconds": interval,
        "service": {
            "running": alive,
            "pid": int(pid) if pid and pid.isdigit() else None,
            "started_at": db.get_meta(STARTED_KEY),
            "uptime_seconds": _age_seconds(db.get_meta(STARTED_KEY)),
            "heartbeat_at": db.get_meta(HEARTBEAT_KEY),
            "heartbeat_age_seconds": heartbeat_age,
            "cycle": int(db.get_meta(CYCLE_KEY) or 0),
            "last_error": db.get_meta(ERROR_KEY),
            "last_scan_at": db.get_meta("last_scan_at"),
            "last_scan_age_seconds": scan_age,
        },
        "control": {
            "paused": paused,
            "paused_until": paused_until.isoformat() if paused_until else None,
            "reason": db.get_meta(PAUSE_REASON_KEY),
        },
        "db": stats,
        "scores": {"above_threshold": above, "pending_notifications": pending},
        "channels": channel_state(config, db),
        "recent_matches": [
            {
                "id": r["id"],
                "score": r.get("score"),
                "title": r.get("title"),
                "budget": r.get("budget"),
                "url": r.get("url"),
                "matched": r.get("matched"),
                "first_seen_at": r.get("first_seen_at"),
                "published_at": r.get("published_at"),
            }
            for r in db.list_projects(
                min_score=threshold, limit=recent, since=_matches_since(config)
            )
        ],
        "recent_notifications": [
            dict(r)
            for r in db.conn.execute(
                """SELECT n.project_id, n.channel, n.status, n.error, n.created_at,
                          p.title, p.url, s.score
                   FROM notifications n
                   LEFT JOIN projects p ON p.id = n.project_id
                   LEFT JOIN scores s ON s.project_id = p.id
                   ORDER BY n.id DESC LIMIT 10"""
            ).fetchall()
        ],
    }


# ---------------------------------------------------------------------------
def liveness(config: Config, db: DB) -> tuple[bool, dict[str, Any]]:
    """Жив ли планировщик: контейнер не должен рестартовать из-за паузы или скан-задержки.

    Ориентир — свежесть heartbeat, а не существование PID: в контейнере PID-файлы
    не используются вовсе.
    """
    interval = int(config.get("scheduler.interval_seconds", 600))
    limit = max(interval * 2, 300)
    age = _age_seconds(db.get_meta(HEARTBEAT_KEY))
    ok = age is not None and age <= limit
    return ok, {
        "status": "ok" if ok else "stale",
        "heartbeat_age_seconds": age,
        "limit_seconds": limit,
        "cycle": int(db.get_meta(CYCLE_KEY) or 0),
    }


def readiness(config: Config, db: DB) -> tuple[bool, dict[str, Any]]:
    """Готов ли агент приносить пользу: база открывается и скан не протух."""
    interval = int(config.get("scheduler.interval_seconds", 600))
    limit = max(interval * 3, 900)

    database_ok = True
    database_error = None
    try:
        db.stats()
    except Exception as exc:  # noqa: BLE001 - readiness не должен падать
        database_ok = False
        database_error = f"{type(exc).__name__}: {exc}"

    if not database_ok:
        # Дальше базу не трогаем: если она недоступна, любой запрос упадёт так же.
        return False, {
            "status": "not_ready",
            "database": False,
            "database_error": database_error,
            "last_scan_age_seconds": None,
        }

    scan_age = _age_seconds(db.get_meta("last_scan_at"))
    scan_ok = scan_age is not None and scan_age <= limit
    ok = database_ok and scan_ok

    detail: dict[str, Any] = {
        "status": "ok" if ok else "not_ready",
        "database": database_ok,
        "last_scan_age_seconds": scan_age,
        "limit_seconds": limit,
        "last_error": db.get_meta(ERROR_KEY) or None,
    }
    if database_error:
        detail["database_error"] = database_error
    return ok, detail


# ---------------------------------------------------------------------------
def render_text(snap: dict[str, Any]) -> str:
    """Человекочитаемый статус для терминала."""
    badges = {
        "ok": "✅ работает",
        "paused": "⏸ на паузе",
        "stale": "⚠️ нет heartbeat",
        "degraded": "⚠️ давно не сканировал",
        "stopped": "⛔ остановлен",
    }
    svc = snap["service"]
    lines = [
        f"Статус: {badges.get(snap['health'], snap['health'])}",
        f"  pid            {svc['pid'] or '—'}",
        f"  запущен        {svc['started_at'] or '—'} ({_human_age(svc['uptime_seconds'])})",
        f"  heartbeat      {_human_age(svc['heartbeat_age_seconds'])}",
        f"  циклов         {svc['cycle']}",
        f"  последний скан {_human_age(svc['last_scan_age_seconds'])}",
    ]
    if svc.get("last_error"):
        lines.append(f"  последняя ошибка: {svc['last_error']}")

    control = snap["control"]
    if control["paused"]:
        until = f" до {control['paused_until']}" if control["paused_until"] else ""
        reason = f" ({control['reason']})" if control["reason"] else ""
        lines.append(f"  пауза{until}{reason}")

    db = snap["db"]
    lines += [
        "",
        f"Заказы: {db['projects']} в базе, {db['new_24h']} за сутки, оценено {db['scored']}",
        f"Выше порога {snap['threshold']:g}: {snap['scores']['above_threshold']}, "
        f"ждут уведомления: {snap['scores']['pending_notifications']}",
        f"Черновиков: {db['drafts']}",
        "",
        "Каналы:",
    ]
    for channel in snap["channels"]:
        if not channel["enabled"]:
            continue
        mark = "готов" if channel["ready"] else "НЕ ГОТОВ (нет ключа)"
        last = channel["last_status"] or "—"
        error = f": {channel['last_error']}" if channel.get("last_error") else ""
        lines.append(f"  {channel['name']:<9} {mark:<22} последний: {last}{error}")

    if snap["recent_matches"]:
        lines += ["", "Топ по скору:"]
        for row in snap["recent_matches"][:5]:
            lines.append(f"  [{row['score']:g}] {row['title'][:60]}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
def doctor(config: Config, db: DB) -> list[tuple[str, str, str]]:
    """Проверки окружения. Возвращает [(уровень, проверка, детали)]."""
    checks: list[tuple[str, str, str]] = []

    def add(level: str, name: str, detail: str) -> None:
        checks.append((level, name, detail))

    # конфиг
    if config.path:
        add("ok", "config", str(config.path))
    else:
        add("warn", "config", "нет config.toml — используются значения по умолчанию")

    # профиль
    try:
        profile = Profile.load(config.profile_path)
        if profile.skills:
            add("ok", "profile", f"{profile.name}: навыков {len(profile.skills)}")
        else:
            add("error", "profile", "ни одного навыка — скор всегда 0")
    except Exception as exc:  # noqa: BLE001
        add("error", "profile", f"не загрузился: {exc}")

    # база
    try:
        stats = db.stats()
        add("ok", "database", f"{db.path} ({stats['projects']} заказов)")
    except Exception as exc:  # noqa: BLE001
        add("error", "database", f"недоступна: {exc}")

    # каналы
    for channel in channel_state(config, db):
        if not channel["enabled"]:
            continue
        if channel["ready"]:
            add("ok", f"канал {channel['name']}", "готов")
        else:
            add("error", f"канал {channel['name']}", "включён, но нет ключа в окружении")

    # LLM
    if not bool(config.get("llm.enabled", False)):
        add("ok", "llm", "выключена (llm.enabled=false) — черновики шаблонные, запросов к API нет")
    elif config.secret("llm.api_key_env"):
        add("ok", "llm", f"включена, модель {config.get('llm.model')}")
    else:
        add("warn", "llm", "включена, но нет ключа — будут шаблонные черновики (offline-template)")

    # демон
    snap = snapshot(config, db)
    if snap["health"] == "ok":
        add("ok", "демон", f"pid {snap['service']['pid']}, heartbeat свежий")
    elif snap["health"] == "stopped":
        add("error", "демон", "не запущен — `kwork-agent service start`")
    else:
        add("warn", "демон", f"состояние: {snap['health']}")

    # диск
    free = shutil.disk_usage(config.data_dir)
    free_mb = free.free // (1024 * 1024)
    add("ok" if free_mb > 200 else "warn", "диск", f"свободно {free_mb} МБ")

    # веб
    if config.get("web.enabled", True):
        host = config.get("web.host", "127.0.0.1")
        port = config.get("web.port", 8099)
        add("ok", "дашборд", f"http://{host}:{port}")
    return checks


def doctor_ok(checks: list[tuple[str, str, str]]) -> bool:
    return not any(level == "error" for level, _, _ in checks)


def heartbeat(db: DB, *, pid: int, started_at: str, cycle: int) -> None:
    """Отметка живости демона — по ней status понимает, что процесс работает."""
    db.set_meta(PID_KEY, str(pid))
    db.set_meta(STARTED_KEY, started_at)
    db.set_meta(HEARTBEAT_KEY, utc_now().isoformat())
    db.set_meta(CYCLE_KEY, str(cycle))


def record_error(db: DB, message: str | None) -> None:
    if message:
        db.set_meta(ERROR_KEY, message[:500])
    else:
        db.set_meta(ERROR_KEY, "")


def pause_until(minutes: int | None = None, reason: str = "") -> tuple[str, str]:
    """Возвращает (paused, paused_until_iso)."""
    until = utc_now() + timedelta(minutes=minutes) if minutes else None
    return "1", (until.isoformat() if until else "")
