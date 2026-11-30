# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_data_files, collect_submodules, copy_metadata

# Явно собираем DLL PortAudio и метаданные sounddevice
binaries = collect_dynamic_libs("_sounddevice_data")
binaries += collect_dynamic_libs("sounddevice")
binaries += [("opus.dll", ".")]

# Собираем все данные (включая DLL) из _sounddevice_data
datas = collect_data_files("_sounddevice_data")
datas += copy_metadata("sounddevice")

hiddenimports = [
    "numpy",
    "sounddevice",
    "_sounddevice",
    "_sounddevice_data",
    "npien",
    "opuslib",
    "tkinter",
]
hiddenimports += collect_submodules("sounddevice")

a = Analysis(
    ["p2p_voice_opus_gui.py"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["matplotlib"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="Govorilka",
    console=False,
    upx=False,
)
