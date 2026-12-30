"""在分析插件的依赖前排除 Qt 虚拟键盘和 PDF 图片插件。"""

from pathlib import Path

from PyInstaller.utils.hooks.qt import add_qt6_dependencies

hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
# Cocoa 自带输入法支持。PDF 使用 PDFium，二维码和截图不走 QtPdf。
binaries = [
    (src, dest) for src, dest in binaries
    if Path(src).name not in {"libqtvirtualkeyboardplugin.dylib", "libqpdf.dylib"}
]
