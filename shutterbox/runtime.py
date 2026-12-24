"""Process-startup environment fixes (frozen builds, dev checkouts).

exiftool is invoked as a bare command name everywhere it is used
(exporter, rotate), so all that matters is that the directory holding
exiftool is on PATH when the process starts. The ExifTool Windows
distribution is self-contained (exiftool.exe + exiftool_files/ next to
it), so putting that directory on PATH is enough.

Frozen builds ship the distribution inside the app folder (see
Shutterbox.spec); development checkouts fall back to the repo's
third_party/exiftool when exiftool is not already installed on PATH.

The helpers below harden the exiftool subprocess calls themselves for
Windows: no console flash, UTF-8 decoding of exiftool output, and 8.3
short names for read-only arguments (the Windows ExifTool build is ANSI
and mangles names outside the system code page).
"""

from __future__ import annotations

import locale
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Where the ExifTool Windows distribution lives, relative to an app root.
_VENDOR_DIR = Path("third_party") / "exiftool"


def _app_roots() -> list[Path]:
    """Directories that may hold a bundled exiftool distribution."""
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        roots.append(exe_dir)
        # PyInstaller 6 onedir keeps payloads in _internal/ beside the exe.
        roots.append(exe_dir / "_internal")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(Path(meipass))
    else:
        # Development checkout: runtime.py sits in <repo>/shutterbox/.
        roots.append(Path(__file__).resolve().parents[1])
    return roots


def prepare() -> None:
    """Put a bundled exiftool on PATH when none is installed.

    No-op when ``exiftool`` already resolves; safe to call repeatedly.
    """
    if shutil.which("exiftool") is not None:
        return
    # The Windows distribution ships exiftool.exe; anywhere else a vendored
    # copy is the portable perl script (or a native exiftool binary).
    name = "exiftool.exe" if sys.platform == "win32" else "exiftool"
    for root in _app_roots():
        cand = root / _VENDOR_DIR
        if (cand / name).is_file():
            os.environ["PATH"] = f"{cand}{os.pathsep}{os.environ.get('PATH', '')}"
            return


def install_hint() -> str:
    """A concrete exiftool install hint for the current system."""
    if sys.platform == "win32":
        return (
            "Download the Windows package from exiftool.org and extract it "
            "into third_party\\exiftool beside the app, or add exiftool to PATH."
        )
    if sys.platform == "darwin":
        return (
            "Install exiftool with a package manager, "
            "e.g. 'brew install exiftool'."
        )
    pkg_managers = (
        ("apt-get", "sudo apt install libimage-exiftool-perl"),
        ("dnf", "sudo dnf install perl-Image-ExifTool"),
        ("yum", "sudo yum install perl-Image-ExifTool"),
        ("pacman", "sudo pacman -S perl-image-exiftool"),
        ("zypper", "sudo zypper install perl-Image-ExifTool"),
    )
    for pm, cmd in pkg_managers:
        if shutil.which(pm) is not None:
            return f"Install exiftool with your package manager, e.g. '{cmd}'."
    return (
        "Install exiftool with your system package manager "
        "(see exiftool.org/install.html)."
    )


def no_window() -> dict:
    """subprocess kwargs that keep console apps from flashing a window.

    exiftool.exe is a console-subsystem binary, so every spawn from the
    windowed (console=False) build would otherwise pop a console window
    on Windows. CREATE_NO_WINDOW suppresses that. The constant only
    exists on Windows and POSIX subprocess rejects nonzero creationflags,
    so other platforms get no kwargs at all.
    """
    if sys.platform != "win32":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": flags} if flags else {}


def short_path(path: str | Path) -> str:
    """8.3 short name of ``path``; for exiftool READ arguments on Windows.

    The Windows ExifTool build converts command-line arguments through the
    system ANSI code page, so names holding characters outside it (CJK,
    Cyrillic, ...) arrive mangled and exiftool reports "No matching
    files". Names inside the code page survive the conversion and keep
    the long path; only the ones that would be mangled get the 8.3 short
    name, which is ASCII wherever the volume generates short names.
    Returns the input unchanged off Windows, when the name is encodable,
    when 8.3 generation is disabled (the query then echoes the long path)
    or when it fails.

    NEVER hand a short name to an exiftool *write*: -overwrite_original on
    a short name deletes the original entry and leaves the file under the
    literal 8.3 name, losing the real filename (verified on ExifTool
    13.69 / Windows). Writes keep the real path and fail cleanly instead.
    """
    text = str(path)
    if sys.platform != "win32" or path_problem(text) is None:
        return text
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(32_000)
        got = ctypes.windll.kernel32.GetShortPathNameW(text, buf, len(buf))
    except (OSError, AttributeError, ValueError):
        return text
    if 0 < got < len(buf):
        return buf.value
    return text


def path_problem(path: str | Path) -> str | None:
    """Actionable hint when exiftool cannot open ``path``, else None.

    Fires exactly on Windows when the name holds characters outside the
    system ANSI code page - the range the Windows ExifTool build mangles -
    so a "No matching files" failure can say why instead of mystifying.
    """
    if sys.platform != "win32":
        return None
    try:
        str(path).encode(locale.getpreferredencoding(False), "strict")
    except UnicodeEncodeError:
        return (
            "the name holds characters ExifTool's Windows build cannot "
            "represent; rename the file and retry"
        )
    return None


def match_key(text: str) -> str:
    """Normalise a path for comparing exiftool's SourceFile echo with ours.

    exiftool echoes SourceFile with forward slashes while Windows paths
    are spelled with backslashes, so exact matching only ever worked on
    POSIX; Windows fell through to the basename map, which misattributes
    duplicate basenames. Backslashes are illegal in Windows filenames, so
    folding them is lossless there; elsewhere the text is unchanged.
    """
    if sys.platform == "win32":
        return text.replace("\\", "/")
    return text
