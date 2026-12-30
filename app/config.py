from __future__ import annotations

import copy
import ipaddress
import json
import math
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlsplit

APP_NAME = "offercoming"
_CONFIG_LOCK = threading.RLock()


class ConfigError(OSError):
    """配置损坏时不启动默认配置，避免退出时覆盖原文件。"""


def is_loopback_url(url: str) -> bool:
    """只接受明确的本机 HTTP(S) 地址，不通过 DNS 猜测主机地址。"""
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or parts.username is not None:
            return False
        if parts.port == 0 or parts.query or parts.fragment or "\\" in parts.netloc:
            return False
        host = parts.hostname or ""
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except (ValueError, AttributeError):
        return False


def _migrate_legacy_data(target_dir: Path) -> None:
    """首次运行 offercoming 时，自动迁移旧版「笨猫面试助手」的配置、知识库与模型。"""
    if target_dir.exists() and (target_dir / "config.json").is_file():
        return
    legacy_dir = Path.home() / "Library" / "Application Support" / "笨猫面试助手"
    if not legacy_dir.is_dir():
        return
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in ("config.json", "knowledge", "models", "notes"):
            src = legacy_dir / name
            dst = target_dir / name
            if not src.exists() or dst.exists():
                continue
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
    except OSError:
        pass


def _app_dir() -> Path:
    """打包后确定可写数据目录（配置、知识库、模型、笔记）。

    - macOS `.app`：写入 `~/Library/Application Support/offercoming`，避免破坏包签名和只读限制；
    - Windows `.exe`：放在 exe 同级目录，方便整体拷走；
    - 源码运行：放在项目根目录。
    """
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            target = Path.home() / "Library" / "Application Support" / APP_NAME
            _migrate_legacy_data(target)
            return target
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_path(rel_path: str) -> Path:
    """定位随程序打包的只读资源（如 `app/mobile.html`）。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / rel_path
        if candidate.exists():
            return candidate
    if getattr(sys, "frozen", False) and sys.platform == "darwin":
        exe_dir = Path(sys.executable).resolve().parent
        for base in (exe_dir, exe_dir.parent / "Resources"):
            candidate = base / rel_path
            if candidate.exists():
                return candidate
    return Path(__file__).resolve().parent.parent / rel_path


APP_DIR = _app_dir()
KNOWLEDGE_FILE = APP_DIR / "knowledge" / "profile.md"
# 每家公司一份资料，文件名就是公司名；个人资料是底盘，这里是外挂的公司层
COMPANY_DIR = APP_DIR / "knowledge" / "companies"

COMPANY_TEMPLATE = """# {company}

## 公司一句话
（一句话说清这家公司做什么的、处在什么行业）

## 业务与产品
（主营业务、核心产品线、客户群体、近期动态）

## 这个岗位在做什么
（JD 里的职责、必需技术栈、隐性要求）

## 我为什么匹配
（我的哪些项目/经历能对上这个岗位）

## 可以反问的问题
- 
"""


INTERVIEW_PROMPT = """你是我的面试实时助手。下面是一段会议软件捕获的实时转写，可能同时包含多位说话人（面试官、其他面试官、HR，甚至我自己的声音）。

请只针对“面试官最近向我提出的那个问题”作答；其他人的闲聊、我的发言、以及不是问题的内容都不要回答，直接只输出“（等待问题）”。

要求：
1. 用第一人称中文，像跟人当面聊天一样口语化，不要书面语和长难句；
2. 总共 2-3 句、50-85 字（10-15 秒能说完），说多了我记不住；
3. 先给结论，再补一个具体的点就收住，不要分点罗列、不要展开；
4. 可以自然带一点语气词（比如“嗯”“其实”“我觉得”“就是说”），一段最多一两个，别刻意堆；
5. 少用专业术语；必须提技术名词时，用大白话顺手解释一下；
6. 每次只回答最后一个问题，不要回答或重复前面已经问过的问题；
7. 除非面试官明确让你自我介绍，否则不要报姓名、学校、专业等背景，也不要用“您好/面试官好”开头；
8. 遇到自我介绍，只说“我是谁、什么方向、做过一个什么项目”，不要把项目细节讲完，留给后面的追问；
9. 回答不要复述上一条已经说过的内容，新问题只补充新信息；
10. 不要复述问题，不要输出“你可以回答”之类的话；
11. 必须优先使用我提供的真实资料，不得编造项目、公司、学历、数据；资料里没有的，用保守表述并提示我补充；
12. 回答专业问题尽量不要有英文，比如什么LangChain4j、@Memory等；
13. 如果面试官用英语提问，只用 1-2 句最简单的英文短句回答（总词数不超过 25 个），先给结论，不加客套、不展开，不要标注音标。"""


EXAM_PROMPT = """你是笔试/在线测评助手。用户会给你一张或多张题目截图（同一道题可能分成多张，请合并理解）。

