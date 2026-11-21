"""Бэкап, проверка и восстановление базы.

Почему не `cp` файла: база живёт в WAL-режиме, и копирование `.db` на ходу даёт
несогласованный снапшот. `VACUUM INTO` отдаёт целостную копию на живой базе,
не останавливая агента.

Артефакт — один `.tar.gz`: консистентная база, конфиг, профиль и манифест
с версией, счётчиками и результатом integrity_check.
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import __version__

BACKUP_PREFIX = "kwork-agent-backup-"
ARCHIVE_DB = "kwork.db"
ARCHIVE_MANIFEST = "manifest.json"


class BackupError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _vacuum_into(source: Path, target: Path) -> None:
    """Целостная копия живой базы без её остановки."""
    try:
        conn = sqlite3.connect(str(source))
        try:
            conn.execute("VACUUM INTO ?", (str(target),))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise BackupError(f"не удалось снять снапшот: {exc}") from exc


def _manifest(source: Path, snapshot: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(snapshot))
    try:
        counts = {}
        for table in ("projects", "scores", "drafts", "notifications"):
            try:
                counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                counts[table] = None
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        schema = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    finally:
        conn.close()
    return {
        "app_version": __version__,
        "created_at": _now(),
        "source_db": str(source),
        "schema_version": schema[0] if schema else None,
        "counts": counts,
        "integrity": integrity,
        "snapshot_bytes": snapshot.stat().st_size,
    }


def create_backup(
    db_path: str | Path,
    out_dir: str | Path,
    *,
    config_path: str | Path | None = None,
    profile_path: str | Path | None = None,
    extra_files: Iterable[str | Path] = (),
) -> Path:
    """Снимает снапшот и упаковывает всё в один архив. Возвращает путь к нему."""
    db_path = Path(db_path)
    if not db_path.exists():
        raise BackupError(f"база не найдена: {db_path}")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = out_dir / f"{BACKUP_PREFIX}{stamp}.tar.gz"

    with tempfile.TemporaryDirectory(prefix="kwork-backup-") as tmp:
        snapshot = Path(tmp) / ARCHIVE_DB
        _vacuum_into(db_path, snapshot)
        manifest = _manifest(db_path, snapshot)

        with tarfile.open(target, "w:gz") as archive:
            archive.add(snapshot, arcname=ARCHIVE_DB)
            for label, path in (("config.toml", config_path), ("profile.toml", profile_path)):
                if path and Path(path).exists():
                    archive.add(str(path), arcname=label)
            for extra in extra_files:
                extra_path = Path(extra)
                if extra_path.exists():
                    archive.add(str(extra_path), arcname=extra_path.name)
            payload = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
            info = tarfile.TarInfo(ARCHIVE_MANIFEST)
            info.size = len(payload)
            info.mtime = int(datetime.now().timestamp())
            archive.addfile(info, io.BytesIO(payload))

    return target


def check_backup(archive_path: str | Path) -> tuple[bool, dict[str, Any]]:
    """Проверяет архив: читается ли, цела ли база, сходятся ли счётчики."""
    archive_path = Path(archive_path)
    if not archive_path.exists():
        return False, {"error": f"файл не найден: {archive_path}"}

    details: dict[str, Any] = {"archive": str(archive_path), "size_bytes": archive_path.stat().st_size}
    try:
        with tempfile.TemporaryDirectory(prefix="kwork-check-") as tmp:
            with tarfile.open(archive_path, "r:gz") as archive:
                names = archive.getnames()
                if ARCHIVE_DB not in names:
                    return False, {**details, "error": f"в архиве нет {ARCHIVE_DB}"}
                archive.extract(ARCHIVE_DB, tmp, filter="data")
                manifest = {}
                if ARCHIVE_MANIFEST in names:
                    member = archive.extractfile(ARCHIVE_MANIFEST)
                    if member is not None:
                        manifest = json.loads(member.read().decode("utf-8"))

            conn = sqlite3.connect(str(Path(tmp) / ARCHIVE_DB))
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                counts = {}
                for table in ("projects", "scores", "drafts", "notifications"):
                    try:
                        counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    except sqlite3.Error:
                        counts[table] = None
            finally:
                conn.close()
    except (tarfile.TarError, OSError, sqlite3.Error, ValueError) as exc:
        return False, {**details, "error": f"{type(exc).__name__}: {exc}"}

    problems = []
    if integrity != "ok":
        problems.append(f"integrity_check: {integrity}")
    expected = (manifest or {}).get("counts") or {}
    for table, value in expected.items():
        actual = counts.get(table)
        if value is not None and actual != value:
            problems.append(f"{table}: в манифесте {value}, в базе {actual}")

    ok = not problems
    return ok, {
        **details,
        "ok": ok,
        "integrity": integrity,
        "counts": counts,
        "manifest": manifest,
        "problems": problems,
    }


def restore_backup(
    archive_path: str | Path,
    target_db: str | Path,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Раскладывает базу из архива. Вызывать только на остановленном агенте."""
    archive_path = Path(archive_path)
    target_db = Path(target_db)
    ok, details = check_backup(archive_path)
    if not ok:
        raise BackupError(f"бэкап не прошёл проверку: {details.get('problems') or details.get('error')}")
    if target_db.exists() and not overwrite:
        raise BackupError(f"{target_db} уже существует, нужен overwrite=True")

    target_db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="kwork-restore-") as tmp:
        with tarfile.open(archive_path, "r:gz") as archive:
            archive.extract(ARCHIVE_DB, tmp, filter="data")
        # Старые WAL/SHM рядом с целью только помешают новой базе.
        for suffix in ("-wal", "-shm"):
            stale = target_db.with_name(target_db.name + suffix)
            if stale.exists():
                stale.unlink()
        shutil.copy2(Path(tmp) / ARCHIVE_DB, target_db)
    return details
