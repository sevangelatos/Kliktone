"""Color-scheme theme handling: persisted preference and Qt override.

The theme is one of ``"system"`` (follow the OS, the default), ``"dark"`` or
``"light"``. It is persisted in QSettings under :data:`THEME_KEY` and applied
through ``QStyleHints.setColorScheme`` / ``unsetColorScheme`` (Qt 6.8+). On
older Qt an explicit scheme cannot be set: ``dark``/``light`` are ignored with
a warning and ``system`` is trivially satisfied. The View > Theme menu is the
single place the preference is set.
"""

from __future__ import annotations

import sys

from PySide6.QtCore import QSettings, Qt, qVersion

THEME_KEY = "ui/theme"
THEMES = ("system", "dark", "light")
SCHEMES = {"dark": Qt.ColorScheme.Dark, "light": Qt.ColorScheme.Light}


def apply_theme(app, theme: str) -> None:
    """Force the app color scheme (``dark``/``light``) or follow the OS
    (``system``).

    Requires Qt 6.8+ (``QStyleHints::setColorScheme`` / ``unsetColorScheme``);
    on older Qt an explicit scheme is ignored with a warning (``system`` is
    trivially satisfied there, since the scheme cannot be overridden).
    """
    hints = app.styleHints()
    if theme == "system":
        # Drop any forced override and follow the OS again. Older Qt has no
        # override to drop, so this is a silent no-op there.
        if hasattr(hints, "unsetColorScheme"):
            hints.unsetColorScheme()
        return
    if not hasattr(hints, "setColorScheme"):
        print(
            f"shutterbox: theme '{theme}' ignored: needs Qt 6.8+ "
            f"(running Qt {qVersion()})",
            file=sys.stderr,
        )
        return
    hints.setColorScheme(SCHEMES[theme])


def load_theme() -> str:
    """Read the persisted theme preference; anything unknown means system."""
    value = QSettings().value(THEME_KEY, "system")
    if isinstance(value, str):
        # Qt's ini reader can hand strings back with stray casing/whitespace
        value = value.strip().lower()
    return value if value in THEMES else "system"


def save_theme(theme: str) -> None:
    QSettings().setValue(THEME_KEY, theme)