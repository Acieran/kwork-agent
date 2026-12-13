"""Демон: скан по расписанию + уведомления + опционально дашборд."""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
from datetime import datetime

from .config import Config
from .pipeline import Pipeline
from .status import heartbeat, record_error, utc_now

log = logging.getLogger("kwork_agent")


class _Stop:
    def __init__(self) -> None:
        self.flag = False
        self.reason = ""

    def __call__(self, signum, frame) -> None:  # noqa: ANN001
        self.flag = True
        self.reason = f"сигнал {signum}"
        log.info("получен сигнал %s, завершаюсь после текущего шага", signum)


def serve(
    config: Config,
    *,
    interval: int | None = None,
    max_cycles: int | None = None,
    autodraft: bool = True,
    dashboard: bool = False,
) -> int:
    interval = int(interval or config.get("scheduler.interval_seconds", 600))
    quiet_only_above = float(config.get("scheduler.notify_on_quiet_only_above", 85))

    pipeline = Pipeline(config)
    db = pipeline.db
    stop = _Stop()
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    started_at = utc_now().isoformat()
    heartbeat(db, pid=os.getpid(), started_at=started_at, cycle=0)

    server = None
    if dashboard and config.get("web.enabled", True):
        try:
            from .web import start_dashboard

            server, _thread = start_dashboard(config, pipeline)
            log.info(
                "дашборд: http://%s:%s",
                config.get("web.host", "127.0.0.1"),
                config.get("web.port", 8099),
            )
        except OSError as exc:
            log.error("не смог поднять дашборд: %s", exc)

    log.info(
        "старт: интервал %s c, порог уведомлений %s, профиль «%s», pid %s",
        interval, pipeline.notify_threshold, pipeline.profile.name, os.getpid(),
    )

    cycle = 0
    try:
        while not stop.flag:
            cycle += 1
            started = time.monotonic()
            heartbeat(db, pid=os.getpid(), started_at=started_at, cycle=cycle)
            log.info("цикл %s: скан", cycle)
            try:
                result = pipeline.scan(should_stop=lambda: stop.flag)
                log.info("скан: %s", result.summary())
                for error in result.errors:
                    log.warning("ошибка скана: %s", error)
                record_error(db, "; ".join(result.errors) if result.errors else None)

                if pipeline.is_paused():
                    log.info("уведомления на паузе — пушей не будет")
                    sent = 0
                elif pipeline.is_quiet_now():
                    log.info("тихие часы: уведомляю только про скор ≥ %s", quiet_only_above)
                    sent = pipeline.notify_pending(
                        threshold=max(pipeline.notify_threshold, quiet_only_above)
                    )
                else:
                    sent = pipeline.notify_pending()
                log.info("уведомлений отправлено: %s", sent)

                try:
                    from .alerts import check_alerts

                    if config.get("alerts.enabled", True):
                        fired = check_alerts(config, db, pipeline.notifier)
                        if fired:
                            log.warning("алерты: %s", ", ".join(fired))
                except Exception:  # noqa: BLE001 - алерты не должны ронять цикл
                    log.exception("проверка алертов упала")

                if autodraft and pipeline.llm.available and not pipeline.is_paused():
                    _autodraft(pipeline)
            except Exception as exc:  # noqa: BLE001 - демон не должен падать
                log.exception("цикл упал: %s", exc)
                record_error(db, f"{type(exc).__name__}: {exc}")

            if max_cycles and cycle >= max_cycles:
                break
            elapsed = time.monotonic() - started
            pause = max(5.0, interval - elapsed)
            log.info("пауза %.0f c (следующий скан в %s)", pause, _next_at(pause))
            deadline = time.monotonic() + pause
            while time.monotonic() < deadline and not stop.flag:
                time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
    finally:
        if server is not None:
            server.shutdown()
        heartbeat(db, pid=os.getpid(), started_at=started_at, cycle=cycle)
        db.close()
        log.info("остановлено (%s)", stop.reason or "нормальное завершение")
    return 0


def _autodraft(pipeline: Pipeline) -> None:
    """Готовит черновики для самых горячих заказов, где их ещё нет."""
    rows = pipeline.db.unnotified_above(pipeline.autodraft_threshold, limit=5)
    for row in rows:
        project_id = int(row["id"])
        if pipeline.db.latest_draft(project_id):
            continue
        try:
            text, model = pipeline.draft(project_id)
            log.info("черновик #%s готов (%s, %s симв.)", project_id, model, len(text))
        except Exception as exc:  # noqa: BLE001
            log.warning("не смог подготовить черновик #%s: %s", project_id, exc)


def _next_at(pause: float) -> str:
    stamp = datetime.now().timestamp() + pause
    return datetime.fromtimestamp(stamp).strftime("%H:%M:%S")


def setup_logging(level: str = "INFO", log_file: str | None = None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )
