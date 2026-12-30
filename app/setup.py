"""新用户初始化：下载本地语音模型 + 检测运行环境。

写操作只发生在 models/ 下各自的目标目录，不会改动 config.json，
也不会删除或覆盖任何已有的模型文件。
"""

from __future__ import annotations

import copy
import importlib.util
import re
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from . import platform_mac
from .asr_local import find_local_model
from .cli_paths import resolve_cli
from .streaming_asr import stream_model_paths
from .config import APP_DIR, config_path, is_loopback_url, load_config

# 优先国内镜像；失败再回落官方源
MIRRORS = ("https://hf-mirror.com", "https://huggingface.co")


@dataclass(frozen=True)
class PackageFile:
    name: str
    size: int


@dataclass(frozen=True)
class Package:
    key: str
    label: str
    repo: str
    folder: str
    files: Sequence[PackageFile]

    @property
    def local_dir(self) -> Path:
        return APP_DIR / "models" / self.folder

    @property
    def rel_dir(self) -> str:
        return f"models/{self.folder}"


PACKAGES = (
    Package(
        key="zh",
        label="中文高精度（2025 版，约 160 MB，推荐）",
        repo="csukuangfj/sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30",
        folder="sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30",
        files=(
            PackageFile("tokens.txt", 20628),
            PackageFile("encoder.int8.onnx", 161141793),
            PackageFile("decoder.onnx", 5165083),
            PackageFile("joiner.int8.onnx", 1033416),
        ),
    ),
    Package(
        key="bilingual",
        label="中英双语（2023 版，约 190 MB，英文更好）",
        repo="csukuangfj/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20",
        folder="sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20",
        files=(
            PackageFile("tokens.txt", 56317),
            PackageFile("encoder-epoch-99-avg-1.int8.onnx", 181895032),
            PackageFile("decoder-epoch-99-avg-1.int8.onnx", 13091040),
            PackageFile("joiner-epoch-99-avg-1.int8.onnx", 3228404),
        ),
    ),
)

PACKAGE_BY_KEY = {package.key: package for package in PACKAGES}


# ---------------------------------------------------------------- 环境检测


@dataclass
class CheckResult:
    level: str  # ok / warn / fail
    title: str
    detail: str


LEVEL_MARK = {"ok": "[正常]", "warn": "[提醒]", "fail": "[需处理]"}
LEVEL_TEXT = {
    "ok": "环境检测通过，可以直接用。",
    "warn": "可以运行，但有可优化的地方（下面标了「提醒」）。",
    "fail": "还不能完整使用，请先处理下面标「需处理」的问题。",
}


def _resolve_dir(raw: str) -> Optional[Path]:
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else APP_DIR / path


def _model_missing(model_dir: Optional[Path]) -> List[str]:
    """和 streaming_asr 一样按文件名前缀找模型，兼容不同导出命名。"""
    if model_dir is None or not model_dir.is_dir():
        return ["模型目录不存在"]
    files = stream_model_paths(model_dir)
    return [key if key == "tokens.txt" else f"{key}.onnx"
            for key in ("tokens.txt", "encoder", "decoder", "joiner") if key not in files]


def _valid_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return bool(parsed.scheme in ("http", "https") and parsed.hostname
                    and parsed.port != 0 and parsed.username is None)
    except ValueError:
        return False


