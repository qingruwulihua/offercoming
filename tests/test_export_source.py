"""Source releases must be reproducible and independent of local data and Git history."""

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import export_source as exporter


class ExportSourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "checkout"
        self.output = Path(tmp.name) / "out/source.zip"
        for name in exporter.REQUIRED:
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in ("app/config.py", "config.example.json"):
                target.write_bytes((exporter.ROOT / name).read_bytes())
            else:
                target.write_text(name, encoding="utf-8")

    def export(self):
        return exporter.export_source("1.2.0", self.output, root=self.root)

    def test_only_named_public_files_and_reproducible(self):
        optional = {"LICENSE.md"}
        private = {
            "config.json", "HANDOFF.md", "history.db", "knowledge/profile.md", "notes/note.md",
            "models/weights.bin", ".env", "index/cache", "tests/test_private.py", "app/private.py",
            "docs/images/private.png", "native/bin/helper", "examples/resume.md", ".git/config",
            "dist/offercoming.app/Contents/Info.plist", "build/main.py", "hooks/hook-sounddevice.py",
        }
        for name in optional | private:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name, encoding="utf-8")
        names = exporter.REQUIRED | optional
        self.assertEqual(self.export(), len(names))
        with zipfile.ZipFile(self.output) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.namelist(), [f"offercoming-1.2.0/{p}" for p in sorted(names)])
            self.assertEqual(z.read("offercoming-1.2.0/docs/quickstart.md"), b"docs/quickstart.md")
        (self.root / "README.md").touch()
        other = self.output.with_name("second.zip")
        exporter.export_source("1.2.0", other, root=self.root)
        self.assertEqual(self.output.read_bytes(), other.read_bytes())

    def test_optional_files_absent_and_destination_never_overwritten(self):
        self.assertEqual(self.export(), len(exporter.REQUIRED))
        original = self.output.read_bytes()
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(self.output.read_bytes(), original)

    def test_refuse_missing_required_file_or_unsafe_version(self):
        with self.assertRaises(ValueError):
            exporter.export_source("../unsafe", self.output, root=self.root)
        for name in (
            "main.py", "docs/quickstart.md", "docs/images/workspace.png", "docs/images/guide.png",
            "hooks/macOS/hook-PySide6.QtGui.py", "hooks/macOS/hook-PySide6.QtCore.py",
            "hooks/macOS/hook-sounddevice.py",
        ):
            with self.subTest(name=name):
                path = self.root / name
                path.unlink()
                with self.assertRaises(FileNotFoundError) as caught:
                    self.export()
                self.assertIn(name, str(caught.exception))
                self.assertNotIn(str(self.root), str(caught.exception))
                self.assertFalse(self.output.parent.exists())
                path.write_text(name, encoding="utf-8")

    def test_refuse_dirty_example_including_duplicate_fields(self):
        example = self.root / "config.example.json"
        original = example.read_text(encoding="utf-8")
        for field, value in (("text_api", {"api_key": "demo"}), ("knowledge", {"company": "demo"}),
                             ("mcp", {"servers": [{"command": "demo"}]})):
            cfg = json.loads(original)
            cfg[field].update(value)
            example.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "config.example.json"):
                self.export()
        example.write_text(original.replace("{", '{"extra":1,"extra":2,', 1), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "config.example.json"):
            self.export()
        self.assertFalse(self.output.exists())

    def test_refuse_linked_directories_and_files(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "quickstart.md").write_text("private", encoding="utf-8")
        link = self.root / "docs"
        saved_docs = link.rename(self.root / "saved_docs")
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.export()
        link.unlink()
        saved_docs.rename(link)
        file = self.root / "README.md"
        file.unlink()
        file.symlink_to(outside / "quickstart.md")
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.export()
        self.assertFalse(self.output.exists())

    def test_output_directory_cannot_redirect_export(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        try:
            self.output.parent.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        self.output = self.output.parent / "nested" / "source.zip"
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.export()
        self.assertEqual(list(outside.iterdir()), [])

    def test_refuse_hardlinked_source(self):
        outside = self.root.parent / "outside"
        outside.write_text("private", encoding="utf-8")
        file = self.root / "README.md"
        file.unlink()
        try:
            file.hardlink_to(outside)
        except OSError as exc:
            self.skipTest(f"Hard links unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "README.md"):
            self.export()
        self.assertFalse(self.output.exists())

    def test_refuse_local_paths_and_credential_patterns_without_echo(self):
        for marker in (
            "/" + "Users/demo/private", r"\/" + r"Users\/demo\/private",
            "/" + "var/folders/fixture", "C:" + r"\Users\demo\private",
            "sk-" + "x" * 32, 'api_key="' + "x" * 32 + '"',
            'password="' + "x!" * 16 + '"', "https://example.invalid/?access_token=" + "x" * 16,
        ):
            (self.root / "main.py").write_text(marker, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "main.py") as caught:
                self.export()
            self.assertNotIn(marker, str(caught.exception))
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
