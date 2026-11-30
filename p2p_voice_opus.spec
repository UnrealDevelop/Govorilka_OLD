# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

binaries = collect_dynamic_libs("sounddevice")
binaries += [("opus.dll", ".")]

hiddenimports = [
    "numpy",
    "sounddevice",
    "_sounddevice",
    "_sounddevice_data",
    "npien",
    "opuslib",
    "tkinter",  # Добавлено для GUI
]
hiddenimports += collect_submodules("sounddevice")

a = Analysis(
    ["p2p_voice_opus_gui.py"],  # <-- ИЗМЕНЕНО: имя нового скрипта
    binaries=binaries,
    hiddenimports=hiddenimports,
    excludes=["matplotlib"], # Убрали tkinter из исключений
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="p2p_voice_opus_gui",
    console=False,  # <-- ИЗМЕНЕНО: отключаем черное окно консоли
    upx=False,
)
