"""构建 offercoming。用 --share 排除个人数据，OFFERCOMING_BUILD_ROOT 可指定独立构建目录。"""

from __future__ import annotations

import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from app.config import DEFAULT_CONFIG
from app.platform_mac import SOURCE_HELPER

ROOT = Path(__file__).resolve().parent
NAME = "offercoming"
APP_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / NAME
BUNDLE_ID = "com.benmao.offercoming"
APP_VERSION = "1.2.0"
OUTPUT = Path(os.environ.get("OFFERCOMING_BUILD_ROOT") or ROOT).expanduser().resolve()


def _build_options() -> list[str]:
    return [
        "--distpath",
        str(OUTPUT / "dist"),
        "--workpath",
        str(OUTPUT / "build"),
        "--specpath",
        str(OUTPUT / "build" / "spec"),
        "--additional-hooks-dir",
        str(ROOT / "hooks"),
        "--add-data",
        f"{ROOT / 'app' / 'mobile.html'}{os.pathsep}app",
        "--add-data",
        f"{ROOT / 'app' / 'web_ui' / 'index.html'}{os.pathsep}app/web_ui",
        "--hidden-import",
        "pypdf",
        "--collect-all",
        "pypdfium2_raw",
        "--collect-all",
        "pypdfium2",
        "--collect-data",
        "jsonschema_specifications",
    ]


def _ensure_mac_helper() -> Path:
    src = ROOT / "native" / "mac_helper.swift"
    out = OUTPUT / "native" / "bin" / SOURCE_HELPER
    need_build = not out.is_file() or (src.is_file() and src.stat().st_mtime > out.stat().st_mtime)
    if need_build:
        out.parent.mkdir(parents=True, exist_ok=True)
        arch = "arm64" if platform.machine() == "arm64" else "x86_64"
        cmd = [
            "swiftc",
            "-O",
            "-swift-version",
            "5",
            "-target",
            f"{arch}-apple-macosx13.0",
            "-framework",
            "AppKit",
            "-framework",
            "AVFoundation",
            "-framework",
            "Carbon",
            "-framework",
            "CoreAudio",
            "-framework",
            "CoreGraphics",
            "-framework",
            "CoreMedia",
            "-framework",
            "ScreenCaptureKit",
            str(src),
            "-o",
            str(out),
        ]
        print("编译 macOS 原生辅助程序 mac_helper…")
        res = subprocess.run(cmd, cwd=ROOT)
        if res.returncode != 0:
            raise SystemExit("swiftc 编译 mac_helper 失败")
    return out


def _ensure_mac_icon() -> Path:
    icon = ROOT / "resources" / "AppIcon.icns"
    if not icon.is_file():
        script = ROOT / "native" / "make_icon.py"
        if script.is_file():
            print("生成 macOS 应用图标 AppIcon.icns…")
            res = subprocess.run([sys.executable, str(script)], cwd=ROOT)
            if res.returncode != 0:
                print("图标生成失败，将继续无图标打包")
    return icon


def _mac_minimum_version(app_bundle: Path) -> str:
    """读取实际链接文件的部署版本，覆盖 Qt 框架、Python 绑定、插件和辅助程序。"""
    from macholib.MachO import MachO
    from macholib.mach_o import LC_BUILD_VERSION, LC_VERSION_MIN_MACOSX

    target_cpu = 0x0100000C if platform.machine() == "arm64" else 0x01000007
    minimum = 13 << 16
    source = "mac_helper"
    for path in (app_bundle / "Contents").rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as handle:
            magic = handle.read(4)
        if magic not in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            continue
        for header in MachO(str(path)).headers:
            if header.header.cputype != target_cpu:
                continue
            for command, info, _ in header.commands:
                if command.cmd == LC_BUILD_VERSION:
                    value = info.minos
                elif command.cmd == LC_VERSION_MIN_MACOSX:
                    value = info.version
                else:
                    continue
                if value > minimum:
                    minimum, source = value, path.name
    version = f"{minimum >> 16}.{(minimum >> 8) & 255}"
    if minimum & 255:
        version += f".{minimum & 255}"
    print(f"macOS 最低部署版本 {version}，依据 {source}")
    return version


def _patch_info_plist(app_bundle: Path) -> None:
    plist_path = app_bundle / "Contents" / "Info.plist"
    if not plist_path.is_file():
        raise SystemExit("应用缺少 Info.plist，停止打包")
    with plist_path.open("rb") as fh:
        plist = plistlib.load(fh)

    plist.update(
        {
            "CFBundleName": NAME,
            "CFBundleDisplayName": NAME,
            "CFBundleIdentifier": BUNDLE_ID,
            "CFBundleShortVersionString": APP_VERSION,
            "CFBundleVersion": APP_VERSION,
            "LSMinimumSystemVersion": _mac_minimum_version(app_bundle),
            "NSHighResolutionCapable": True,
            "NSSupportsAutomaticGraphicsSwitching": True,
            "NSMicrophoneUsageDescription": "用于练习模式和双通道监听时采集麦克风声音并进行语音识别。",
            "NSScreenCaptureUsageDescription": "用于截图识题以及通过 ScreenCaptureKit 免驱动捕获会议软件的系统声音。",
            "NSLocalNetworkUsageDescription": "用于在局域网内启动临时页面，方便手机扫码查看实时转写与回答。",
        }
    )

    with plist_path.open("wb") as fh:
        plistlib.dump(plist, fh)


