"""SQLite-хранилище: заказы, скоры, черновики, уведомления, события."""

from __future__ import annotations

import json
import sqlite3
import threading
import functools
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .models import Project, Score

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT    NOT NULL,
    external_id   TEXT    NOT NULL,
    url           TEXT,
    title         TEXT    NOT NULL,
    description   TEXT,
    category_id   TEXT,
    category_name TEXT,
    budget        REAL,
    budget_max    REAL,
    deadline_days INTEGER,
    offers_count  INTEGER,
    buyer         TEXT,
    buyer_url     TEXT,
    published_at  TEXT,
    expires_at    TEXT,
    views         INTEGER,
    raw_json      TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    UNIQUE(source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_projects_published ON projects(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_projects_category  ON projects(category_id);

CREATE TABLE IF NOT EXISTS scores (
    project_id  INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    score       REAL    NOT NULL,
    matched     TEXT,
    reasons     TEXT,
    computed_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_scores_value ON scores(score DESC);

CREATE TABLE IF NOT EXISTS drafts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind       TEXT    NOT NULL DEFAULT 'reply',
    model      TEXT,
    text       TEXT    NOT NULL,
    created_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    channel    TEXT    NOT NULL,
    status     TEXT    NOT NULL,
    error      TEXT,
    created_at TEXT    NOT NULL,
    UNIQUE(project_id, channel)
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    project_id INTEGER,
    payload    TEXT,
    created_at TEXT NOT NULL
);
"""


def synchronized(method):
    """Сериализует доступ к соединению SQLite между потоками.

    Соединение открыто с check_same_thread=False, потому что веб-дашборд
    читает базу из своих потоков, пока планировщик пишет из основного.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class DB:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self._lock = threading.RLock()
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._set_meta("schema_version", str(SCHEMA_VERSION))

    @synchronized
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "DB":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # --- meta -----------------------------------------------------------
    @synchronized
    def _set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    @synchronized
    def set_meta(self, key: str, value: str) -> None:
        """Публичная запись метаданных (состояние демона, пауза, heartbeat)."""
        self._set_meta(key, value)

    @synchronized
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    # --- projects -------------------------------------------------------
    @synchronized
    def upsert_project(self, project: Project) -> tuple[int, bool]:
        """Возвращает (id, is_new). Существующий заказ обновляет last_seen_at."""
        now = _now()
        row = project.to_row()
        existing = self.conn.execute(
            "SELECT id FROM projects WHERE source=? AND external_id=?",
            (project.source, project.external_id),
        ).fetchone()
        if existing:
            self.conn.execute(
                """UPDATE projects SET
                     url=?, title=?, description=?, category_id=?, category_name=?,
                     budget=?, budget_max=?, deadline_days=?, offers_count=?,
                     buyer=?, buyer_url=?, published_at=?, expires_at=?, views=?,
                     last_seen_at=?
                   WHERE id=?""",
                (
                    row["url"], row["title"], row["description"], row["category_id"],
                    row["category_name"], row["budget"], row["budget_max"],
                    row["deadline_days"], row["offers_count"], row["buyer"],
                    row["buyer_url"], row["published_at"], row["expires_at"],
                    row["views"], now, existing["id"],
                ),
            )
            self.conn.commit()
            return int(existing["id"]), False

        cursor = self.conn.execute(
            """INSERT INTO projects(
                 source, external_id, url, title, description, category_id,
                 category_name, budget, budget_max, deadline_days, offers_count,
                 buyer, buyer_url, published_at, expires_at, views, raw_json,
                 first_seen_at, last_seen_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                project.source, project.external_id, row["url"], row["title"],
                row["description"], row["category_id"], row["category_name"],
                row["budget"], row["budget_max"], row["deadline_days"],
                row["offers_count"], row["buyer"], row["buyer_url"],
                row["published_at"], row["expires_at"], row["views"],
                json.dumps(project.raw, ensure_ascii=False), now, now,
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid or 0), True

    @synchronized
    def get_project(self, project_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        return dict(row) if row else None

    # --- scores ---------------------------------------------------------
    @synchronized
    def save_score(self, project_id: int, score: Score) -> None:
        self.conn.execute(
            """INSERT INTO scores(project_id, score, matched, reasons, computed_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(project_id) DO UPDATE SET
                 score=excluded.score, matched=excluded.matched,
                 reasons=excluded.reasons, computed_at=excluded.computed_at""",
            (
                project_id,
                round(score.score, 2),
                json.dumps(score.matched, ensure_ascii=False),
                json.dumps(score.reasons, ensure_ascii=False),
                _now(),
            ),
        )
        self.conn.commit()

    @synchronized
    def list_projects(
        self,
        *,
        min_score: float | None = None,
        limit: int = 20,
        since: str | None = None,
        unscored: bool = False,
        only_not_notified: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if min_score is not None:
            clauses.append("s.score >= ?")
            params.append(min_score)
        if since:
            clauses.append("p.first_seen_at >= ?")
            params.append(since)
        if unscored:
            clauses.append("s.project_id IS NULL")
        if only_not_notified:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM notifications n WHERE n.project_id = p.id)"
            )
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self.conn.execute(
            f"""SELECT p.*, s.score, s.matched, s.reasons
                FROM projects p
                LEFT JOIN scores s ON s.project_id = p.id
                {where}
                ORDER BY COALESCE(s.score, -1) DESC, p.published_at DESC
                LIMIT ?""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    @synchronized
    def unnotified_above(
        self, threshold: float, limit: int = 50, max_age_hours: float | None = None
    ) -> list[dict[str, Any]]:
        sql = """SELECT p.*, s.score, s.matched, s.reasons
               FROM projects p
               JOIN scores s ON s.project_id = p.id
               WHERE s.score >= ?
                 AND NOT EXISTS (
                     SELECT 1 FROM notifications n WHERE n.project_id = p.id
                 )"""
        params: list[Any] = [threshold]
        if max_age_hours and max_age_hours > 0:
            # julianday: first_seen_at в ISO с 'T', datetime('now') — с пробелом,
            # строковое сравнение здесь врёт (см. KW-6).
            sql += " AND julianday(p.first_seen_at) >= julianday('now', ?)"
            params.append(f"-{float(max_age_hours)} hours")
        sql += " ORDER BY s.score DESC, p.published_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    @synchronized
    def already_notified(self, project_id: int, channel: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM notifications WHERE project_id=? AND channel=?",
            (project_id, channel),
        ).fetchone()
        return row is not None

    @synchronized
    def mark_notified(
        self, project_id: int, channel: str, status: str = "sent", error: str | None = None
    ) -> None:
        self.conn.execute(
            """INSERT INTO notifications(project_id, channel, status, error, created_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(project_id, channel) DO UPDATE SET
                 status=excluded.status, error=excluded.error,
                 created_at=excluded.created_at""",
            (project_id, channel, status, error, _now()),
        )
        self.conn.commit()

    # --- drafts ---------------------------------------------------------
    @synchronized
    def save_draft(
        self, project_id: int, text: str, *, kind: str = "reply", model: str = ""
    ) -> int:
        cursor = self.conn.execute(
            "INSERT INTO drafts(project_id, kind, model, text, created_at) VALUES (?,?,?,?,?)",
            (project_id, kind, model, text, _now()),
        )
        self.conn.commit()
        return int(cursor.lastrowid or 0)

    @synchronized
    def latest_draft(self, project_id: int, kind: str = "reply") -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM drafts WHERE project_id=? AND kind=? ORDER BY id DESC LIMIT 1",
            (project_id, kind),
        ).fetchone()
        return dict(row) if row else None

    # --- events ---------------------------------------------------------
    @synchronized
    def log_event(
        self, kind: str, *, project_id: int | None = None, payload: dict[str, Any] | None = None
    ) -> None:
        self.conn.execute(
            "INSERT INTO events(kind, project_id, payload, created_at) VALUES (?,?,?,?)",
            (kind, project_id, json.dumps(payload or {}, ensure_ascii=False), _now()),
        )
        self.conn.commit()

    # --- аналитика ------------------------------------------------------
    @synchronized
    def stats(self) -> dict[str, Any]:
        def one(sql: str, params: Iterable[Any] = ()) -> Any:
            row = self.conn.execute(sql, tuple(params)).fetchone()
            return row[0] if row else 0

        return {
            "projects": one("SELECT COUNT(*) FROM projects"),
            "scored": one("SELECT COUNT(*) FROM scores"),
            "drafts": one("SELECT COUNT(*) FROM drafts"),
            "notifications": one("SELECT COUNT(*) FROM notifications"),
            "new_24h": one(
                "SELECT COUNT(*) FROM projects "
                "WHERE julianday(first_seen_at) >= julianday('now','-1 day')"
            ),
            "avg_score": round(one("SELECT COALESCE(AVG(score),0) FROM scores") or 0, 1),
            "last_scan": self.get_meta("last_scan_at", "—"),
        }

    @synchronized
    def by_category(self, since: str | None = None) -> list[dict[str, Any]]:
        sql = """SELECT category_name, COUNT(*) AS n, AVG(budget) AS avg_budget
                 FROM projects {where} GROUP BY category_name ORDER BY n DESC"""
        where = "WHERE first_seen_at >= ?" if since else ""
        params = (since,) if since else ()
        return [dict(r) for r in self.conn.execute(sql.format(where=where), params)]

    @synchronized
    def search_projects(
        self,
        *,
        min_score: float | None = None,
        max_score: float | None = None,
        category_id: str | None = None,
        since: str | None = None,
        search: str | None = None,
        order: str = "score",
        limit: int = 50,
        offset: int = 0,
        cap: int = 5000,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Отладочный список заказов: фильтры + поиск (кириллица — в Python)."""
        clauses: list[str] = []
        params: list[Any] = []
        if min_score is not None:
            clauses.append("s.score >= ?")
            params.append(float(min_score))
        if max_score is not None:
            clauses.append("s.score <= ?")
            params.append(float(max_score))
        if category_id:
            clauses.append("p.category_id = ?")
            params.append(str(category_id))
        if since:
            clauses.append("p.first_seen_at >= ?")
            params.append(since)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = [
            dict(r)
            for r in self.conn.execute(
                f"""SELECT p.*, s.score, s.matched, s.reasons
                    FROM projects p
                    LEFT JOIN scores s ON s.project_id = p.id
                    {where}""",
                params,
            ).fetchall()
        ]
        if search:
            needle = search.lower()
            rows = [
                r
                for r in rows
                if needle in " ".join(
                    str(r.get(k) or "")
                    for k in ("title", "description", "category_name")
                ).lower()
            ]
        if order == "date":
            rows.sort(key=lambda r: (r.get("first_seen_at") or "", r.get("score") or -1), reverse=True)
        else:
            rows.sort(
                key=lambda r: (r.get("score") if r.get("score") is not None else -1,
                               r.get("first_seen_at") or ""),
                reverse=True,
            )
        truncated = len(rows) > cap
        if truncated:
            rows = rows[:cap]
        total = len(rows)
        page = rows[offset: offset + limit]
        self._attach_notifications(page)
        return page, total, truncated

    @synchronized
    def _attach_notifications(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        ids = [int(r["id"]) for r in rows]
        marks = ",".join("?" * len(ids))
        found = self.conn.execute(
            f"SELECT project_id, channel, status, created_at FROM notifications "
            f"WHERE project_id IN ({marks}) ORDER BY created_at",
            ids,
        ).fetchall()
        by_project: dict[int, list[dict[str, Any]]] = {}
        for item in found:
            by_project.setdefault(int(item["project_id"]), []).append(dict(item))
        for row in rows:
            items = by_project.get(int(row["id"]), [])
            row["notified_at"] = items[-1]["created_at"] if items else None
            row["notified_channels"] = [f"{i['channel']}:{i['status']}" for i in items]

    @synchronized
    def notification_history(
        self,
        *,
        since: str | None = None,
        channel: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if since:
            clauses.append("n.created_at >= ?")
            params.append(since)
        if channel:
            clauses.append("n.channel = ?")
            params.append(channel)
        if status:
            clauses.append("n.status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = self.conn.execute(
            f"SELECT COUNT(*) FROM notifications n {where}", params
        ).fetchone()[0]
        rows = self.conn.execute(
            f"""SELECT n.id, n.created_at AS notified_at, n.channel, n.status, n.error,
                       n.project_id, p.title, p.url, p.budget, p.first_seen_at,
                       p.published_at, s.score
                FROM notifications n
                JOIN projects p ON p.id = n.project_id
                LEFT JOIN scores s ON s.project_id = p.id
                {where}
                ORDER BY n.id DESC LIMIT ? OFFSET ?""",
            [*params, limit, offset],
        ).fetchall()
        return [dict(r) for r in rows], int(total)

    @synchronized
    def alert_history(
        self,
        *,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["(e.kind LIKE 'alert_%' OR e.kind IN ('scan_failed','scan_rate_limited'))"]
        params: list[Any] = []
        if since:
            clauses.append("e.created_at >= ?")
            params.append(since)
        where = "WHERE " + " AND ".join(clauses)
        total = self.conn.execute(f"SELECT COUNT(*) FROM events e {where}", params).fetchone()[0]
        rows = self.conn.execute(
            f"""SELECT e.id, e.kind, e.payload, e.created_at, e.project_id, p.title
                FROM events e
                LEFT JOIN projects p ON p.id = e.project_id
                {where}
                ORDER BY e.id DESC LIMIT ? OFFSET ?""",
            [*params, limit, offset],
        ).fetchall()
        return [dict(r) for r in rows], int(total)

    @synchronized
    def recent_descriptions(self, since: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        where = "WHERE first_seen_at >= ?" if since else ""
        params: list[Any] = [since] if since else []
        params.append(limit)
        rows = self.conn.execute(
            f"""SELECT title, description, budget, category_name
                FROM projects {where} ORDER BY id DESC LIMIT ?""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    @synchronized
    def set_last_scan(self, when: str | None = None) -> None:
        self._set_meta("last_scan_at", when or _now())
