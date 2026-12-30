"""应用未加载 Qt 翻译器，只保留中英文的标准界面翻译。"""

from pathlib import Path

from PyInstaller.utils.hooks.qt import add_qt6_dependencies

hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
datas = [
    (src, dest) for src, dest in datas
    if not src.endswith(".qm") or Path(src).stem.startswith(("qt_zh", "qt_en", "qtbase_zh", "qtbase_en"))
]
