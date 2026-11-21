"""Тесты бэкапа: консистентность, проверка архива, восстановление."""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from kwork_agent.backup import (
    ARCHIVE_DB,
    ARCHIVE_MANIFEST,
    BackupError,
    check_backup,
    create_backup,
    restore_backup,
)
from kwork_agent.db import DB
from kwork_agent.models import Project, Score


def fill(db: DB, count: int = 3) -> None:
    for index in range(count):
        project_id, _ = db.upsert_project(
            Project(
                source="kwork",
                external_id=f"b{index}",
                title=f"Заказ {index}",
                description="Kubernetes",
                budget=1000.0 * (index + 1),
                category_id="37",
            )
        )
        db.save_score(project_id, Score(project_id=project_id, score=50.0 + index))
    db.save_draft(1, "черновик", model="offline-template")


class BackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "data" / "kwork.db"
        self.db = DB(self.db_path)
        fill(self.db)
        self.db.close()
        self.out = self.root / "backups"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_create_backup_produces_archive(self) -> None:
        archive = create_backup(self.db_path, self.out)
        self.assertTrue(archive.exists())
        self.assertIn("kwork-agent-backup-", archive.name)
        self.assertTrue(archive.name.endswith(".tar.gz"))
        with tarfile.open(archive, "r:gz") as tar:
            names = tar.getnames()
        self.assertIn(ARCHIVE_DB, names)
        self.assertIn(ARCHIVE_MANIFEST, names)

    def test_backup_includes_config_and_profile(self) -> None:
        config = self.root / "config.toml"
        profile = self.root / "profile.toml"
        config.write_text("[general]\n", encoding="utf-8")
        profile.write_text("[profile]\nname='x'\n", encoding="utf-8")
        archive = create_backup(
            self.db_path, self.out, config_path=config, profile_path=profile
        )
        with tarfile.open(archive, "r:gz") as tar:
            names = tar.getnames()
        self.assertIn("config.toml", names)
        self.assertIn("profile.toml", names)

    def test_check_backup_ok(self) -> None:
        archive = create_backup(self.db_path, self.out)
        ok, details = check_backup(archive)
        self.assertTrue(ok, msg=details)
        self.assertEqual(details["integrity"], "ok")
        self.assertEqual(details["counts"]["projects"], 3)
        self.assertEqual(details["manifest"]["counts"]["projects"], 3)

    def test_check_missing_file(self) -> None:
        ok, details = check_backup(self.root / "нет-такого.tar.gz")
        self.assertFalse(ok)
        self.assertIn("не найден", details["error"])

    def test_check_garbage_archive(self) -> None:
        broken = self.root / "broken.tar.gz"
        broken.write_bytes("это не архив".encode("utf-8"))
        ok, details = check_backup(broken)
        self.assertFalse(ok)
        self.assertIn("error", details)

    def test_check_archive_without_db(self) -> None:
        archive = self.root / "empty.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            payload = b"{}"
            info = tarfile.TarInfo(ARCHIVE_MANIFEST)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        ok, details = check_backup(archive)
        self.assertFalse(ok)
        self.assertIn(ARCHIVE_DB, details["error"])

    def test_restore_into_new_file(self) -> None:
        archive = create_backup(self.db_path, self.out)
        target = self.root / "restored" / "kwork.db"
        details = restore_backup(archive, target)
        self.assertEqual(details["counts"]["projects"], 3)
        restored = DB(target)
        try:
            self.assertEqual(restored.stats()["projects"], 3)
        finally:
            restored.close()

    def test_restore_refuses_existing_target(self) -> None:
        archive = create_backup(self.db_path, self.out)
        with self.assertRaises(BackupError):
            restore_backup(archive, self.db_path)
        # с overwrite — разрешено
        restore_backup(archive, self.db_path, overwrite=True)

    def test_restore_removes_stale_wal(self) -> None:
        archive = create_backup(self.db_path, self.out)
        target = self.root / "restored" / "kwork.db"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"old")
        (target.parent / "kwork.db-wal").write_bytes(b"stale")
        restore_backup(archive, target, overwrite=True)
        self.assertFalse((target.parent / "kwork.db-wal").exists())

    def test_missing_db_raises(self) -> None:
        with self.assertRaises(BackupError):
            create_backup(self.root / "no.db", self.out)

    def test_backup_does_not_modify_source(self) -> None:
        before = self.db_path.read_bytes()
        create_backup(self.db_path, self.out)
        self.assertEqual(self.db_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
