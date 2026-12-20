"""Локальный дашборд и API управления.

Только stdlib: `http.server` + один HTML-файл, встроенный в модуль.
Слушает 127.0.0.1, поэтому наружу не торчит. Действия (скан, пауза,
тестовый пуш) выполняются в том же процессе, что и планировщик.
"""

from __future__ import annotations

import hmac
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import Config
from .models import Project
from .overrides import (
    OverrideError,
    apply as apply_overrides,
    from_payload,
    load as load_overrides,
    reset as reset_overrides,
    save_atomic,
    validate as validate_overrides,
)
from .pipeline import Pipeline, _row_to_project
from .scoring import score_project
from .status import (
    doctor,
    doctor_ok,
    liveness,
    readiness,
    render_text,
    snapshot,
)


class ControlState:
    """Общее состояние действий, запущенных из веба."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.scan_running = False
        self.scan_started_at: str | None = None
        self.scan_finished_at: str | None = None
        self.scan_result: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class BadRequest(ValueError):
    """Неверные параметры запроса (HTTP 400)."""


def _since_days(days: float | None) -> str | None:
    if not days:
        return None
    return (datetime.now(timezone.utc) - timedelta(days=float(days))).replace(microsecond=0).isoformat()


def _int_param(query: dict[str, list[str]], name: str, default: int, low: int, high: int) -> int:
    raw = (query.get(name) or [""])[0]
    if raw in ("", None):
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise BadRequest(f"{name}: нужно число") from exc
    return max(low, min(high, value))


def _float_param(query: dict[str, list[str]], name: str) -> float | None:
    raw = (query.get(name) or [""])[0]
    if raw in ("", None):
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise BadRequest(f"{name}: нужно число") from exc


def _json_or_raw(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


class Dashboard:
    def __init__(self, config: Config, pipeline: Pipeline) -> None:
        self.config = config
        self.pipeline = pipeline
        self.state = ControlState()
        self.token = config.secret("web.token_env")
        self.port = int(config.get("web.port", 8099))

    # --- действия -------------------------------------------------------
    def run_scan(self) -> None:
        with self.state.lock:
            if self.state.scan_running:
                return
            self.state.scan_running = True
            self.state.scan_started_at = _now()
            self.state.scan_result = None
        try:
            result = self.pipeline.scan()
            sent = 0
            if not self.pipeline.is_paused():
                sent = self.pipeline.notify_pending()
            summary = f"{result.summary()}; отправлено уведомлений: {sent}"
            if result.errors:
                summary += f"; ошибки: {'; '.join(result.errors)}"
            self.state.scan_result = summary
        except Exception as exc:  # noqa: BLE001
            self.state.scan_result = f"ошибка: {type(exc).__name__}: {exc}"
        finally:
            with self.state.lock:
                self.state.scan_running = False
                self.state.scan_finished_at = _now()

    # --- данные для новых вкладок -------------------------------------
    def _all_rows(self) -> list[dict[str, Any]]:
        return self.pipeline.db.list_projects(limit=100_000)

    def _scored_rows(
        self, profile: Any, settings: Any
    ) -> list[tuple[float, dict[str, Any], Any]]:
        out = []
        for row in self._all_rows():
            project = _row_to_project(row)
            result = score_project(project, profile, settings)
            out.append((result.score, row, result))
        out.sort(key=lambda item: -item[0])
        return out

    @staticmethod
    def _distribution(scored: list[tuple[float, Any, Any]]) -> dict[str, int]:
        return {str(bound): sum(1 for score, _, _ in scored if score >= bound) for bound in (60, 55, 50, 45, 40, 35)}

    def projects_payload(self, query: dict[str, list[str]]) -> dict[str, Any]:
        db = self.pipeline.db
        days = _int_param(query, "days", 30, 0, 3650)
        limit = _int_param(query, "limit", 50, 1, 200)
        offset = _int_param(query, "offset", 0, 0, 100_000)
        rows, total, truncated = db.search_projects(
            min_score=_float_param(query, "min_score"),
            max_score=_float_param(query, "max_score"),
            category_id=(query.get("category") or [""])[0] or None,
            since=_since_days(days),
            search=(query.get("search") or [""])[0] or None,
            order="date" if (query.get("sort") or ["score"])[0] == "date" else "score",
            limit=limit,
            offset=offset,
        )
        for row in rows:
            row["matched"] = _json_or_raw(row.get("matched")) or []
            row["reasons"] = _json_or_raw(row.get("reasons")) or []
        categories = [
            {"id": r["category_id"], "name": r["category_name"]}
            for r in db.conn.execute(
                "SELECT DISTINCT category_id, category_name FROM projects "
                "WHERE category_id != '' ORDER BY category_name"
            ).fetchall()
        ]
        return {
            "total": total,
            "truncated": truncated,
            "projects": rows,
            "categories": categories,
            "threshold": self.pipeline.notify_threshold,
        }

    def history_payload(self, query: dict[str, list[str]]) -> dict[str, Any]:
        db = self.pipeline.db
        kind = (query.get("type") or ["notifications"])[0]
        days = _int_param(query, "days", 30, 0, 3650)
        limit = _int_param(query, "limit", 100, 1, 200)
        offset = _int_param(query, "offset", 0, 0, 100_000)
        since = _since_days(days)
        if kind == "alerts":
            rows, total = db.alert_history(since=since, limit=limit, offset=offset)
            for row in rows:
                row["payload"] = _json_or_raw(row.get("payload"))
        else:
            rows, total = db.notification_history(
                since=since,
                channel=(query.get("channel") or [""])[0] or None,
                status=(query.get("status") or [""])[0] or None,
                limit=limit,
                offset=offset,
            )
        return {"type": kind, "total": total, "items": rows}

    def scoring_payload(self) -> dict[str, Any]:
        pipeline = self.pipeline
        base_weights = {skill.name: skill.weight for skill in pipeline._base_profile.skills}
        skills = [
            {
                "name": skill.name,
                "weight": skill.weight,
                "base_weight": base_weights.get(skill.name),
                "overridden": abs(skill.weight - base_weights.get(skill.name, skill.weight)) > 1e-9,
                "aliases": skill.aliases,
            }
            for skill in pipeline.profile.skills
        ]
        base_settings = pipeline._base_settings
        settings = {
            "notify_threshold": pipeline.notify_threshold,
            "price_min": pipeline.settings.price_min,
            "saturation": pipeline.settings.saturation,
            "core_weight": pipeline.settings.core_weight,
            "skill_scale": pipeline.settings.skill_scale,
        }
        base = {
            "notify_threshold": pipeline.config.get("scoring.notify_threshold", 45),
            "price_min": base_settings.price_min or pipeline._base_profile.price_min,
            "saturation": base_settings.saturation,
            "core_weight": base_settings.core_weight,
            "skill_scale": base_settings.skill_scale,
        }
        scored = self._scored_rows(pipeline.profile, pipeline.settings)
        return {
            "skills": skills,
            "settings": settings,
            "base_settings": base,
            "overrides_active": not pipeline.overrides.is_empty(),
            "overrides_path": str(pipeline.overrides_path),
            "distribution": self._distribution(scored),
        }

    def _effective(self, body: dict[str, Any]) -> tuple[Any, Any]:
        pipeline = self.pipeline
        overrides = from_payload(body)
        errors = validate_overrides(pipeline._base_profile, overrides)
        if errors:
            raise BadRequest("; ".join(errors))
        return apply_overrides(pipeline._base_profile, pipeline._base_settings, overrides)

    def preview_scoring(self, body: dict[str, Any]) -> dict[str, Any]:
        profile, settings = self._effective(body)
        scored = self._scored_rows(profile, settings)
        top = [
            {
                "score": score,
                "title": row.get("title"),
                "url": row.get("url"),
                "matched": result.matched,
                "reasons": result.reasons,
            }
            for score, row, result in scored[:10]
        ]
        return {
            "distribution": self._distribution(scored),
            "top": top,
            "total": len(scored),
        }

    def test_scoring(self, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("weights") or body.get("settings"):
            profile, settings = self._effective(body)
        else:
            profile, settings = self.pipeline.profile, self.pipeline.settings
        try:
            budget = float(body["budget"]) if body.get("budget") not in (None, "") else None
            offers = int(body["offers_count"]) if body.get("offers_count") not in (None, "") else None
            deadline = int(body["deadline_days"]) if body.get("deadline_days") not in (None, "") else None
        except (TypeError, ValueError) as exc:
            raise BadRequest("бюджет/отклики/срок должны быть числами") from exc
        project = Project(
            source="kwork",
            external_id="preview",
            title=str(body.get("title") or "")[:500],
            description=str(body.get("description") or "")[:30_000],
            category_id=str(body.get("category_id") or ""),
            category_name=str(body.get("category_name") or ""),
            budget=budget,
            offers_count=offers,
            deadline_days=deadline,
        )
        result = score_project(project, profile, settings)
        return {"score": result.score, "matched": result.matched, "reasons": result.reasons}

    def apply_scoring(self, body: dict[str, Any]) -> dict[str, Any]:
        pipeline = self.pipeline
        profile, settings = self._effective(body)
        overrides = from_payload(body)
        path = pipeline.overrides_path
        previous = path.read_bytes() if path.exists() else None
        try:
            save_atomic(path, overrides)
            pipeline.reload_scoring()
            rescored = pipeline.rescore_all()
        except Exception:
            if previous is not None:
                path.write_bytes(previous)
            elif path.exists():
                path.unlink()
            pipeline.reload_scoring()
            raise
        scored = self._scored_rows(pipeline.profile, pipeline.settings)
        return {
            "applied": True,
            "rescored": rescored,
            "distribution": self._distribution(scored),
            "overrides_path": str(path),
        }

    def reset_scoring(self) -> dict[str, Any]:
        pipeline = self.pipeline
        removed = reset_overrides(pipeline.overrides_path)
        pipeline.reload_scoring()
        rescored = pipeline.rescore_all()
        scored = self._scored_rows(pipeline.profile, pipeline.settings)
        return {
            "removed": removed,
            "rescored": rescored,
            "distribution": self._distribution(scored),
        }

    def status_payload(self) -> dict[str, Any]:
        snap = snapshot(self.config, self.pipeline.db)
        snap["control"]["scan_running"] = self.state.scan_running
        snap["control"]["scan_started_at"] = self.state.scan_started_at
        snap["control"]["scan_finished_at"] = self.state.scan_finished_at
        snap["control"]["scan_result"] = self.state.scan_result
        snap["text"] = render_text(snap)
        return snap

    def tail_log(self, lines: int = 80) -> str:
        raw = str(self.config.get("service.log_path", "data/agent.log"))
        path = Path(raw)
        if not path.is_absolute():
            path = self.config.root / path
        if not path.exists():
            return "лог-файла пока нет"
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            data = fh.read().decode("utf-8", errors="replace")
        return "\n".join(data.splitlines()[-lines:])

    def checks(self) -> list[dict[str, str]]:
        rows = doctor(self.config, self.pipeline.db)
        return [{"level": lvl, "name": name, "detail": detail} for lvl, name, detail in rows]

    def checks_ok(self) -> bool:
        return doctor_ok(doctor(self.config, self.pipeline.db))


class _Handler(BaseHTTPRequestHandler):
    dashboard: Dashboard  # проставляется при создании сервера
    server_version = "kwork-agent"

    # --- инфраструктура -------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return  # не засоряем stderr

    def _authorized(self, query: dict[str, list[str]]) -> bool:
        # Читаем на каждый запрос: токен можно добавить в .env без перезапуска.
        token = self.dashboard.config.secret("web.token_env")
        if not token:
            return True
        supplied = self.headers.get("X-Token") or (query.get("token") or [""])[0]
        return bool(supplied) and hmac.compare_digest(supplied, token)

    def _json(self, payload: dict[str, Any], code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _text(self, text: str, code: int = 200, ctype: str = "text/plain; charset=utf-8") -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        if length > 64 * 1024:
            raise BadRequest("слишком большое тело запроса")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    # --- маршруты -------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        route = parsed.path.rstrip("/") or "/"

        # Health-эндпоинты без токена: их дёргают Docker healthcheck и Uptime Kuma
        # из внутренней сети, а данные там минимальные (возраст heartbeat/скана).
        if route in ("/api/health", "/api/ready"):
            try:
                config, db = self.dashboard.config, self.dashboard.pipeline.db
                if route == "/api/health":
                    ok, payload = liveness(config, db)
                else:
                    ok, payload = readiness(config, db)
                self._json(payload, HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE)
            except Exception as exc:  # noqa: BLE001
                self._json(
                    {"status": "error", "error": f"{type(exc).__name__}: {exc}"},
                    HTTPStatus.SERVICE_UNAVAILABLE,
                )
            return

        if not self._authorized(query):
            self._json({"error": "требуется токен"}, HTTPStatus.UNAUTHORIZED)
            return
        try:
            if route in ("/", "/index.html"):
                self._text(PAGE, ctype="text/html; charset=utf-8")
            elif route == "/api/status":
                self._json(self.dashboard.status_payload())
            elif route == "/api/doctor":
                checks = self.dashboard.checks()
                self._json({"ok": self.dashboard.checks_ok(), "checks": checks})
            elif route == "/api/logs":
                lines = int((query.get("lines") or ["80"])[0])
                self._text(self.dashboard.tail_log(min(max(lines, 1), 1000)))
            elif route == "/api/projects":
                self._json(self.dashboard.projects_payload(query))
            elif route == "/api/history":
                self._json(self.dashboard.history_payload(query))
            elif route == "/api/scoring":
                self._json(self.dashboard.scoring_payload())
            else:
                self._json({"error": "не найдено"}, HTTPStatus.NOT_FOUND)
        except BadRequest as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if not self._authorized(query):
            self._json({"error": "требуется токен"}, HTTPStatus.UNAUTHORIZED)
            return
        route = parsed.path.rstrip("/")
        try:
            body = self._read_json()
            if route == "/api/scan":
                if not self.dashboard.config.get("web.allow_scan", True):
                    self._json({"error": "запуск скана из веба выключен"}, HTTPStatus.FORBIDDEN)
                    return
                if self.dashboard.state.scan_running:
                    self._json({"status": "уже выполняется"}, HTTPStatus.CONFLICT)
                    return
                threading.Thread(target=self.dashboard.run_scan, daemon=True).start()
                self._json({"status": "скан запущен"}, HTTPStatus.ACCEPTED)
            elif route == "/api/pause":
                minutes = body.get("minutes")
                reason = str(body.get("reason") or "из дашборда")
                until = self.dashboard.pipeline.pause(
                    int(minutes) if minutes else None, reason
                )
                self._json({"status": "пауза", "until": until})
            elif route == "/api/resume":
                self.dashboard.pipeline.resume()
                self._json({"status": "пауза снята"})
            elif route == "/api/notify-test":
                from .notify import Notice

                db = self.dashboard.pipeline.db
                row = db.list_projects(limit=1)
                notice = Notice(
                    project=row[0] if row else {
                        "id": 0, "title": "Тест kwork-agent",
                        "description": "Проверка канала", "url": "https://kwork.ru/projects",
                        "budget": 15000, "offers_count": 2, "deadline_days": 7,
                        "category_name": "Разработка и IT",
                    },
                    score=90, matched=["kubernetes"], reasons=["проверка канала"],
                )
                results = self.dashboard.pipeline.notifier.send(
                    notice, channels=["bark", "desktop", "telegram", "webhook"]
                )
                self._json({"results": results})
            elif route == "/api/doctor":
                checks = self.dashboard.checks()
                ok = self.dashboard.checks_ok()
                self._json({"ok": ok, "checks": checks})
            elif route == "/api/scoring/preview":
                self._json(self.dashboard.preview_scoring(body))
            elif route == "/api/scoring/test":
                self._json(self.dashboard.test_scoring(body))
            elif route == "/api/scoring/apply":
                self._json(self.dashboard.apply_scoring(body))
            elif route == "/api/scoring/reset":
                self._json(self.dashboard.reset_scoring())
            else:
                self._json({"error": "не найдено"}, HTTPStatus.NOT_FOUND)
        except BadRequest as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)


class _Server(ThreadingHTTPServer):
    daemon_threads = True


def start_dashboard(config: Config, pipeline: Pipeline) -> tuple[_Server, threading.Thread]:
    """Поднимает дашборд в фоновом потоке. Возвращает (сервер, поток)."""
    host = str(config.get("web.host", "127.0.0.1"))
    port = int(config.get("web.port", 8099))
    dashboard = Dashboard(config, pipeline)

    handler = type("BoundHandler", (_Handler,), {"dashboard": dashboard})
    server = _Server((host, port), handler)
    # port=0 в конфиге означает «любой свободный» — удобно для тестов и
    # для случая, когда 8099 занят.
    dashboard.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="dashboard", daemon=True)
    thread.start()
    return server, thread


PAGE = (Path(__file__).with_name("dashboard.html")).read_text(encoding="utf-8")
