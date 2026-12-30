"""Offline Codex catalog tests. Never invoke the user's CLI or read its profile."""

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from app import codex_models


def catalog(*models):
    return json.dumps({"models": models, "identity": "private-metadata"}).encode()


def visible(slug, **fields):
    return {"slug": slug, "visibility": "list", **fields}


def completed(raw, code=0):
    return subprocess.CompletedProcess([], code, raw, b"private-stderr")


class CodexModelTests(unittest.TestCase):
    def setUp(self):
        self.exe = "/path with spaces/bin/codex"
        self.env = {"CODEX_HOME": "/secondary profile"}
        self.resolve = self.enterContext(patch.object(codex_models, "resolve_cli", return_value=self.exe))
        self.environment = self.enterContext(
            patch.object(codex_models, "cli_environment", return_value=self.env)
        )
        self.run = self.enterContext(patch.object(subprocess, "run"))
        self.exists = self.enterContext(patch.object(Path, "is_file", autospec=True, return_value=False))
        self.read = self.enterContext(patch.object(Path, "read_bytes", autospec=True))

    def test_only_visible_cli_models_and_safe_fields_in_priority_order(self):
        self.run.return_value = completed(
            catalog(
                None,
                {},
                {"slug": "unknown"},
                {"slug": "hidden", "visibility": "hide"},
                {"slug": "unlisted", "visibility": "none"},
                visible("disabled", supported_in_cli=False),
                visible(None),
                visible(""),
                visible("bad\nid"),
                visible("--flag"),
                visible("b", priority=2, display_name=" B ", is_default=True, description="private-info"),
                visible("a/1.2-mini", priority=1, supported_in_api=False),
                visible("b", display_name="duplicate"),
                visible("c", priority="bad", display_name=3),
            )
        )
        result = codex_models.discover_codex_models()
        self.assertEqual(result["source"], "cli")
        self.assertEqual(
            result["models"],
            [
                {"id": "a/1.2-mini", "name": "a/1.2-mini", "default": False, "efforts": [], "default_effort": ""},
                {"id": "b", "name": "B", "default": True, "efforts": [], "default_effort": ""},
                {"id": "c", "name": "c", "default": False, "efforts": [], "default_effort": ""},
            ],
        )
        self.assertNotIn("private", str(result))
        self.resolve.assert_called_once_with("codex")
        self.environment.assert_called_once_with(self.exe)
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args, ([self.exe, "debug", "models"],))
        kwargs = self.run.call_args.kwargs
        self.assertIs(kwargs["env"], self.env)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.exists.assert_not_called()

    def test_model_efforts_are_ordered_deduplicated_and_sanitized(self):
        levels = [
            {"effort": "medium", "description": "private-description"},
            None, "high", [], {}, {"effort": []}, {"effort": "off"},
            {"effort": "private-value"}, {"effort": "--help"}, {"effort": "medium"},
            {"effort": "low"}, {"effort": "xhigh"}, {"effort": "persistent"},
        ]
        self.run.return_value = completed(catalog(
            visible("a", supported_reasoning_levels=levels, default_reasoning_level="medium"),
            visible("b", supported_reasoning_levels=levels, default_reasoning_level="max"),
            visible("c", supported_reasoning_levels={"effort": "ultra"}, default_reasoning_level=[]),
        ))
        result = codex_models.discover_codex_models()
        first, second, third = result["models"]
        self.assertEqual(first["efforts"], ["medium", "low", "xhigh", "persistent"])
        self.assertEqual(first["default_effort"], "medium")
        self.assertEqual(second["default_effort"], "")
        self.assertEqual(third["efforts"], [])
        self.assertEqual(third["default_effort"], "")
        self.assertNotIn("private", str(result))

    def test_missing_cli_does_not_offer_stale_cache(self):
        self.resolve.return_value = None
        result = codex_models.discover_codex_models()
        self.assertEqual(result["source"], "none")
        self.assertIn("未找到", result["message"])
        self.assertEqual(result["models"], [])
        self.run.assert_not_called()
        self.exists.assert_not_called()

    def test_nonzero_ignores_stdout_and_uses_only_selected_profile_cache(self):
        self.run.return_value = completed(catalog(visible("wrong")), code=1)
        self.exists.return_value = True
        self.read.return_value = catalog(
            visible("cached", supported_reasoning_levels=[{"effort": "high"}], default_reasoning_level="high"),
            {"slug": "hidden", "visibility": "hide"},
        )
        result = codex_models.discover_codex_models()
        self.read.assert_called_once_with(Path(self.env["CODEX_HOME"]) / "models_cache.json")
        self.assertEqual(result["source"], "cache")
        self.assertEqual([m["id"] for m in result["models"]], ["cached"])
        self.assertEqual(result["models"][0]["efforts"], ["high"])
        self.assertEqual(result["models"][0]["default_effort"], "high")
        self.assertIn("缓存", result["message"])
        self.assertIn("候选", result["message"])
        self.assertNotIn("private", str(result))
        self.run.assert_called_once()

    def test_timeout_uses_default_cache_and_refresh_is_not_memoized(self):
        self.env.clear()
        self.run.side_effect = [
            subprocess.TimeoutExpired("private-command", 2, output=b"private-output"),
            completed(catalog(visible("refreshed"))),
        ]
        self.exists.return_value = True
        self.read.return_value = catalog(visible("cached"))
        with patch.object(Path, "home", return_value=Path("/fake-home")):
            result = codex_models.discover_codex_models(timeout=2)
        self.read.assert_called_once_with(Path("/fake-home/.codex/models_cache.json"))
        self.assertIn("超时", result["message"])
        self.assertNotIn("private", str(result))
        self.assertEqual(codex_models.discover_codex_models()["models"][0]["id"], "refreshed")
        self.assertEqual(self.resolve.call_count, 2)

    def test_bad_or_empty_results_and_corrupt_cache_fall_back_to_bundled(self):
        self.exists.return_value = True
        self.read.return_value = b"malformed private-cache"
        for raw in (b"", b"\xff", b"[]", b'{"models":{}}', catalog(), catalog({"visibility": "hide"})):
            with self.subTest(raw=raw):
                self.run.side_effect = [completed(raw), completed(catalog(visible("offline")))]
                result = codex_models.discover_codex_models()
                self.assertEqual(result["source"], "bundled")
                self.assertEqual(result["models"][0]["id"], "offline")
                self.assertIn("内置", result["message"])
                self.assertIn("候选", result["message"])
                self.assertNotIn("private", str(result))
                self.assertEqual(self.run.call_args.args[0], [self.exe, "debug", "models", "--bundled"])

    def test_unsupported_command_and_unreadable_cache_are_nonfatal(self):
        self.exists.return_value = True
        self.read.side_effect = PermissionError("private-path")
        self.run.side_effect = [completed(b"private-help", 2), FileNotFoundError("private-path")]
        result = codex_models.discover_codex_models()
        self.assertEqual(result["source"], "none")
        self.assertEqual(result["models"], [])
        self.assertNotIn("private", str(result))

    def test_second_probe_is_bounded_by_remaining_time(self):
        self.run.side_effect = subprocess.TimeoutExpired("private-command", 2)
        with patch.object(codex_models.time, "monotonic", side_effect=[1.0, 2.75]):
            result = codex_models.discover_codex_models(timeout=2)
        self.assertEqual(result["source"], "none")
        self.assertIn("超时", result["message"])
        self.assertLessEqual(self.run.call_args_list[0].kwargs["timeout"], 2)
        self.assertEqual(self.run.call_args_list[1].kwargs["timeout"], 0.25)
