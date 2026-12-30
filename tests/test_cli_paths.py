"""Offline reproduction of GUI launch with a minimal PATH. Only fixture executables may run."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import llm, setup
from app.codex_models import CODEX_EFFORTS


@unittest.skipUnless(os.name == "posix", "Tests a minimal Unix GUI launch environment")
class GuiCliTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(tmp) / "profile with spaces"
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), PATH="/usr/bin:/bin:/usr/sbin:/sbin"))
        self.enterContext(patch.object(llm.CALL_LOG, "record"))
        self.api = {"provider": "codex_cli"}
        self.client = llm.create_text_client(self.api)

    def fixture(self, name="codex", directory=None, body="echo OK"):
        path = (directory or self.bin) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o700)
        return path

    def test_gui_detects_standalone_symlink_and_checks_without_launching(self):
        real = self.fixture(directory=self.home / ".codex/packages/standalone/current/bin")
        link = self.bin / "codex"
        link.symlink_to(real)
        with patch.object(llm.subprocess, "Popen") as start:
            self.assertTrue(llm.detect_cli_subscriptions()["codex_cli"])
            self.assertEqual(setup._check_text_api(self.api).level, "ok")
            argv = self.client._command("do not put me in argv")
            self.assertTrue(Path(argv[0]).samefile(real))
            self.assertEqual(argv[1:5], ["exec", "--sandbox", "read-only", "--skip-git-repo-check"])
            self.assertIn("--ephemeral", argv)
            self.assertIn("features.shell_tool=false", argv)
            self.assertNotIn("--model", argv)
            self.assertNotIn("--effort", argv)
            self.assertEqual(argv[-1], "-")
            self.assertNotIn("do not put me in argv", argv)
            start.assert_not_called()

    def test_connection_uses_private_child_path_and_preserves_profile(self):
        command = self.fixture(
            body=r"""
test "$1" = exec || exit 20
for last do :; done
test "$last" = - || exit 21
test "$CODEX_HOME" = "$HOME/secondary" || exit 22
test "$(cat)" = "[user]
只回复 OK" || exit 23
exec /usr/bin/env fixture-node-for-gui-test
"""
        )
        self.fixture("fixture-node-for-gui-test", body="echo GUI_LOCAL_OK")
        with patch.dict(os.environ, CODEX_HOME=str(self.home / "secondary")):
            before = os.environ.copy()
            self.assertEqual(self.client._command("")[0], str(command))
            self.assertIn("GUI_LOCAL_OK", self.client.test_connection())
            self.assertEqual(dict(os.environ), before)

    def test_relative_path_still_works_in_isolated_directory(self):
        path = self.fixture(body='test "$PWD" != "$HOME" || exit 4; echo OK')
        os.environ["PATH"] = os.path.relpath(path.parent)
        self.assertTrue(Path(self.client._command("")[0]).is_absolute())
        self.assertIn("连接成功", self.client.test_connection())

    def test_existing_path_wins_and_disappearing_alias_is_not_cached(self):
        self.fixture()
        explicit = self.fixture(directory=self.home / "custom")
        os.environ["PATH"] = str(explicit.parent) + os.pathsep + os.environ["PATH"]
        self.assertEqual(self.client._command("")[0], str(explicit))
        explicit.rename(explicit.with_suffix(".old"))
        self.assertEqual(self.client._command("")[0], str(self.bin / "codex"))

    def test_non_executable_and_dead_links_are_ignored(self):
        (self.bin / "codex").write_text("not executable")
        (self.home / ".codex/packages/standalone/current/bin").mkdir(parents=True)
        (self.home / ".codex/packages/standalone/current/bin/codex").symlink_to(self.home / "missing")
        with (
            patch("app.cli_paths._system_bins", return_value=[]),
            patch.object(llm.subprocess, "Popen") as start,
        ):
            self.assertFalse(llm.detect_cli_subscriptions()["codex_cli"])
            self.assertEqual(setup._check_text_api(self.api).level, "fail")
            with self.assertRaisesRegex(llm.LLMError, "未找到"):
                self.client.test_connection()
            start.assert_not_called()

    def test_broken_link_falls_back_to_official_executable(self):
        (self.bin / "codex").symlink_to(self.home / "absent")
        real = self.fixture(directory=self.home / ".codex/packages/standalone/current/bin")
        self.assertEqual(self.client._command("")[0], str(real))

    def test_same_resolver_for_claude_and_ollama(self):
        self.fixture("ollama")
        claude = self.fixture("claude", directory=self.home / ".npm-global/bin")
        available = llm.detect_cli_subscriptions()
        self.assertTrue(available["ollama"])
        self.assertTrue(available["claude_cli"])
        api = {"provider": "claude_cli", "model": "demo", "thinking_effort": "high"}
        self.assertEqual(setup._check_text_api(api).level, "ok")
        argv = llm.create_text_client(api)._command("")
        self.assertEqual(argv[0], str(claude))
        self.assertNotIn("--effort", argv)

    def test_codex_efforts_without_a_model_override(self):
        self.fixture()
        for effort in CODEX_EFFORTS:
            with self.subTest(effort=effort):
                client = llm.create_text_client(dict(self.api, thinking_effort=effort))
                argv = client._command("")
                self.assertNotIn("--model", argv)
                self.assertEqual(argv[-3:], ["--effort", effort, "-"])
        for effort in (None, "", "  ", "off", " OFF "):
            with self.subTest(effort=effort):
                client = llm.create_text_client(dict(self.api, thinking_effort=effort))
                self.assertNotIn("--effort", client._command(""))
                self.assertIn("思考深度：CLI 默认", client.test_connection())

    def test_invalid_effort_never_reaches_argv_or_logs(self):
        self.fixture()
        for bad in ("--help", "high --config", "xhigh\nlow", "private-effort", ["low"], 3):
            with self.subTest(bad=bad), patch.object(llm.subprocess, "Popen") as launch:
                with self.assertRaisesRegex(llm.LLMError, "思考深度"):
                    llm.create_text_client(dict(self.api, thinking_effort=bad)).test_connection()
                launch.assert_not_called()
                self.assertEqual(llm.CALL_LOG.record.call_args.kwargs["thinking"], "invalid")

    def test_selected_model_passes_to_test_interview_and_review(self):
        self.fixture(
            body=r"""
