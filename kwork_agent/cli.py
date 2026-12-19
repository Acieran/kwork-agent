"""CLI: единая точка входа (`python -m kwork_agent ...`)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__
from .config import Config
from .backup import BackupError, check_backup, create_backup, restore_backup
from .db import DB
from .notify import Notice, Notifier
from .pipeline import Pipeline
from .report import build_cards, build_report
from .scheduler import serve, setup_logging
from .scoring import Profile
from .service import CONTAINER_HINT, ServiceManager, in_container
from .status import doctor, doctor_ok, render_text, snapshot


def _money(value: float | None) -> str:
    if not value:
        return "—"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}м"
    if value >= 1000:
        return f"{value / 1000:.0f}к"
    return f"{value:.0f}"


def _truncate(text: str, width: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _print_table(rows: list[dict], show_reasons: bool = False) -> None:
    if not rows:
        print("Ничего не найдено. Запусти `scan` или снизь порог --min-score.")
        return
    header = f"{'скор':>4}  {'бюджет':>7}  {'откл':>4}  {'категория':<20}  заголовок"
    print(header)
    print("-" * min(len(header) + 40, 110))
    for row in rows:
        score = row.get("score")
        score_txt = f"{score:.0f}" if score is not None else "—"
        print(
            f"{score_txt:>4}  {_money(row.get('budget')):>7}  "
            f"{(row.get('offers_count') or 0):>4}  "
            f"{_truncate(row.get('category_name') or '—', 20):<20}  "
            f"{_truncate(row.get('title') or '', 62)}"
        )
        print(f"      {row.get('url')}")
        if show_reasons:
            reasons = _json_list(row.get("reasons"))
            if reasons:
                print(f"      {', '.join(reasons[:6])}")
    print(f"\nВсего: {len(rows)}")


def _json_list(value: object) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return []
    return [str(v) for v in parsed] if isinstance(parsed, list) else []


# ---------------------------------------------------------------------------
# Команды
# ---------------------------------------------------------------------------
def cmd_scan(args: argparse.Namespace, config: Config) -> int:
    pipeline = Pipeline(config)
    print(f"Скан Kwork (профиль: {pipeline.profile.name})…")
    result = pipeline.scan(max_pages=args.pages, score=not args.no_score)
    print(result.summary())
    if result.per_category:
        print("\nПо категориям:")
        for name, count in result.per_category.most_common():
            print(f"  {name or '—':<25} {count}")
    for error in result.errors:
        print(f"! {error}", file=sys.stderr)

    if not args.no_notify:
        sent = pipeline.notify_pending()
        print(f"\nУведомлений отправлено: {sent} (порог {pipeline.notify_threshold:g})")
    return 0 if not result.errors else 2


def cmd_list(args: argparse.Namespace, config: Config) -> int:
    db = DB(config.db_path)
    since = None
    if args.since:
        since = (datetime.now(timezone.utc) - _parse_since(args.since)).replace(microsecond=0).isoformat()
    rows = db.list_projects(min_score=args.min_score, limit=args.limit, since=since)
    _print_table(rows, show_reasons=args.reasons)
    return 0


def _parse_since(value: str) -> timedelta:
    units = {"h": "hours", "d": "days", "m": "minutes"}
    if value and value[-1] in units:
        return timedelta(**{units[value[-1]]: float(value[:-1])})
    return timedelta(hours=float(value))


def cmd_draft(args: argparse.Namespace, config: Config) -> int:
    pipeline = Pipeline(config)
    try:
        text, model = pipeline.draft(args.project_id, note=not args.quiet)
    except KeyError as exc:
        print(f"! {exc}", file=sys.stderr)
        return 1
    row = pipeline.db.get_project(args.project_id) or {}
    print(f"# Заказ #{args.project_id}: {row.get('title')}")
    print(f"# {row.get('url')}")
    print(f"# модель: {model}\n")
    print(text)
    if not args.quiet:
        print("\n# черновик добавлен в data/inbox.md", file=sys.stderr)
    return 0


def cmd_report(args: argparse.Namespace, config: Config) -> int:
    db = DB(config.db_path)
    profile = Profile.load(_profile_path(config))
    path = build_report(config, db, profile, days=args.days)
    print(f"Отчёт: {path}")
    return 0


def cmd_cards(args: argparse.Namespace, config: Config) -> int:
    pipeline = Pipeline(config)
    path = build_cards(
        config, pipeline.db, pipeline.profile, llm=pipeline.llm,
        days=args.days, limit=args.limit,
    )
    print(f"Черновики карточек: {path}")
    if not pipeline.llm.available:
        print("(LLM выключена — карточки собраны шаблоном; включение: llm.enabled=true + DEEPSEEK_API_KEY)")
    return 0


def cmd_serve(args: argparse.Namespace, config: Config) -> int:
    # Демон пишет и в stdout, и в файл: `logs` должен работать независимо от того,
    # запущен он через супервизор или руками в терминале.
    log_file = _service_log_path(config)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    setup_logging(args.log_level, log_file=str(log_file))
    return serve(
        config,
        interval=args.interval,
        max_cycles=1 if args.once else None,
        autodraft=not args.no_autodraft,
        dashboard=getattr(args, "dashboard", False),
    )


def cmd_stats(args: argparse.Namespace, config: Config) -> int:
    db = DB(config.db_path)
    stats = db.stats()
    print("Статистика базы")
    for key, value in stats.items():
        print(f"  {key:<14} {value}")
    print("\nПо категориям:")
    for row in db.by_category()[:15]:
        print(f"  {(row.get('category_name') or '—'):<28} {row['n']:>4}  "
              f"ср. бюджет {_money(row.get('avg_budget'))}")
    return 0


def cmd_rescore(args: argparse.Namespace, config: Config) -> int:
    pipeline = Pipeline(config)
    count = pipeline.rescore_all()
    print(f"Пересчитано скоров: {count}")
    return 0


def cmd_notify_test(args: argparse.Namespace, config: Config) -> int:
    from .models import Project

    db = DB(config.db_path)
    notifier = Notifier(config, db)
    # Тестовый заказ пишем в базу по-настоящему: так проверяется весь путь,
    # включая внешние ключи и дедупликацию уведомлений.
    project_id, _ = db.upsert_project(
        Project(
            source="kwork",
            external_id="__notify_selftest__",
            title="Тестовое уведомление kwork-agent",
            description="Проверка каналов уведомлений.",
            url="https://kwork.ru/projects",
            category_name="Разработка и IT",
            budget=15000.0,
            offers_count=2,
            deadline_days=7,
        )
    )
    db.conn.execute("DELETE FROM notifications WHERE project_id=?", (project_id,))
    db.conn.commit()

    notice = Notice(
        project=dict(db.get_project(project_id) or {}),
        score=90,
        matched=["kubernetes", "terraform"],
        reasons=["+12 навык «kubernetes»", "+10 навык «terraform»"],
    )
    results = notifier.send(notice)
    for channel, status in results.items():
        print(f"  {channel:<10} {status}")
    # Убираем тестовую запись, чтобы она не светилась в списках и отчётах.
    db.conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
    db.conn.commit()
    db.close()
    return 0 if any(s == "sent" for s in results.values()) else 1


def cmd_init(args: argparse.Namespace, config: Config) -> int:
    root = Path.cwd()
    created = []
    example_config = root / "config.example.toml"
    example_profile = root / "profile.example.toml"
    if not (root / "config.toml").exists() and example_config.exists():
        (root / "config.toml").write_text(example_config.read_text(encoding="utf-8"), encoding="utf-8")
        created.append("config.toml")
    if not (root / "profile.toml").exists() and example_profile.exists():
        (root / "profile.toml").write_text(example_profile.read_text(encoding="utf-8"), encoding="utf-8")
        created.append("profile.toml")
    DB(config.db_path).close()
    print("Готово." if created else "Всё уже на месте.")
    for name in created:
        print(f"  создан {name}")
    print(f"База: {config.db_path}")
    return 0


# ---------------------------------------------------------------------------
def cmd_backup(args: argparse.Namespace, config: Config) -> int:
    if args.check:
        ok, details = check_backup(args.check)
        if ok:
            counts = details.get("counts") or {}
            size_mb = details.get("size_bytes", 0) / 1048576
            print(
                f"✅ бэкап целый: {details['archive']} ({size_mb:.2f} МБ)\n"
                f"   заказов {counts.get('projects')}, черновиков {counts.get('drafts')}, "
                f"integrity {details.get('integrity')}"
            )
            return 0
        print(f"❌ бэкап битый: {details.get('error') or details.get('problems')}", file=sys.stderr)
        return 1

    out_dir = Path(args.out) if args.out else config.data_dir / "backups"
    extras = [Path(item) for item in (args.include or [])]
    try:
        path = create_backup(
            config.db_path,
            out_dir,
            config_path=config.path,
            profile_path=config.profile_path,
            extra_files=extras,
        )
    except BackupError as exc:
        print(f"! {exc}", file=sys.stderr)
        return 1
    size_mb = path.stat().st_size / 1048576
    print(f"Бэкап: {path} ({size_mb:.2f} МБ)")
    return 0


def cmd_restore(args: argparse.Namespace, config: Config) -> int:
    manager = ServiceManager(config)
    if manager.is_running() and not args.force:
        print(
            "! Демон запущен — сначала останови его: `kwork-agent service stop` "
            "(или повтори с --force, если точно знаешь, что делаешь)",
            file=sys.stderr,
        )
        return 2
    target = Path(args.to) if args.to else config.db_path
    try:
        details = restore_backup(args.archive, target, overwrite=True)
    except BackupError as exc:
        print(f"! {exc}", file=sys.stderr)
        return 1
    counts = details.get("counts") or {}
    print(f"Восстановлено в {target}: заказов {counts.get('projects')}, "
          f"integrity {details.get('integrity')}")
    return 0


def cmd_status(args: argparse.Namespace, config: Config) -> int:
    db = DB(config.db_path)
    try:
        snap = snapshot(config, db)
    finally:
        db.close()
    print(render_text(snap))
    if config.get("web.enabled", True):
        host = config.get("web.host", "127.0.0.1")
        port = config.get("web.port", 8099)
        print(f"\nДашборд: http://{host}:{port}")
    return 0 if snap["health"] in ("ok", "paused") else 3


def cmd_alerts(args: argparse.Namespace, config: Config) -> int:
    from .alerts import check_alerts
    from .notify import Notifier

    db = DB(config.db_path)
    try:
        notifier = Notifier(config, db)
        actions = check_alerts(
            config, db, notifier, dry_run=args.dry_run, force=args.force
        )
    finally:
        db.close()
    if actions:
        print("алерты:", ", ".join(actions))
    else:
        print("алерты: нечего отправлять" + (" (dry-run)" if args.dry_run else ""))
    return 0


def cmd_eval_scoring(args: argparse.Namespace, config: Config) -> int:
    """Показать распределение скоров текущего профиля, не меняя базу."""
    from .pipeline import _row_to_project
    from .scoring import score_project

    pipeline = Pipeline(config)
    try:
        rows = pipeline.db.list_projects(limit=100_000)
    finally:
        pipeline.db.close()

    cutoff = None
    if args.days:
        cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
    scored = []
    for row in rows:
        if cutoff is not None:
            try:
                seen = datetime.fromisoformat(str(row.get("first_seen_at")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if seen < cutoff:
                continue
        project = _row_to_project(row)
        result = score_project(project, pipeline.profile, pipeline.settings)
        scored.append((result.score, project, result))
    scored.sort(key=lambda item: -item[0])

    print(f"Профиль: {pipeline.profile.name}")
    print(f"Заказов: {len(scored)}")
    for bound in (60, 55, 50, 45, 40, 35):
        print(f"  >= {bound}: {sum(1 for score, _, _ in scored if score >= bound)}")
    print(f"\nTOP-{args.top}:")
    for score, project, result in scored[: args.top]:
        print(
            f"  {score:5.1f} [{project.category_id}] "
            f"{(project.budget or 0):>7.0f}₽ | {project.title[:60]} | "
            f"{', '.join(result.matched)[:60]}"
        )
    return 0


def cmd_doctor(args: argparse.Namespace, config: Config) -> int:
    db = DB(config.db_path)
    try:
        checks = doctor(config, db)
    finally:
        db.close()
    icons = {"ok": "✅", "warn": "⚠️ ", "error": "❌"}
    for level, name, detail in checks:
        print(f"{icons.get(level, '•')} {name:<18} {detail}")
    ok = doctor_ok(checks)
    print("\nВсё в порядке." if ok else "\nЕсть ошибки — см. строки ❌.")
    return 0 if ok else 1


def cmd_pause(args: argparse.Namespace, config: Config) -> int:
    pipeline = Pipeline(config)
    try:
        until = pipeline.pause(args.minutes, args.reason)
    finally:
        pipeline.db.close()
    if until:
        print(f"Уведомления на паузе до {until}")
    else:
        print("Уведомления на паузе до снятия (`kwork-agent resume`)")
    return 0


def cmd_resume(args: argparse.Namespace, config: Config) -> int:
    pipeline = Pipeline(config)
    try:
        pipeline.resume()
    finally:
        pipeline.db.close()
    print("Пауза снята, уведомления снова работают")
    return 0


def cmd_logs(args: argparse.Namespace, config: Config) -> int:
    manager = ServiceManager(config)
    print(manager.logs(args.lines))
    return 0


def cmd_service(args: argparse.Namespace, config: Config) -> int:
    manager = ServiceManager(config)
    action = args.action

    if action in {"start", "stop", "restart", "install", "uninstall"} and in_container():
        print(CONTAINER_HINT, file=sys.stderr)
        return 2

    if action == "start":
        ok, message = manager.start()
    elif action == "stop":
        ok, message = manager.stop()
    elif action == "restart":
        ok, message = manager.restart()
    elif action == "logs":
        print(manager.logs(args.lines))
        return 0
    elif action == "install":
        ok, message = manager.install_systemd(start=args.start)
    elif action == "uninstall":
        ok, message = manager.uninstall_systemd()
    else:  # status
        ok, message = _service_status(manager)
    print(message)
    return 0 if ok else 1


def _service_status(manager: ServiceManager) -> tuple[bool, str]:
    data = manager.status()
    snap = data["snapshot"]
    lines = [
        f"Процесс: {'запущен' if data['running'] else 'остановлен'}"
        + (f", pid {data['pid']}" if data["pid"] else ""),
        f"Дашборд: {data['url']} {'(отвечает)' if data['port_open'] else '(не отвечает)'}",
        f"Лог: {data['log_path']}",
        f"PID-файл: {data['pid_path']}",
        f"systemd user-сессия: {'доступна' if data['systemd_available'] else 'недоступна'}",
        "",
        render_text(snap),
    ]
    return data["running"] or snap["health"] != "stopped", "\n".join(lines)


def _service_log_path(config: Config) -> Path:
    raw = str(config.get("service.log_path", "data/agent.log"))
    path = Path(raw)
    return path if path.is_absolute() else config.root / raw


# ---------------------------------------------------------------------------
def _profile_path(config: Config) -> Path:
    return config.profile_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kwork-agent",
        description="Сбор заказов Kwork, скоринг под профиль, AI-черновики откликов.",
    )
    parser.add_argument("--config", default="config.toml", help="путь к config.toml")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--version", action="version", version=f"kwork-agent {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="опросить площадку и отправить уведомления")
    p_scan.add_argument("--pages", type=int, default=None, help="лимит страниц")
    p_scan.add_argument("--no-score", action="store_true", help="без скоринга")
    p_scan.add_argument("--no-notify", action="store_true", help="без уведомлений")
    p_scan.set_defaults(func=cmd_scan)

    p_list = sub.add_parser("list", help="показать заказы")
    p_list.add_argument("--min-score", type=float, default=None)
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--since", default=None, help="например 24h, 7d, 90m")
    p_list.add_argument("--reasons", action="store_true", help="показать причины скора")
    p_list.set_defaults(func=cmd_list)

    p_draft = sub.add_parser("draft", help="сгенерировать черновик отклика")
    p_draft.add_argument("project_id", type=int)
    p_draft.add_argument("--quiet", action="store_true", help="не писать в inbox.md")
    p_draft.set_defaults(func=cmd_draft)

    p_report = sub.add_parser("report", help="отчёт по рынку за период")
    p_report.add_argument("--days", type=int, default=30)
    p_report.set_defaults(func=cmd_report)

    p_cards = sub.add_parser("cards", help="черновики карточек услуг под спрос")
    p_cards.add_argument("--days", type=int, default=30)
    p_cards.add_argument("--limit", type=int, default=10)
    p_cards.set_defaults(func=cmd_cards)

    p_serve = sub.add_parser("serve", help="демон: скан по расписанию + уведомления")
    p_serve.add_argument("--interval", type=int, default=None, help="секунд между сканами")
    p_serve.add_argument("--once", action="store_true", help="один цикл и выход")
    p_serve.add_argument("--no-autodraft", action="store_true")
    p_serve.add_argument("--dashboard", action="store_true", help="поднять веб-дашборд")
    p_serve.set_defaults(func=cmd_serve)

    p_status = sub.add_parser("status", help="состояние службы, базы и каналов")
    p_status.set_defaults(func=cmd_status)

    p_alerts = sub.add_parser("alerts", help="проверить и отправить алерты о состоянии агента")
    p_alerts.add_argument("--dry-run", action="store_true", help="только показать, что было бы отправлено")
    p_alerts.add_argument("--force", action="store_true", help="отправить, даже если уже отправляли")
    p_alerts.set_defaults(func=cmd_alerts)

    p_eval = sub.add_parser(
        "eval-scoring", help="распределение скоров текущего профиля по базе (без записи)"
    )
    p_eval.add_argument("--top", type=int, default=20)
    p_eval.add_argument("--days", type=int, default=None, help="только заказы за N дней")
    p_eval.set_defaults(func=cmd_eval_scoring)

    p_doctor = sub.add_parser("doctor", help="самодиагностика окружения")
    p_doctor.set_defaults(func=cmd_doctor)

    p_pause = sub.add_parser("pause", help="поставить уведомления на паузу")
    p_pause.add_argument("--minutes", type=int, default=None, help="на сколько минут")
    p_pause.add_argument("--reason", default="", help="причина паузы")
    p_pause.set_defaults(func=cmd_pause)

    p_resume = sub.add_parser("resume", help="снять паузу уведомлений")
    p_resume.set_defaults(func=cmd_resume)

    p_logs = sub.add_parser("logs", help="хвост лога демона")
    p_logs.add_argument("-n", "--lines", type=int, default=50)
    p_logs.set_defaults(func=cmd_logs)

    p_service = sub.add_parser("service", help="управление фоновым процессом")
    p_service.add_argument(
        "action",
        choices=["start", "stop", "restart", "status", "logs", "install", "uninstall"],
    )
    p_service.add_argument("-n", "--lines", type=int, default=50)
    p_service.add_argument("--start", action="store_true",
                           help="для install: сразу включить службу")
    p_service.set_defaults(func=cmd_service)

    p_stats = sub.add_parser("stats", help="статистика базы")
    p_stats.set_defaults(func=cmd_stats)

    p_rescore = sub.add_parser("rescore", help="пересчитать скоры после правки profile.toml")
    p_rescore.set_defaults(func=cmd_rescore)

    p_notify = sub.add_parser("notify-test", help="проверить каналы уведомлений")
    p_notify.set_defaults(func=cmd_notify_test)

    p_backup = sub.add_parser("backup", help="снять бэкап базы или проверить архив")
    p_backup.add_argument("--out", default=None, help="каталог для архива")
    p_backup.add_argument("--check", default=None, metavar="FILE", help="проверить архив")
    p_backup.add_argument("--include", action="append", default=[],
                          help="дополнительный файл в архив (можно повторять)")
    p_backup.set_defaults(func=cmd_backup)

    p_restore = sub.add_parser("restore", help="восстановить базу из архива")
    p_restore.add_argument("--from", dest="archive", required=True, metavar="FILE")
    p_restore.add_argument("--to", default=None, help="куда положить kwork.db")
    p_restore.add_argument("--force", action="store_true", help="не проверять запущенный демон")
    p_restore.set_defaults(func=cmd_restore)

    p_init = sub.add_parser("init", help="создать config.toml и profile.toml из примеров")
    p_init.set_defaults(func=cmd_init)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.log_level)
    try:
        config = Config.load(args.config)
    except Exception as exc:  # noqa: BLE001
        print(f"! Не удалось прочитать конфиг {args.config}: {exc}", file=sys.stderr)
        return 1
    try:
        return int(args.func(args, config))
    except KeyboardInterrupt:
        print("\nПрервано.")
        return 130
