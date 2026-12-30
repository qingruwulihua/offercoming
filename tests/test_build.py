"""Packaging inputs and macOS deployment targets can be checked without signing an app."""

import os
import runpy
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import Mock, patch

import build


class BuildTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "macOS share build only")
    def test_share_sysconfig_keeps_build_settings_without_local_paths(self):
        import sysconfig

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = sysconfig._get_sysconfigdata_name()
            source = root / (name + ".py")
            prefix = str(root / "private-python")
            settings = {"CFLAGS": f"-I{prefix}/include", "SOABI": "cpython-test", "SIZEOF_INT": 4}
            original = f"build_time_vars = {settings!r}\n"
            source.write_text(original, encoding="utf-8")
            with (
                patch.object(build, "OUTPUT", root),
                patch.object(sys, "base_prefix", prefix),
                patch("importlib.util.find_spec", return_value=Mock(origin=str(source))),
            ):
                folder = build._share_sysconfig_dir()
            bundled = runpy.run_path(str(folder / source.name))["build_time_vars"]
            self.assertEqual(bundled, {**settings, "CFLAGS": "-I/usr/local/include"})
            self.assertEqual(source.read_text(encoding="utf-8"), original)

    def test_offline_pdf_renderer_and_mcp_schema_dependencies_bundled(self):
        opts = build._build_options()
        for module in ("pypdfium2", "pypdfium2_raw", "jsonschema_specifications"):
            self.assertIn(module, opts)
        self.assertEqual(build.APP_VERSION, "1.2.0")

    def test_macos_keeps_local_asr_and_scopes_its_exclusions(self):
        opts = build._mac_build_options()
        pairs = set(zip(opts, opts[1:], strict=False))
        for module in ("faster_whisper", "sherpa_onnx", "sounddevice"):
            self.assertIn(("--hidden-import", module), pairs)
            self.assertNotIn(("--collect-all", module), pairs)
        for module in ("onnxruntime", "hf_xet"):
            self.assertIn(("--exclude-module", module), pairs)
            self.assertNotIn(module, build._build_options())
        hooks = build.ROOT / "hooks" / "macOS"
        self.assertIn(("--additional-hooks-dir", str(hooks)), pairs)
        self.assertNotIn(str(hooks), build._build_options())
        for module in ("PySide6.QtCore", "PySide6.QtGui", "sounddevice"):
            self.assertTrue((hooks / f"hook-{module}.py").is_file())

    def test_whisper_uses_pcm_and_does_not_require_silero_vad(self):
        import numpy as np
        from app.asr_local import LocalWhisperASR
        from app.audio import _encode_wav

        model = Mock()
        model.transcribe.return_value = ([], None)
        with patch.object(LocalWhisperASR, "_ensure_model", return_value=model):
            LocalWhisperASR().transcribe(_encode_wav(np.zeros(3200), 16000))
        audio = model.transcribe.call_args.args[0]
        self.assertIsInstance(audio, np.ndarray)
        self.assertEqual(audio.dtype, np.float32)
        self.assertIs(model.transcribe.call_args.kwargs["vad_filter"], False)

    @unittest.skipUnless(find_spec("PyInstaller"), "requires PyInstaller Qt hooks")
    def test_macos_qt_plugins_keep_native_input_offscreen_and_image_support(self):
        hooks = build.ROOT / "hooks" / "macOS"
        keep = ["libqcocoa.dylib", "libqoffscreen.dylib", "libqjpeg.dylib"]
        drop = ["libqtvirtualkeyboardplugin.dylib", "libqpdf.dylib"]
        plugins = [(f"/qt/{name}", "plugins") for name in keep + drop]
        with patch("PyInstaller.utils.hooks.qt.add_qt6_dependencies", return_value=([], plugins, [])):
            gui = runpy.run_path(str(hooks / "hook-PySide6.QtGui.py"))
        self.assertEqual([Path(src).name for src, _ in gui["binaries"]], keep)

    def test_example_matches_defaults_without_keys(self):
        import json

        example = json.loads((build.ROOT / "config.example.json").read_text(encoding="utf-8"))
        self.assertTrue(all(not v.get("api_key") for v in example.values()))
        self.assertTrue(example == build.DEFAULT_CONFIG)

    def test_data_inputs_are_absolute_and_do_not_include_personal_files(self):
        opts = build._build_options()
        sources = [
            Path(opts[i + 1].rsplit(os.pathsep, 1)[0]) for i, v in enumerate(opts) if v == "--add-data"
        ]
        self.assertEqual(
            set(sources), {build.ROOT / "app" / "mobile.html", build.ROOT / "app" / "web_ui" / "index.html"}
        )
        self.assertTrue(all(p.is_absolute() and p.is_file() for p in sources))
        self.assertNotIn(str(build.ROOT / "config.json"), opts)

    @unittest.skipUnless(sys.platform == "darwin", "Mach-O metadata only")
    def test_deployment_floor_from_macho_including_bindings(self):
        if not find_spec("macholib"):
            self.skipTest("install PyInstaller to inspect Mach-O files")
        from PySide6 import QtGui

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Contents").mkdir()
            (root / "Contents" / "readme.txt").write_text("ignored")
            import shutil

            shutil.copy2(QtGui.__file__, root / "Contents" / "bindings.so")
            target = build._mac_minimum_version(root)
            self.assertGreaterEqual(tuple(map(int, target.split("."))), (13, 0))
            import subprocess
            import platform

            report = subprocess.check_output(
                ["otool", "-arch", platform.machine(), "-l", QtGui.__file__], text=True
            )
            required = next(
                line.strip().split()[-1]
                for line in report.splitlines()
                if line.strip().startswith("minos ")
            )
            self.assertGreaterEqual(
                tuple(map(int, target.split("."))), tuple(map(int, required.split(".")))
            )
