# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import (
    collect_dynamic_libs, collect_data_files, collect_submodules, copy_metadata,
)

# ---------- DLL и данные sounddevice ----------
binaries = collect_dynamic_libs("_sounddevice_data")
binaries += collect_dynamic_libs("sounddevice")
binaries += [("opus.dll", ".")]

datas = collect_data_files("_sounddevice_data")
datas += copy_metadata("sounddevice")

# ---------- скрытые импорты ----------
hiddenimports = [
    "numpy",
    "sounddevice",
    "_sounddevice",
    "_sounddevice_data",
    "opuslib",
    "tkinter",
]
hiddenimports += collect_submodules("sounddevice")

# ---------- Warpgate и его стек ----------
# 1) Модули подтягиваются динамически — собираем все подмодули.
# 2) aionetiface читает при импорте файлы данных (servers.json и др.)
#    — collect_data_files кладёт их в бандл.
# 3) Warpgate сканирует папку warpgate/traversal/plugins как обычную
#    директорию с файлами, поэтому ей нужны физические .py-файлы:
#    include_py_files=True копирует их в бандл с сохранением путей.
for pkg in ("warpgate", "aionetiface", "sidewire", "namebump"):
    try:
        hiddenimports += collect_submodules(pkg)
        datas += copy_metadata(pkg)
        datas += collect_data_files(pkg)
        datas += collect_data_files(pkg, include_py_files=True)
    except Exception as e:
        print(f"WARNING: пакет {pkg} не найден: {e}")

# ---------- анализ и сборка ----------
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