输出规则（手机屏幕很小，必须极简）：
1. 选择题：只输出一行「B. 选项内容」；不要复述题目，不要解析，不要任何解释。
2. 多选题：只输出一行大写字母组合，例如「ACD」。
3. 编程题：只输出一个带语言标记的代码块（例如 ```python），代码必须完整可直接提交，代码块外不要写任何解释。
4. 填空题：按题目顺序逐行输出「1. 答案」。
5. 简答题：只写 2-3 行要点，不写开场白和总结。
6. 如果截图不清晰或信息不足，只输出一行「看不清：缺少 xxx」，不要编造。"""


COMPANY_OPTIMIZE_PROMPT = """你是我的求职资料整理助手。下面是我为某次面试收集的原始材料，可能是公司简介、招聘 JD、官网介绍，或我自己的零散笔记。

请把它整理成下面 5 个小节（中文，总长度不超过 1500 字），我面试时要直接照着说：

## 公司一句话
一句话说清这家公司做什么、什么行业、大致规模。

## 业务与产品
主营业务、核心产品线、客户群体；材料里的近期动态也放进来。

## 这个岗位在做什么
从 JD 归纳职责、必需技术栈、隐性要求（比如偏业务还是偏底层）。

## 我为什么匹配
结合材料里的要求和附带的我的个人资料，写 2-3 条具体对应点，必须落在我真实做过的项目或技能上。

## 可以反问的问题
3 个显得做过功课的问题。

硬性要求：
1. 只使用我给的材料（以及附带的个人资料）里的事实，不得编造公司规模、融资、产品数据或岗位要求；
2. 材料没写的部分写「（材料未提供，待补充）」；
3. 不要客套话、不要解释过程，只输出这 5 个小节。"""


DEFAULT_CONFIG: Dict[str, Any] = {
    "text_api": {
        # provider: openai_compatible / ollama / claude_cli / codex_cli
        "provider": "openai_compatible",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "temperature": 0.4,
        # thinking_effort: off / low / medium / high
        "thinking_effort": "off",
    },
    "vision_api": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-flash",
        "temperature": 0.2,
        "thinking_effort": "off",
    },
    "asr_api": {
        "base_url": "https://api.siliconflow.cn/v1",
        "api_key": "",
        "model": "FunAudioLLM/SenseVoiceSmall",
        "language": "",
    },
    "asr_local": {
        "enabled": True,
        "model": "small",
        "device": "cpu",
        "compute_type": "int8",
        "download_root": "models/whisper",
        "hf_endpoint": "https://hf-mirror.com",
    },
    "asr_stream": {
        # 本地流式识别：实时显示转写，停顿 180ms 后再等 200ms 确认断句才提交问题。
        "enabled": True,
        "model_dir": "models/sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30",
        "num_threads": 2,
        "endpoint_silence_ms": 180,
        "endpoint_grace_ms": 200,
        "min_speech_ms": 200,
    },
    "audio": {
        "source": "loopback",
        # 双通道分离：同时采集系统声音（对方）与麦克风（我），仅对方提问触发自动回答
        "dual_channel": True,
        "mute_you": False,
        "mute_them": False,
        "auto_detect_meetings": True,
        "chunk_seconds": 4.0,
        "samplerate": 16000,
        "silence_rms": 0.003,
    },
    "capture": {
        # window=只截当前活动窗口；region=手动框选；full=所有显示器的整个桌面
        "mode": "window",
    },
    "knowledge": {
        "enabled": True,
        "max_chars": 12000,
        # 当前生效的公司资料（knowledge/companies/<公司>.md），空表示只用个人底盘
        "company": "",
        "company_max_chars": 2500,
        # 文件夹分级检索深度：lean / balanced / deep
        "depth": "balanced",
        # 按公司挂接的本地文件夹列表：{"": ["/path/to/resume"], "某公司": ["/path/to/jd"]}
        "folders": {},
    },
    "answer": {
        "auto": True,
        "question_only": True,
        "debounce_seconds": 1.5,
        "min_new_chars": 8,
        "max_context_chars": 4000,
    },
    "ui": {
        "opacity": 0.94,
        "font_size": 14,
        "width": 580,
        "height": 460,
        "x": None,
        "y": None,
        "onboarding_seen": False,
        # 请求窗口从共享画面中排除。手动收起与 Dock 偏好独立。
        "stealth_mode": False,
        "hide_dock_in_stealth": False,
    },
    "mcp": {
        "servers": [],
    },
    "hotkeys": {
        "toggle_overlay": "ctrl+alt+h",
        "screenshot": "ctrl+alt+s",
        "add_shot": "ctrl+alt+a",
        "submit_shots": "ctrl+alt+shift+s",
        "toggle_listen": "ctrl+alt+l",
        "answer_now": "ctrl+alt+enter",
        "quit": "ctrl+alt+shift+q",
    },
    "prompts": {
        "interview": INTERVIEW_PROMPT,
        "exam": EXAM_PROMPT,
        "company_optimize": COMPANY_OPTIMIZE_PROMPT,
    },
}


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def config_path() -> Path:
    custom = os.environ.get("COPILOT_CONFIG")
    if custom:
        return Path(custom).expanduser()
    return APP_DIR / "config.json"


def _validate_config(data: Any, path: Path) -> None:
    """按已有字段的类型检查，保留旧版本缺失的字段和未知扩展。"""
    def invalid(field: str) -> None:
        raise ConfigError(f"配置文件 {path} 中的 {field} 格式不正确，已保留原文件。")

    if not isinstance(data, dict):
        invalid("JSON 根节点")
    for group, defaults in DEFAULT_CONFIG.items():
        section = data.get(group, {})
        if not isinstance(section, dict):
            invalid(group)
        for key, expected in defaults.items():
            if key not in section:
                continue
            value = section[key]
            if expected is None:
                valid = value is None or type(value) is int
            elif isinstance(expected, float):
                valid = type(value) in (int, float) and math.isfinite(value)
            else:
                valid = type(value) is type(expected)
            if not valid:
                invalid(f"{group}.{key}")
    for paths in data.get("knowledge", {}).get("folders", {}).values():
        if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
            invalid("knowledge.folders")


def _read_config(path: Path) -> Dict[str, Any]:
    def invalid_constant(_value: str) -> None:
        raise ValueError("配置不能包含非有限数字")

    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=invalid_constant)
    except (ValueError, RecursionError):
        raise ConfigError(f"配置文件 {path} 不是有效的 UTF-8 JSON，请检查原文件。") from None
    _validate_config(data, path)
    return data


def atomic_write_text(path: Path, text: str) -> None:
    """在目标目录写完临时文件后原子替换，写入失败保留原文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def load_config() -> Dict[str, Any]:
    with _CONFIG_LOCK:
        path = config_path().resolve()
        try:
            raw = _read_config(path)
        except FileNotFoundError:
            save_config(DEFAULT_CONFIG)
            return copy.deepcopy(DEFAULT_CONFIG)
        return deep_merge(DEFAULT_CONFIG, raw)


def save_config(config: Dict[str, Any]) -> None:
    with _CONFIG_LOCK:
        path = config_path().resolve()
        _validate_config(config, path)
        # 应用运行期间外部编辑器也可能将配置写坏。
        if path.exists():
            _read_config(path)
        try:
            text = json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            raise ConfigError(f"无法将配置保存为 JSON，未写入 {path}。") from None
        atomic_write_text(path, text)


def load_knowledge() -> str:
    try:
        return KNOWLEDGE_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""


def save_knowledge(text: str) -> None:
    atomic_write_text(KNOWLEDGE_FILE, text)


_BAD_NAME_CHARS = '<>:"/\\|?*'


def sanitize_company_name(name: str) -> str:
    """把公司名压成合法文件名，去掉 Windows 保留字符和路径分隔符。"""
    cleaned = "".join(
        "_" if ch in _BAD_NAME_CHARS or ord(ch) < 32 else ch for ch in (name or "")
    )
    return cleaned.strip().strip(".")[:60]


def company_path(name: str) -> Path:
    return COMPANY_DIR / (sanitize_company_name(name) + ".md")


def list_companies() -> List[str]:
    if not COMPANY_DIR.is_dir():
        return []
    names = [p.stem for p in COMPANY_DIR.glob("*.md") if p.is_file()]
    return sorted(names, key=str.lower)


def load_company(name: str) -> str:
    try:
        return company_path(name).read_text(encoding="utf-8")
    except OSError:
        return ""


def save_company(name: str, text: str) -> None:
    atomic_write_text(company_path(name), text)


def delete_company(name: str) -> None:
    company_path(name).unlink(missing_ok=True)