def _sign_mac_app(app_bundle: Path) -> None:
    helper_candidates = [
        app_bundle / "Contents" / "MacOS" / "mac_helper",
        app_bundle / "Contents" / "Resources" / "mac_helper",
        app_bundle / "Contents" / "Frameworks" / "mac_helper",
    ]
    for helper in helper_candidates:
        if helper.is_file():
            helper.chmod(helper.stat().st_mode | 0o755)
            subprocess.run(
                ["codesign", "--force", "--sign", "-", str(helper)],
                check=False,
            )
    print("正在对 .app 执行 ad-hoc 代码签名…")
    res = subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", str(app_bundle)],
        check=False,
    )
    if res.returncode != 0:
        raise SystemExit("macOS 应用签名失败")
    verify = subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", str(app_bundle)],
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode == 0:
        print("代码签名校验通过。")
    else:
        raise SystemExit(f"签名校验失败：{verify.stderr.strip()}")


def _make_dmg(app_bundle: Path, share: bool) -> Path:
    arch = "arm64" if platform.machine() == "arm64" else "x86_64"
    suffix = "-share" if share else ""
    dmg_path = OUTPUT / "dist" / f"{NAME}-macOS-{arch}{suffix}.dmg"
    staging = OUTPUT / "build" / "dmg_staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    shutil.copytree(app_bundle, staging / app_bundle.name, symlinks=True)
    (staging / "Applications").symlink_to("/Applications")

    if dmg_path.exists():
        dmg_path.unlink()

    print(f"正在生成安装镜像：{dmg_path.name}…")
    res = subprocess.run(
        [
            "hdiutil",
            "create",
            "-volname",
            NAME,
            "-srcfolder",
            str(staging),
            "-ov",
            "-format",
            "UDZO",
            str(dmg_path),
        ],
        cwd=ROOT,
        check=False,
    )
    shutil.rmtree(staging, ignore_errors=True)
    if res.returncode != 0:
        raise SystemExit("hdiutil 生成 dmg 失败")
    return dmg_path


def _mac_build_options() -> list[str]:
    return [
        *_build_options(),
        "--additional-hooks-dir",
        str(ROOT / "hooks" / "macOS"),
        "--windowed",
        "--name",
        NAME,
        "--osx-bundle-identifier",
        BUNDLE_ID,
        "--hidden-import",
        "WebKit",
        "--hidden-import",
        "Vision",
        "--hidden-import",
        "Quartz",
        "--hidden-import",
        "AppKit",
        "--hidden-import",
        "Foundation",
        "--hidden-import",
        "faster_whisper",
        # LocalWhisperASR 只读本地模型，传入 PCM 数组，vad_filter=False。
        # 断句由 WebRTC 处理，无需 Silero 模型、Python ONNX Runtime 或 Xet 下载器。
        "--exclude-module",
        "onnxruntime",
        "--exclude-module",
        "hf_xet",
        "--collect-submodules",
        "tokenizers",
        # 通过 Python 扩展的 Mach-O 依赖收集 Sherpa 自带的 libonnxruntime，
        # 避免把仅供 C/C++ 调用的其他 SDK 库也打进来。
        "--hidden-import",
        "sherpa_onnx",
        "--hidden-import",
        "sounddevice",
        "--hidden-import",
        "mss",
        "--hidden-import",
        "qrcode",
        "--hidden-import",
        "_cffi_backend",
        # 截图、二维码和 PDF 渲染只用 PNG/JPEG，不需要 AVIF 解码器。
        "--exclude-module",
        "PIL.AvifImagePlugin",
        # 保留 QtGui 及本地转写实际链接的框架，避免签名前按名称误删依赖。
        "--exclude-module",
        "keyboard",
        "--exclude-module",
        "soundcard",
        "--exclude-module",
        "PySide6.QtWebEngine",
        "--exclude-module",
        "PySide6.QtWebEngineCore",
        "--exclude-module",
        "PySide6.QtWebEngineWidgets",
        "--exclude-module",
        "PySide6.QtPdf",
        "--exclude-module",
        "PySide6.QtPdfWidgets",
        "--exclude-module",
        "PySide6.QtQml",
        "--exclude-module",
        "PySide6.QtQuick",
        "--exclude-module",
        "PySide6.QtNetwork",
        "--exclude-module",
        "PySide6.QtOpenGL",
        "--exclude-module",
        "PySide6.QtSvg",
        "--exclude-module",
        "PySide6.Qt3DCore",
        "--exclude-module",
        "PySide6.QtMultimedia",
        "--exclude-module",
        "tkinter",
    ]


