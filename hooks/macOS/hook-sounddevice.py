"""macOS 的 sounddevice wheel 同时附带 Windows DLL，只收集本机库。"""

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

binaries = collect_dynamic_libs("_sounddevice_data", search_patterns=["libportaudio*.dylib"])
datas = collect_data_files("_sounddevice_data", includes=["portaudio-binaries/README.md"])