def _check_text_api(api: Dict[str, Any]) -> CheckResult:
    provider = str(api.get("provider") or "openai_compatible").strip().lower()
    base = str(api.get("base_url") or "").strip()
    if provider in ("claude_cli", "codex_cli"):
        command = provider.removesuffix("_cli")
        exe = resolve_cli(command)
        if not exe:
            return CheckResult("fail", "文本模型 CLI", f"未找到 {command}，请检查安装位置与执行权限。")
        return CheckResult("ok", "文本模型 CLI", f"已找到 {exe}，登录和订阅状态请通过测试连接确认。")
    if provider == "ollama":
        if base and not is_loopback_url(base):
            return CheckResult("fail", "文本模型地址", "Ollama 只使用本机服务。请将旧地址改为 http://localhost:11434/v1。")
        return CheckResult("ok", "文本模型", "已选择本机 Ollama。服务状态和模型请通过测试连接确认。")
    if provider != "openai_compatible":
        return CheckResult("fail", "文本模型", "未知的模型接入方式，请重新选择。")
    if not _valid_http_url(base):
        return CheckResult("fail", "文本模型地址", "请填写有效的 HTTP 或 HTTPS 地址。")
    if not str(api.get("api_key") or "").strip():
        return CheckResult("fail", "文本模型 Key", "请在模型设置中填写 API Key 并保存。")
    if not str(api.get("model") or "").strip():
        return CheckResult("fail", "文本模型", "请填写模型名称。")
    return CheckResult("ok", "文本模型", "接口、模型名称和 Key 已填写。")


