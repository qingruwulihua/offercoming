"""Discover Codex CLI model choices without starting an inference or login."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from .cli_paths import cli_environment, resolve_cli

# exec accepts arbitrary strings. Only offer modes advertised by the CLI.
CODEX_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")


def valid_model_id(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+-]{0,255}", value))


def _visible_models(raw: bytes) -> list[dict]:
    try:
        catalog = json.loads(raw)
    except (ValueError, RecursionError):
        return []
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        return []

    choices = {}
    for item in catalog["models"]:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        # API availability is independent of access via a ChatGPT subscription.
        if item.get("supported_in_cli") is False:
            continue
        slug = item.get("slug")
        if not valid_model_id(slug):
            continue
        if slug in choices:
            continue
        name = item.get("display_name")
        priority = item.get("priority")
        levels = item.get("supported_reasoning_levels")
        efforts = []
        if isinstance(levels, list):
            for level in levels:
                effort = level.get("effort") if isinstance(level, dict) else None
                if effort in CODEX_EFFORTS and effort not in efforts:
                    efforts.append(effort)
        default_effort = item.get("default_reasoning_level")
        # Priority is a display order, not evidence of the user's configured default.
        choices[slug] = (
            priority if type(priority) is int else float("inf"),
            {
                "id": slug,
                "name": name.strip()
                if isinstance(name, str) and name.strip() and name.isprintable()
                else slug,
                "default": item.get("is_default", item.get("default")) is True,
                "efforts": efforts,
                "default_effort": default_effort if default_effort in efforts else "",
            },
        )
    return [model for _, model in sorted(choices.values(), key=lambda pair: pair[0])]


def _cached_models(env: dict[str, str]) -> list[dict]:
    try:
        home = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else Path.home() / ".codex"
        cache = home / "models_cache.json"
        if cache.is_file():
            return _visible_models(cache.read_bytes())
    except (OSError, RuntimeError):
        pass
    return []


def discover_codex_models(*, timeout: float = 6.0) -> dict:
    """Query the active CLI profile, sharing one timeout budget across commands."""
    exe = resolve_cli("codex")
    if not exe:
        return {"models": [], "source": "none", "message": "未找到本机 Codex CLI。"}
    env = cli_environment(exe)
    deadline = time.monotonic() + timeout
    command = [exe, "debug", "models"]

    def query(args: list[str], seconds: float) -> tuple[list[dict], str]:
        if seconds <= 0:
            return [], "读取模型列表超时"
        try:
            result = subprocess.run(
                args,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=seconds,
            )
        except subprocess.TimeoutExpired:
            return [], "读取模型列表超时"
        except OSError:
            return [], "无法启动 Codex CLI"
        if result.returncode:
            return [], "Codex CLI 读取模型列表失败"
        models = _visible_models(result.stdout)
        return models, "" if models else "Codex CLI 未返回可选模型"

    # Leave a short window for the offline catalog even if refresh times out.
    models, reason = query(command, timeout - min(1.0, timeout / 5))
    if models:
        return {
            "models": models,
            "source": "cli",
            "message": f"Codex CLI 列出 {len(models)} 个模型，可测试连接确认使用权限。",
        }
    models = _cached_models(env)
    if models:
        return {"models": models, "source": "cache", "message": f"{reason}，以下候选来自缓存，可能已过期。"}
    models, _ = query([*command, "--bundled"], min(2.0, deadline - time.monotonic()))
    if models:
        return {
            "models": models,
            "source": "bundled",
            "message": f"{reason}，以下候选来自内置目录，未验证使用权限。",
        }
    return {"models": [], "source": "none", "message": f"{reason}，可留空使用 CLI 默认模型或手动填写。"}
