"""Reveal a file in the system file manager, highlighting it where possible.

Windows: Explorer's ``/select`` switch opens the containing folder and puts
the file in the selection, so ``command_for`` returns that command line
directly.

There is no standard "open this file in the file manager" verb on Linux:
some managers accept a selection flag (``nautilus --select``, ``dolphin
--select``, ``caja --select``), some select a bare file argument (``nemo``,
``io.elementary.files``), and several (``thunar``, ``pcmanfm``) can only
open a folder. ``command_for`` picks the first installed manager, preferring
the one the desktop environment ships, and falls back to ``xdg-open`` on the
parent folder (folder only, no highlight).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

# managers that take an explicit selection flag
_SELECT_FLAGS: dict[str, tuple[str, ...]] = {
    "nautilus": ("--select",),
    "dolphin": ("--select",),
    "caja": ("--select",),
    "dde-file-manager": ("--show-item",),
    "peony": ("--show-items",),
}
# managers that select (or open) a bare file argument
_BARE_SELECT = frozenset(
    {"nemo", "io.elementary.files", "doublecmd", "fman", "cosmic-files"}
)
# managers that only open folders: they get the parent directory
_FOLDER_ONLY = frozenset(
    {"thunar", "pcmanfm", "pcmanfm-qt", "index", "spacefm", "krusader"}
)
# fallback preference when the desktop environment names nothing
_FALLBACK_ORDER = (
    "nautilus",
    "dolphin",
    "nemo",
    "caja",
    "thunar",
    "pcmanfm",
    "pcmanfm-qt",
    "io.elementary.files",
    "dde-file-manager",
    "peony",
    "cosmic-files",
)
# desktop environment token (XDG_CURRENT_DESKTOP, lowercased) -> preferred
# manager, checked before the generic fallback list
_DE_PREFERENCE: dict[str, str] = {
    "gnome": "nautilus",
    "pop": "nautilus",
    "zorin": "nautilus",
    "ubuntu": "nautilus",
    "kde": "dolphin",
    "cinnamon": "nemo",
    "mate": "caja",
    "xfce": "thunar",
    "lxde": "pcmanfm",
    "lxqt": "pcmanfm-qt",
    "elementary": "io.elementary.files",
    "deepin": "dde-file-manager",
    "ukui": "peony",
    "cosmic": "cosmic-files",
}


def _windows_command(path: Path) -> str:
    """Explorer command line that opens ``path``'s folder and selects it.

    Explorer's ``/select`` switch needs the path glued to the comma and quoted
    as a whole, so this is built as a single string; routing it through the
    list-to-commandline joiner would insert a space after the comma.
    """
    return f'explorer /select,"{path}"'


def command_for(
    path: str | Path,
    desktop: str | None = None,
    which: Callable[[str], str | None] | None = None,
    platform: str | None = None,
) -> list[str] | str | None:
    """Command that shows ``path`` in the best installed manager.

    A list of argv tokens on Linux, a single command-line string on Windows
    (Explorer needs the exact ``/select,"path"`` spelling). ``desktop``
    overrides XDG_CURRENT_DESKTOP for testing; ``which`` overrides the binary
    lookup; ``platform`` overrides sys.platform. Returns None when nothing
    (not even xdg-open) exists.
    """
    if (platform or sys.platform) == "win32":
        return _windows_command(Path(path))
    lookup = which or shutil.which
    path = Path(path)
    if desktop is None:
        desktop = os.environ.get("XDG_CURRENT_DESKTOP", "")
    tokens = [t.lower() for t in desktop.replace(";", ":").split(":") if t]
    # Cinnamon reports itself as "X-Cinnamon"; the x- prefix is not part of
    # the preference key
    tokens = [t[2:] if t.startswith("x-") else t for t in tokens]
    preferred = next((_DE_PREFERENCE[t] for t in tokens if t in _DE_PREFERENCE), None)
    candidates = (preferred,) if preferred else ()
    candidates += _FALLBACK_ORDER
    for name in candidates:
        if lookup(name) is None:
            continue
        if name in _SELECT_FLAGS:
            return [name, *_SELECT_FLAGS[name], str(path)]
        if name in _BARE_SELECT:
            return [name, str(path)]
        # folder-only managers (and unknown ones) get the parent directory
        return [name, str(path.parent)]
    if lookup("xdg-open") is None:
        return None
    return ["xdg-open", str(path.parent)]


class RevealError(RuntimeError):
    """No file manager (and no xdg-open) is installed."""


def reveal(path: str | Path, platform: str | None = None) -> None:
    """Show ``path`` in the file manager, detached; raises RevealError."""
    cmd = command_for(path, platform=platform)
    if cmd is None:
        raise RevealError("no file manager found")
    program = cmd[0] if isinstance(cmd, list) else cmd.split(maxsplit=1)[0]
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise RevealError(f"cannot start {program}: {exc}") from exc