def _installed(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _asr_report(cfg: Dict[str, Any]) -> tuple[str, List[CheckResult]]:
    results = []
    stream = cfg.get("asr_stream") or {}
    if stream.get("enabled", True):
        raw_dir = str(stream.get("model_dir") or "").strip()
        missing = _model_missing(_resolve_dir(raw_dir))
        missing.extend(name for name in ("sherpa_onnx", "webrtcvad") if not _installed(name))
        if not missing:
            return "stream", [CheckResult("ok", "本地流式语音识别", f"已找到所需组件和模型文件 {raw_dir}")]
        results.append(CheckResult("warn", "本地流式语音识别",
                                   f"缺少 {', '.join(missing)}，请检查组件或下载模型。"))
    local = cfg.get("asr_local") or {}
    if local.get("enabled", True):
        model = str(local.get("model") or "small")
        root = str(local.get("download_root") or "models/whisper")
        if not _installed("faster_whisper"):
            results.append(CheckResult("fail", "本地语音识别", "缺少 faster-whisper 组件。"))
        elif find_local_model(model, root) is None:
            results.append(CheckResult("fail", "本地语音识别",
                                       f"未找到完整的本地 Whisper {model} 模型。也可启用并下载流式模型。"))
        else:
            results.append(CheckResult("ok", "本地语音识别", f"已找到 Whisper {model} 文件和组件。"))
    else:
        cloud = cfg.get("asr_api") or {}
        if (_valid_http_url(str(cloud.get("base_url") or "").strip())
                and all(str(cloud.get(k) or "").strip() for k in ("api_key", "model"))):
            results.append(CheckResult("ok", "云端语音识别", "接口已配置，识别时音频会发至该接口。"))
        else:
            results.append(CheckResult("fail", "云端语音识别", "请配置语音接口、模型名称和 Key，或启用本地模型。"))
    if results[-1].level != "ok":
        return "missing", results
    return ("whisper" if local.get("enabled", True) else "cloud"), results


def speech_setup_state(config: Dict[str, Any]) -> str:
    """只读取语音组件和文件状态，不访问设备或服务，不向界面传递路径或凭据。"""
    try:
        state, _ = _asr_report(config)
        return state
    except (OSError, ValueError):
        return "unknown"


def check_environment(config: Optional[Dict[str, Any]] = None) -> List[CheckResult]:
    try:
        cfg = config if isinstance(config, dict) else load_config()
    except OSError as exc:
        return [CheckResult("fail", "配置文件", str(exc))]
    results: List[CheckResult] = []

    path = config_path()
    if path.is_file():
        results.append(CheckResult("ok", "配置文件", f"已找到 {path}"))
    else:
        results.append(
            CheckResult("warn", "配置文件", "还没有 config.json，保存设置时会自动生成")
        )

    results.append(_check_text_api(cfg.get("text_api") or {}))
    vision = cfg.get("vision_api") or {}
    if (_valid_http_url(str(vision.get("base_url") or "").strip())
            and all(str(vision.get(k) or "").strip() for k in ("api_key", "model"))):
        results.append(CheckResult("ok", "视觉模型", "接口已配置，图片支持需实际验证。"))
    else:
        results.append(CheckResult("warn", "视觉模型", "未完整配置，截图识题需要支持图片输入的模型。"))
    _, speech_checks = _asr_report(cfg)
    results.extend(speech_checks)

    source = str((cfg.get("audio") or {}).get("source") or "loopback")
    if platform_mac.IS_MAC:
        helper = platform_mac.find_mac_helper()
        perms = platform_mac.check_permissions() if helper is not None else {}
        screen_ok = bool(perms.get("screen"))
        mic_status = str(perms.get("microphone") or "unknown")
        virtual_name = platform_mac.find_virtual_loopback_name()

        if helper is None:
            results.append(
                CheckResult(
                    "fail",
                    "macOS 原生组件",
                    "缺少 mac_helper（系统回环、活动窗口截图、全局热键依赖此组件），请重新运行 build.py",
                )
            )
        else:
            results.append(CheckResult("ok", "macOS 原生组件", "mac_helper 已就绪（全局热键免辅助功能权限）"))

        if screen_ok:
            results.append(
                CheckResult("ok", "屏幕录制与系统音频权限", "已授权，截图识题与系统声音捕获可用")
            )
        else:
            results.append(
                CheckResult(
                    "fail",
                    "屏幕录制与系统音频权限",
                    "未授权：请到 系统设置 → 隐私与安全性 → 屏幕录制与系统音频录制 勾选「offercoming」并重启应用",
                )
            )

        hotkeys_cfg = cfg.get("hotkeys") or {}
        uses_mouse_hk = any(
            "mouse_" in str(v or "").lower() for v in hotkeys_cfg.values()
        )
        if uses_mouse_hk:
            if perms.get("input_monitoring"):
                results.append(
                    CheckResult("ok", "输入监控权限（鼠标全局热键）", "已授权")
                )
            else:
                results.append(
                    CheckResult(
                        "warn",
                        "输入监控权限（鼠标全局热键）",
                        "当前已配置鼠标快捷键；如在浏览器等其他窗口按下无反应，请到 系统设置 → 隐私与安全性 → 输入监控 勾选「offercoming」",
                    )
                )

        if source == "microphone" or (cfg.get("audio") or {}).get("dual_channel", True):
            mic_level = "fail" if source == "microphone" else "warn"
            inputs = platform_mac.list_audio_inputs()
            if mic_status == "denied" or mic_status == "restricted":
                results.append(
                    CheckResult(
                        mic_level,
                        "音频设备（麦克风）",
                        "麦克风权限被拒绝，请在 系统设置 → 隐私与安全性 → 麦克风 中允许",
                    )
                )
            elif not inputs:
                results.append(CheckResult(mic_level, "音频设备（麦克风）", "没有找到可用的麦克风"))
            elif mic_status != "authorized":
                results.append(CheckResult("warn", "音频设备（麦克风）", "尚未确认麦克风访问权限。"))
            else:
                results.append(
                    CheckResult("ok", "音频设备（麦克风）", str(inputs[0].get("name") or "默认麦克风"))
                )
        if source != "microphone":
            if helper is not None and screen_ok:
                detail = "原生 ScreenCaptureKit 免驱动捕获已就绪"
                if virtual_name:
                    detail += f"（亦检测到虚拟声卡：{virtual_name}）"
                results.append(CheckResult("ok", "音频设备（系统回环）", detail))
            elif virtual_name:
                results.append(
                    CheckResult(
                        "ok",
                        "音频设备（系统回环）",
                        f"已检测到虚拟声卡：{virtual_name}（可作为备用回环源）",
                    )
                )
            else:
                results.append(
                    CheckResult(
                        "warn",
                        "音频设备（系统回环）",
                        "授权上方「屏幕录制与系统音频权限」后即可免驱动捕获系统声音；"
                        "也可安装 BlackHole 2ch 作为备用方案",
                    )
                )
    else:
        try:
            import soundcard as sc

            if source == "microphone" or (cfg.get("audio") or {}).get("dual_channel", True):
                mic = sc.default_microphone()
                if mic is None:
                    results.append(
                        CheckResult("fail" if source == "microphone" else "warn",
                                    "音频设备（麦克风）", "没有找到可用的麦克风")
                    )
                else:
                    results.append(CheckResult("ok", "音频设备（麦克风）", mic.name))
            if source != "microphone":
                speaker = sc.default_speaker()
                loopbacks = [
                    device
                    for device in sc.all_microphones(include_loopback=True)
                    if getattr(device, "isloopback", False)
                ]
                if speaker is None:
                    results.append(
                        CheckResult("fail", "音频设备（系统回环）", "没有找到默认扬声器")
                    )
                elif not loopbacks:
                    results.append(
                        CheckResult(
                            "fail",
                            "音频设备（系统回环）",
                            "没有找到回环设备，无法采集会议声音；可改用麦克风模式",
                        )
                    )
                elif any(device.name == speaker.name for device in loopbacks):
                    results.append(
                        CheckResult(
                            "ok",
                            "音频设备（系统回环）",
                            f"默认扬声器：{speaker.name}",
                        )
                    )
                else:
                    results.append(
                        CheckResult(
                            "warn",
                            "音频设备（系统回环）",
                            f"回环设备有 {len(loopbacks)} 个，但没有和默认扬声器"
                            f"（{speaker.name}）同名的；开始监听可能失败",
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            results.append(CheckResult("fail", "音频设备", f"读取音频设备失败：{exc}"))

    profile = APP_DIR / "knowledge" / "profile.md"
    try:
        knowledge = profile.read_text(encoding="utf-8").strip() if profile.is_file() else ""
    except (OSError, UnicodeError):
        knowledge = ""
    if len(knowledge) > 20:
        results.append(CheckResult("ok", "个人知识库", "已填写"))
    else:
        results.append(
            CheckResult(
                "warn",
                "个人知识库",
                "还没填简历资料，回答会比较通用（不影响使用）",
            )
        )

    return results


def overall_level(results: Sequence[CheckResult]) -> str:
    levels = {item.level for item in results}
    if "fail" in levels:
        return "fail"
    if "warn" in levels:
        return "warn"
    return "ok"


def format_results(results: Sequence[CheckResult]) -> str:
    return "\n".join(
        f"{LEVEL_MARK.get(item.level, '[提醒]')} {item.title}：{item.detail}"
        for item in results
    )


# ---------------------------------------------------------------- 下载模型


class _Cancelled(Exception):
    pass


class DownloadWorker(QThread):
    """后台下载语音模型；只写 models/ 下的目标文件，支持断点续传。"""

    progress = Signal(int, int)  # 已下载字节, 总字节
    message = Signal(str)
    failed = Signal(str)
    finished_ok = Signal(str)  # 已下载模型的相对目录

    def __init__(self, packages: Sequence[Package], parent=None) -> None:
        super().__init__(parent)
        self._packages = list(packages)
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        try:
            total = sum(item.size for pkg in self._packages for item in pkg.files)
            done = 0
            for pkg in self._packages:
                pkg.local_dir.mkdir(parents=True, exist_ok=True)
                for item in pkg.files:
                    dest = pkg.local_dir / item.name
                    if dest.is_file() and dest.stat().st_size == item.size:
                        done += item.size
                        self.progress.emit(done, total)
                        continue
                    self.message.emit(f"正在下载 {item.name}（{item.size / 1048576:.0f} MB）")
                    self._fetch(pkg, item, dest, done, total)
                    done += item.size
                    self.progress.emit(done, total)
            self.finished_ok.emit(self._packages[0].rel_dir)
        except _Cancelled:
            self.failed.emit("已取消下载")
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"下载失败：{exc}")

    def _fetch(self, pkg: Package, item: PackageFile, dest: Path, base: int, total: int) -> None:
        part = dest.with_name(dest.name + ".part")
        last_error: Optional[Exception] = None
        for attempt in range(1, 4):
            if self._cancel:
                raise _Cancelled
            try:
                self._fetch_once(pkg, item, part, base, total)
                size = part.stat().st_size
                if item.size and size != item.size:
                    raise RuntimeError(f"文件大小不对（{size}/{item.size}），可能下载中断")
                part.replace(dest)
                return
            except _Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                self.message.emit(f"{item.name} 第 {attempt} 次失败：{exc}")
                if attempt >= 3:
                    break
                time.sleep(2)
        raise RuntimeError(str(last_error))

    def _fetch_once(
        self, pkg: Package, item: PackageFile, part: Path, base: int, total: int
    ) -> None:
        last_error: Optional[Exception] = None
        for mirror in MIRRORS:
            if self._cancel:
                raise _Cancelled
            # 前一个镜像可能已经成功写入一段，不能复用发出上次请求时的偏移。
            start = part.stat().st_size if part.is_file() else 0
            if item.size and start == item.size:
                return
            if item.size and start > item.size:
                start = 0
            url = f"{mirror}/{pkg.repo}/resolve/main/{item.name}"
            headers = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}
            if start:
                headers["Range"] = f"bytes={start}-"
            try:
                request = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(request, timeout=30) as response:
                    status = int(getattr(response, "status", 200))
                    limit = item.size
                    if status == 206:
                        raw = response.headers.get("Content-Range", "")
                        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", raw.strip(), re.I)
                        if not match:
                            raise RuntimeError("服务器没有提供有效的续传区间")
                        first, last, length = map(int, match.groups())
                        if first != start or not first <= last < length or (item.size and length != item.size):
                            raise RuntimeError("续传区间或文件总长度不匹配")
                        limit = last + 1
                    elif status == 200:
                        # 不支持 Range 的服务器返回完整文件，校验响应后从头写入。
                        start = 0
                    else:
                        raise RuntimeError(f"下载返回了意外的 HTTP 状态码 {status}")
                    declared = response.headers.get("Content-Length")
                    if declared is not None and limit and int(declared) != limit - start:
                        raise RuntimeError("响应长度与模型文件不匹配")
                    mode = "ab" if start else "wb"
                    downloaded = start
                    with part.open(mode) as output:
                        while True:
                            if self._cancel:
                                raise _Cancelled
                            chunk = response.read(262144)
                            if not chunk:
                                break
                            if limit and downloaded + len(chunk) > limit:
                                raise RuntimeError("响应超出预期文件范围")
                            output.write(chunk)
                            downloaded += len(chunk)
                            self.progress.emit(
                                base + min(downloaded, item.size or downloaded), total
                            )
                    if self._cancel:
                        raise _Cancelled
                    if item.size and downloaded != item.size:
                        raise RuntimeError(f"下载中断（{downloaded}/{item.size}）")
                return
            except _Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                self.message.emit(f"{mirror} 下载未完成，尝试其他地址…")
        raise RuntimeError(str(last_error))


# ---------------------------------------------------------------- 初始化窗口


class SetupDialog(QDialog):
    """一键初始化 / 环境检测。"""

    model_ready = Signal(str)

    def __init__(self, config: Dict[str, Any], parent=None) -> None:
        super().__init__(parent)
        self._config = copy.deepcopy(config)
        self._worker: Optional[DownloadWorker] = None
        self.setWindowTitle("新手初始化向导")
        self.setMinimumWidth(640)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        intro = QLabel(
            "第一次使用时可下载本地语音识别包，再选择文本模型接入方式，"
            "最后跑一次环境检测。下载只写入 models/ 下的模型目录，"
            "不会改动你已经能用的配置和已有模型。"
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        row = QHBoxLayout()
        row.addWidget(QLabel("语音识别包"))
        self.package_combo = QComboBox()
        self.package_combo.addItem("中文高精度（2025 版，约 160 MB，推荐）", ["zh"])
        self.package_combo.addItem("中英双语（2023 版，约 190 MB，英文更好）", ["bilingual"])
        self.package_combo.addItem("两个都下载（约 350 MB）", ["zh", "bilingual"])
        row.addWidget(self.package_combo, 1)
        root.addLayout(row)

        buttons = QHBoxLayout()
        self.download_btn = QPushButton("开始下载")
        self.download_btn.clicked.connect(self._start_download)
        self.cancel_btn = QPushButton("取消下载")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_download)
        buttons.addWidget(self.download_btn)
        buttons.addWidget(self.cancel_btn)
        buttons.addStretch(1)
        root.addLayout(buttons)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("等待开始")
        root.addWidget(self.progress)

        self.status = QLabel("下载完成后会自动检测环境")
        self.status.setObjectName("hint")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        root.addWidget(QLabel("环境检测："))
        self.result_view = QPlainTextEdit()
        self.result_view.setReadOnly(True)
        self.result_view.setMinimumHeight(180)
        root.addWidget(self.result_view, 1)

        bottom = QHBoxLayout()
        refresh_btn = QPushButton("重新检测")
        refresh_btn.clicked.connect(self._refresh_checks)
        bottom.addWidget(refresh_btn)
        if platform_mac.IS_MAC:
            perm_btn = QPushButton("授权屏幕与音频权限")
            perm_btn.clicked.connect(self._request_mac_permissions)
            bottom.addWidget(perm_btn)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        bottom.addStretch(1)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

        self._refresh_checks()

    def _request_mac_permissions(self) -> None:
        granted = platform_mac.request_screen_permission()
        if not granted:
            platform_mac.open_screen_settings()
            QMessageBox.information(
                self,
                "授权提示",
                "已在系统设置中打开「屏幕录制与系统音频录制」页面。\n"
                "请勾选「offercoming」，完成后完全退出并重新启动应用生效。",
            )
        self._refresh_checks()

    def _refresh_checks(self) -> None:
        results = check_environment(self._config)
        self.result_view.setPlainText(format_results(results))
        self.status.setText(LEVEL_TEXT.get(overall_level(results), ""))

    def _start_download(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        keys = self.package_combo.currentData() or ["zh"]
        packages = [PACKAGE_BY_KEY[key] for key in keys if key in PACKAGE_BY_KEY]
        if not packages:
            return
        worker = DownloadWorker(packages, self)
        worker.progress.connect(self._on_progress)
        worker.message.connect(self.status.setText)
        worker.failed.connect(self._on_failed)
        worker.finished_ok.connect(self._on_download_done)
        worker.finished.connect(self._on_thread_finished)
        self._worker = worker
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.status.setText("开始下载，约 160 MB，视网络需要几分钟…")
        self.download_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.package_combo.setEnabled(False)
        worker.start()

    def _cancel_download(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self.cancel_btn.setEnabled(False)
            self.status.setText("正在取消…")

    def _on_progress(self, done: int, total: int) -> None:
        if total <= 0:
            return
        self.progress.setValue(int(done * 100 / total))
        self.progress.setFormat(
            f"{done / 1048576:.1f} MB / {total / 1048576:.1f} MB（%p%）"
        )

    def _on_failed(self, message: str) -> None:
        self.status.setText(message)
        self.progress.setFormat("下载未完成")
        QMessageBox.warning(self, "下载未完成", message)

    def _on_download_done(self, rel_dir: str) -> None:
        self._config.setdefault("asr_stream", {})
        self._config["asr_stream"]["model_dir"] = rel_dir
        self.progress.setValue(100)
        self.progress.setFormat("下载完成")
        self.status.setText("模型已就绪，正在检测环境…")
        self.model_ready.emit(rel_dir)
        self._refresh_checks()

    def _on_thread_finished(self) -> None:
        worker = self._worker
        self._worker = None
        self.download_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.package_combo.setEnabled(True)
        if worker is not None:
            worker.deleteLater()

    def _download_in_progress(self) -> bool:
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(
                self, "正在下载", "下载还没结束，先点「取消下载」再关闭窗口。"
            )
            return True
        return False

    def done(self, result: int) -> None:
        # 按钮的 accept()、Esc 对应的 reject() 不一定经过 closeEvent。
        if not self._download_in_progress():
            super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._download_in_progress():
            event.ignore()
            return
        super().closeEvent(event)
