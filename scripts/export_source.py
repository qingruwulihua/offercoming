"""Build the public offercoming source ZIP without loading the app or its user data."""

from __future__ import annotations

import argparse
import ast
import json
import re
import stat
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Keep an exact inventory. Never recurse through the checkout or consult local Git settings.
REQUIRED = frozenset("""
.gitignore README.md DESIGN.md requirements.txt config.example.json build.py main.py
app/mobile.html app/web_ui/index.html
examples/faq.md examples/faq_mcp.py hooks/hook-webrtcvad.py
hooks/macOS/hook-PySide6.QtCore.py hooks/macOS/hook-PySide6.QtGui.py hooks/macOS/hook-sounddevice.py
docs/quickstart.md docs/images/workspace.png docs/images/guide.png docs/images/exam.png
native/mac_helper.swift native/make_icon.py resources/AppIcon.icns resources/AppIcon.png
scripts/export_source.py
""".split()) | {
    f"app/{name}.py" for name in """
    __init__ app asr_local audio call_log capture cli_paths codex_models config control
    dialogs document_import hints history hotkeys llm mac_editing mcp_client mcp_context
    notes overlay pdf_ocr platform_mac rag region remote remote_dialog review setup
    streaming_asr talking_points web_shell window_sharing workers
    ui/__init__ ui/icons ui/pages ui/theme ui/widgets
    """.split()
} | {
    f"tests/{name}.py" for name in """
    check_codex_cli check_lifecycle check_macos_ui check_streaming check_window_sharing
    test_audio test_audio_edges test_build test_cli_paths test_codex_models test_export_source
    test_mac_editing test_mcp test_mcp_context test_mcp_ui test_mobile test_ocr test_panels
    test_panels_web test_runtime test_setup test_storage test_window_sharing test_workers
    """.split()
}

OPTIONAL = {"LICENSE", "LICENSE.md"}

LOCAL_PATH = re.compile(
    rb"(?i)/(?:Users|home|root|Volumes|(?:private/)?var/folders)/|[a-z]:[\\/]+Users[\\/]+"
)
CREDENTIAL = re.compile(
    rb"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{16,}|github_pat_\w{16,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
    rb"|AIza[\w-]{30,}|xox[baprs]-[\w-]{10,})"
    rb"""|(?i:(?:api[_-]?key|token|secret|password|authorization)["']?\s*[:=]\s*["'][^\s'"]{16,}["'])"""
    rb"|(?i:[?&](?:key|api[_-]?key|password|access_token|token|secret)=[\w.+/=-]{4,})"
    rb"|(?i:\bBearer [a-z\d._~+/-]{20,})"
    rb"|-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----|https?://[^/\s@]+:[^/\s@]+@"
)


def _check_example(files: dict[str, bytes]) -> None:
    # Importing app.config can create directories or migrate real settings. Read literals only.
    tree = ast.parse(files["app/config.py"], filename="app/config.py")
    prompts = {
        stmt.targets[0].id: stmt.value for stmt in tree.body
        if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id.endswith("_PROMPT") and isinstance(stmt.value, ast.Constant)
    }
    for stmt in tree.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) \
                and stmt.target.id == "DEFAULT_CONFIG":
            node = stmt.value
            break
    else:
        raise ValueError("Missing DEFAULT_CONFIG in app/config.py")
    for item in ast.walk(node):
        if isinstance(item, ast.Dict):
            item.values = [prompts.get(v.id, v) if isinstance(v, ast.Name) else v for v in item.values]
    defaults = ast.literal_eval(node)
    # Comparing canonical text also rejects duplicate JSON keys carrying hidden values.
    expected = json.dumps(defaults, ensure_ascii=False, indent=2).encode("utf-8")
    if (files["config.example.json"].replace(b"\r\n", b"\n").strip() != expected
            or any(group.get("api_key") for group in defaults.values())
            or defaults["knowledge"]["company"] or defaults["knowledge"]["folders"]
            or defaults["mcp"]["servers"]):
        raise ValueError("config.example.json must contain only the public, empty-credential defaults")


def _collect(root: Path) -> dict[str, bytes]:
    if root.is_symlink():
        raise ValueError("Refusing symlink at source root")
    files = {}
    for name in sorted(REQUIRED | OPTIONAL):
        path = root
        for part in Path(name).parts:
            path /= part
            if path.is_symlink():
                raise ValueError(f"Refusing symlink in {name}")
        try:
            info = path.stat()
        except FileNotFoundError:
            if name in OPTIONAL:
                continue
            raise FileNotFoundError(f"Missing required source file: {name}") from None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Expected a regular source file with one link: {name}")
        data = path.read_bytes()
        # JSON and JavaScript allow escaped slashes in paths and URLs.
        scan = data.replace(rb"\/", b"/")
        if LOCAL_PATH.search(scan) or CREDENTIAL.search(scan):
            raise ValueError(f"Possible private path or credential in {name}")
        files[name] = data
    _check_example(files)
    return files


def _check_output(output: Path) -> None:
    # A redirected staging directory must not send the ZIP to an unintended destination.
    for path in reversed(output.absolute().parents):
        if not path.is_symlink():
            continue
        if sys.platform == "darwin" and path in (Path("/tmp"), Path("/var")):
            if path.resolve() == Path("/private") / path.name:
                continue
        raise ValueError("Refusing symlink in output directory")


def export_source(version: str, output: Path, *, root: Path = ROOT) -> int:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Expected version X.Y.Z")
    _check_output(output)
    files = _collect(root)
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, mode="x") as archive:
        for name, data in files.items():
            # ZipInfo defaults to a fixed timestamp. No host permissions, comments or extra fields.
            entry = zipfile.ZipInfo(f"offercoming-{version}/{name}")
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return len(files)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        count = export_source(args.version, args.output)
    except (OSError, ValueError, SyntaxError, KeyError) as exc:
        parser.error(str(exc))
    print(f"Exported {count} files to {args.output.name}")


if __name__ == "__main__":
    main()
