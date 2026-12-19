"""Дымовые тесты CLI: разбор аргументов и базовые команды."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from kwork_agent.cli import build_parser, main


class ParserTests(unittest.TestCase):
    def test_all_subcommands_registered(self) -> None:
        parser = build_parser()
        actions = [a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction"]
        commands = set(actions[0].choices)
        self.assertEqual(
            commands,
            {"scan", "list", "draft", "report", "cards", "serve", "status",
             "doctor", "pause", "resume", "logs", "service", "stats",
             "rescore", "notify-test", "backup", "restore", "init", "alerts", "eval-scoring"},
        )

    def test_scan_defaults(self) -> None:
        args = build_parser().parse_args(["scan"])
        self.assertFalse(args.no_notify)
        self.assertIsNone(args.pages)

    def test_draft_requires_id(self) -> None:
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["draft"])


class MainTests(unittest.TestCase):
    def test_version_exits_zero(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
            main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("kwork-agent", stdout.getvalue())

    def test_stats_on_empty_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.toml"
            config_path.write_text('[general]\ndata_dir = "data"\n', encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main(["--config", str(config_path), "stats"])
            self.assertEqual(code, 0)
            self.assertIn("projects", stdout.getvalue())

    def test_missing_config_falls_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main(["--config", str(Path(tmp) / "nope.toml"), "stats"])
            self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
