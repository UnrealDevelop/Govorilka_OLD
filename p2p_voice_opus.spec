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
]
hiddenimports += collect_submodules("sounddevice")

a = Analysis(
    ["p2p_voice_opus.py"],
    binaries=binaries,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "matplotlib"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="p2p_voice_opus",
    console=True,
    upx=False,
)