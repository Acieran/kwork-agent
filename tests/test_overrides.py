"""Тесты переопределений скоринга (data/scoring_overrides.toml)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kwork_agent.config import Config
from kwork_agent.models import Project, Score
from kwork_agent.overrides import (
    OverrideError,
    ScoringOverrides,
    apply,
    from_payload,
    load,
    reset,
    save_atomic,
    validate,
)
from kwork_agent.pipeline import Pipeline
from kwork_agent.scoring import Profile, ScoringSettings

ROOT = Path(__file__).resolve().parent.parent
PROFILE = Profile.load(ROOT / "profile.toml")


class OverrideUnitTests(unittest.TestCase):
    def test_roundtrip_and_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scoring_overrides.toml"
            overrides = ScoringOverrides(
                weights={"python": 5.0, "sysadmin": 12.0},
                settings={"notify_threshold": 40.0, "price_min": 2500.0, "saturation": 45.0},
            )
            self.assertEqual(validate(PROFILE, overrides), [])
            save_atomic(path, overrides)
            loaded = load(path)
            self.assertEqual(loaded.weights, overrides.weights)
            self.assertEqual(loaded.settings, overrides.settings)
            profile, settings = apply(PROFILE, ScoringSettings(), loaded)
            by_name = {skill.name: skill.weight for skill in profile.skills}
            self.assertEqual(by_name["python"], 5.0)
            self.assertEqual(settings.price_min, 2500.0)
            self.assertEqual(settings.saturation, 45.0)
            # базовый профиль не изменился
            base = {skill.name: skill.weight for skill in PROFILE.skills}
            self.assertEqual(base["python"], 10.0)
            self.assertTrue(path.exists())
            self.assertTrue(reset(path))
            self.assertFalse(path.exists())
            self.assertEqual(load(path).weights, {})

    def test_validation_errors(self) -> None:
        errors = validate(
            PROFILE,
            ScoringOverrides(weights={"python": 999, "nope": 1}, settings={"nope": 1}),
        )
        self.assertTrue(any("python" in e for e in errors))
        self.assertTrue(any("nope" in e for e in errors))
        self.assertTrue(validate(PROFILE, ScoringOverrides(settings={"notify_threshold": 150})))

    def test_from_payload(self) -> None:
        ov = from_payload({"weights": {"python": "7"}, "settings": {"price_min": 3000}})
        self.assertEqual(ov.weights, {"python": 7.0})
        self.assertEqual(ov.settings, {"price_min": 3000.0})
        with self.assertRaises(OverrideError):
            from_payload({"weights": {"python": "abc"}})
        with self.assertRaises(OverrideError):
            from_payload({"weights": []})

    def test_bad_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scoring_overrides.toml"
            path.write_text("[scoring\nnot toml", encoding="utf-8")
            with self.assertRaises(OverrideError):
                load(path)


class PipelineOverrideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "config.toml").write_text(
            f"""
[general]
data_dir = "data"

[scoring]
profile_path = "{ROOT / 'profile.toml'}"
notify_threshold = 45
price_min = 3000

[notify]
channels = ["file"]
""",
            encoding="utf-8",
        )
        self.config = Config.load(root / "config.toml")
        self.pipeline = Pipeline(self.config)

    def tearDown(self) -> None:
        self.pipeline.db.close()
        self.tmp.cleanup()

    def test_reload_changes_profile_threshold_and_rescore(self) -> None:
        self.assertEqual(self.pipeline.notify_threshold, 45)
        project_id, _ = self.pipeline.db.upsert_project(
            Project(
                source="kwork", external_id="ov1", title="Kubernetes кластер",
                description="Docker и Linux", category_id="37", budget=30000.0,
                offers_count=2, deadline_days=14,
            )
        )
        self.pipeline.rescore_all()
        before = self.pipeline.db.list_projects(limit=1)[0]["score"]
        save_atomic(
            self.pipeline.overrides_path,
            ScoringOverrides(
                weights={"kubernetes": 1.0},
                settings={"notify_threshold": 40.0, "price_min": 2000.0},
            ),
        )
        self.pipeline.reload_scoring()
        self.pipeline.rescore_all()
        after = self.pipeline.db.list_projects(limit=1)[0]["score"]
        self.assertEqual(self.pipeline.notify_threshold, 40.0)
        self.assertLess(after, before)
        self.assertEqual(
            self.pipeline.db.list_projects(limit=1)[0]["id"], project_id
        )


if __name__ == "__main__":
    unittest.main()