def _share_sysconfig_dir() -> Path:
    """仅向 PyInstaller 提供去掉本机 Python 安装前缀的构建配置副本。"""
    import importlib.util
    import sysconfig

    name = sysconfig._get_sysconfigdata_name()
    spec = importlib.util.find_spec(name)
    if not spec or not spec.origin or not spec.origin.endswith(".py"):
        raise SystemExit("未找到 Python 构建配置源码，无法生成分享版")
    source = Path(spec.origin).read_text(encoding="utf-8")
    source = source.replace(sys.base_prefix, "/usr/local")
    if str(Path.home()) + "/" in source:
        raise SystemExit("Python 构建配置仍包含本机用户目录，停止生成分享版")
    folder = OUTPUT / "build" / "share-stdlib"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.py").write_text(source, encoding="utf-8")
    return folder


def _build_mac(share: bool, make_dmg: bool) -> int:
    helper = _ensure_mac_helper()
    icon = _ensure_mac_icon()
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        *_mac_build_options(),
    ]
    if share:
        cmd.extend(["--paths", str(_share_sysconfig_dir())])
    if icon.is_file():
        cmd.extend(["--icon", str(icon)])
    cmd.append("main.py")

    env = dict(os.environ, PYINSTALLER_CONFIG_DIR=str(OUTPUT / "build" / "pyinstaller-cache"))
    result = subprocess.run(cmd, cwd=ROOT, env=env)
    if result.returncode != 0:
        print("PyInstaller 打包失败")
        return result.returncode

    app_bundle = OUTPUT / "dist" / f"{NAME}.app"
    if not app_bundle.is_dir():
        print(f"未找到打包产物：{app_bundle}")
        return 1

    # 确保 mac_helper 在 Contents/MacOS/ 下便于查找
    macos_dir = app_bundle / "Contents" / "MacOS"
    helper_in_macos = macos_dir / "mac_helper"
    if not helper_in_macos.is_file():
        shutil.copy2(helper, helper_in_macos)
    helper_in_macos.chmod(helper_in_macos.stat().st_mode | 0o755)

    _patch_info_plist(app_bundle)
    _sign_mac_app(app_bundle)

    dmg_path = _make_dmg(app_bundle, share=share) if make_dmg else None

    print()
    print(f"已生成 macOS 应用：{app_bundle}")
    if dmg_path is not None:
        print(f"已生成安装镜像：{dmg_path}")
    print(f"用户数据目录（配置 / 知识库 / 模型 / 笔记）：{APP_SUPPORT_DIR}")
    if share:
        print("分享版：未包含任何个人配置、知识库和模型；对方打开后点「一键初始化」即可。")
    else:
        print("应用使用本机临时签名，未做 Apple 公证。")
    return 0


def _build_windows(share: bool) -> int:
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        *_build_options(),
        "--windowed",
        "--name",
        NAME,
        "--collect-all",
        "faster_whisper",
        "--collect-all",
        "ctranslate2",
        "--collect-all",
        "tokenizers",
        "--collect-all",
        "av",
        "--collect-all",
        "sherpa_onnx",
        "--hidden-import",
        "soundcard",
        "--hidden-import",
        "soundcard.mediafoundation",
        "--hidden-import",
        "mss",
        "--hidden-import",
        "qrcode",
        "--hidden-import",
        "_cffi_backend",
        "main.py",
    ]
    env = dict(os.environ, PYINSTALLER_CONFIG_DIR=str(OUTPUT / "build" / "pyinstaller-cache"))
    result = subprocess.run(cmd, cwd=ROOT, env=env)
    if result.returncode != 0:
        print("PyInstaller 打包失败")
        return result.returncode

    dist = OUTPUT / "dist" / NAME
    if share:
        payload = json.loads(json.dumps(DEFAULT_CONFIG))
        payload["text_api"]["api_key"] = ""
        payload["vision_api"]["api_key"] = ""
        (dist / "config.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    else:
        config = ROOT / "config.json"
        if config.is_file():
            shutil.copy2(config, dist / "config.json")

        knowledge = ROOT / "knowledge"
        if knowledge.is_dir():
            shutil.copytree(knowledge, dist / "knowledge", dirs_exist_ok=True)

        models = ROOT / "models"
        if models.is_dir():
            shutil.copytree(
                models,
                dist / "models",
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("_dl"),
            )

    print()
    print(f"已生成：{dist / (NAME + '.exe')}")
    if share:
        print("分享版：Key 已清空，未包含知识库和语音模型；对方启动后点「一键初始化」即可。")
    else:
        print("配置文件、知识库和本地语音模型已放在同一目录，可直接拷走使用。")
    return 0


def main() -> int:
    if "--helper-only" in sys.argv[1:] and sys.platform == "darwin":
        print(_ensure_mac_helper())
        return 0
    share = "--share" in sys.argv[1:]
    make_dmg = "--dmg" in sys.argv[1:]
    if sys.platform == "darwin":
        return _build_mac(share=share, make_dmg=make_dmg)
    return _build_windows(share=share)


if __name__ == "__main__":
    raise SystemExit(main())
