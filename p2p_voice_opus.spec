# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import (
    collect_dynamic_libs, collect_data_files, collect_submodules, copy_metadata,
)

# Явно собираем DLL PortAudio и метаданные sounddevice
binaries = collect_dynamic_libs("_sounddevice_data")
binaries += collect_dynamic_libs("sounddevice")
binaries += [("opus.dll", ".")]

datas = collect_data_files("_sounddevice_data")
datas += copy_metadata("sounddevice")

hiddenimports = [
    "numpy",
    "sounddevice",
    "_sounddevice",
    "_sounddevice_data",
    "opuslib",
    "tkinter",
    # npien удалён — больше не используется
]
hiddenimports += collect_submodules("sounddevice")

# Warpgate и его стек подтягивают плагины/сигналинг динамически,
# поэтому перечисляем их подсохранённые модули явно.
# sidewire — сигналинг поверх MQTT; aionetiface — сетевое ядро.
for pkg in ("warpgate", "aionetiface", "sidewire"):
    try:
        hiddenimports += collect_submodules(pkg)
        datas += copy_metadata(pkg)
    except Exception as e:
        print(f"WARNING: пакет {pkg} не найден: {e}")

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