while test "$#" -gt 0 && test "$1" != "--model"; do shift; done
test "$2" = "model-x" && test "$3" = "--effort" && test "$4" = "xhigh" && test "$5" = "-" || exit 24
cat >/dev/null
echo SYNTHETIC_OK
"""
        )
        client = llm.create_text_client(dict(self.api, model=" model-x ", thinking_effort=" XHIGH "))
        message = client.test_connection()
        self.assertIn("model-x", message)
        self.assertIn("思考深度：xhigh", message)
        for kind in ("interview", "summary", "qa"):
            self.assertIn(
                "SYNTHETIC_OK",
                "".join(
                    client.stream_chat(
                        [{"role": "user", "content": "合成问题"}],
                        log_kind=kind,
                    )
                ),
            )

    def test_cli_specific_errors_never_echo_prompts_or_provider_details(self):
        for message, expected in (
            ("model_not_found", "模型不可用"),
            ("reasoning.effort is not supported for this model", "思考深度"),
            ("The requested model is not supported when using Codex with a ChatGPT account", "模型不可用"),
            ("unauthorized 401", "codex login"),
            ("You've hit your usage limit", "额度"),
            ("error sending request for url", "网络"),
            ("unexpected argument '--ephemeral'", "版本"),
        ):
            with self.subTest(message=message):
                self.fixture(body=f'echo "private-detail {message}" >&2; exit 1')
                with self.assertRaisesRegex(llm.LLMError, expected) as caught:
                    self.client.test_connection()
                self.assertNotIn("private-detail", str(caught.exception))

    def test_reject_invalid_manual_model_before_launch(self):
        self.fixture()
        for bad in ("--help", "a b", "a\nb", "model&x"):
            with self.subTest(bad=bad), patch.object(llm.subprocess, "Popen") as launch:
                with self.assertRaisesRegex(llm.LLMError, "模型 ID"):
                    llm.create_text_client(dict(self.api, model=bad)).test_connection()
                launch.assert_not_called()

    def test_node_dependency_error_does_not_echo_private_stderr(self):
        command = self.fixture(
            body="echo 'env: node: No such file or directory' >&2; echo 'sensitive-detail' >&2; exit 127"
        )
        self.assertEqual(self.client._command("")[0], str(command))
        with self.assertRaises(llm.LLMError) as error:
            self.client.test_connection()
        self.assertIn("Node.js", str(error.exception))
        self.assertNotIn("sensitive-detail", str(error.exception))
