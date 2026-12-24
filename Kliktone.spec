# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller recipe for the Kliktone Windows executable.

Build from the repo root (needs uv and third_party/exiftool):

    uv run pyinstaller --noconfirm Kliktone.spec

Output is dist/Kliktone/Kliktone.exe (onedir). The vendored ExifTool
distribution is bundled into _internal/third_party/exiftool via `datas`;
kliktone/runtime.py puts that directory on PATH at startup, so the built
app finds exiftool without anything being installed on the target machine.
"""

from PyInstaller.utils.hooks import collect_all

# pillow_heif ships a native extension (with libheif bundled); collect the
# whole package so the frozen build can read AND write HEIC.
_heif_datas, _heif_binaries, _heif_hiddenimports = collect_all("pillow_heif")

a = Analysis(
    ["launcher.py"],
    pathex=[],
    binaries=_heif_binaries,
    datas=[
        ("third_party/exiftool", "third_party/exiftool"),
        # Vendored Tabler glyphs are package data, not modules; bundle them so
        # the frozen build can load icons through kliktone.icons.
        ("kliktone/icons", "kliktone/icons"),
    ] + _heif_datas,
    hiddenimports=_heif_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Kliktone",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # windowed app: no console window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Kliktone",
)
