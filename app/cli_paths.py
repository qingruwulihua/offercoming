"""Resolve local model tools in both terminal and macOS GUI launch environments."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def _system_bins() -> list[Path]:
    if sys.platform == "darwin":
        return [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    return [Path("/usr/local/bin")]


def _extra_bins(name: str) -> list[Path]:
    if os.name != "posix":
        return []
    home = Path.home()
    bins = [home / ".local/bin"]
    if name == "codex":
        bins.append(home / ".codex/packages/standalone/current/bin")
    bins.extend([home / ".npm-global/bin", home / ".volta/bin", home / ".bun/bin"])
    if sys.platform == "darwin":
        bins.append(home / "Library/pnpm")
    bins.extend(_system_bins())
    if name == "ollama" and sys.platform == "darwin":
        bins.append(Path("/Applications/Ollama.app/Contents/Resources"))
    return bins


def resolve_cli(name: str) -> str | None:
    """Preserve an explicit PATH choice. Never source a user's shell startup scripts."""
    if name not in {"codex", "claude", "ollama"}:
        raise ValueError("不支持的本机模型工具")
    found = shutil.which(name)
    if found:
        # CLI 问答可能使用单独的工作目录，不能将相对 PATH 解析结果交给子进程。
        return os.path.abspath(found)
    directories = _extra_bins(name)
    if not directories:
        return None
    return shutil.which(name, path=os.pathsep.join(map(str, directories)))


def cli_environment(executable: str) -> dict[str, str]:
    """Make sibling interpreters available to npm shims without editing the app or system PATH."""
    env = os.environ.copy()
    if os.name == "posix":
        program = Path(executable)
        inherited = env.get("PATH", os.defpath).split(os.pathsep)
        paths = [str(program.absolute().parent), *inherited, *map(str, _extra_bins(program.name))]
        env["PATH"] = os.pathsep.join(dict.fromkeys(p for p in paths if p))
    return env
