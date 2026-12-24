"""Color-scheme theme handling: persisted preference and Qt override.

The theme is one of ``"system"`` (follow the OS, the default), ``"dark"`` or
``"light"``. It is persisted in QSettings under :data:`THEME_KEY` and applied
through ``QStyleHints.setColorScheme`` / ``unsetColorScheme`` (Qt 6.8+). On
older Qt an explicit scheme cannot be set: ``dark``/``light`` are ignored with
a warning and ``system`` is trivially satisfied. The View > Theme menu is the
single place the preference is set.

On Windows the override alone is not enough: the native windowsvista style
ignores ``QStyleHints::setColorScheme``, so explicit themes never rendered
dark there; on win32 a scheme-aware style is forced for every theme.
"""

from __future__ import annotations

import sys
import warnings

from PySide6.QtCore import QSettings, Qt, qVersion
from PySide6.QtWidgets import QStyleFactory

THEME_KEY = "ui/theme"
THEMES = ("system", "dark", "light")
SCHEMES = {"dark": Qt.ColorScheme.Dark, "light": Qt.ColorScheme.Light}

# Scheme-aware styles, in preference order. Fusion is preferred: it is
# Qt-drawn and immune to a broken UxTheme layer (the native windows11 style
# mis-renders custom overlays when theme handles are invalid); windows11 is
# kept only as a fallback if Fusion is ever missing.
_SCHEME_AWARE_STYLES = ("fusion", "windows11")


def _force_scheme_aware_style(app) -> None:
    """Use a scheme-aware style on Windows so the override actually renders.

    No-op elsewhere: the macOS/Linux platform styles already honour
    ``QStyleHints::setColorScheme``. Duck-typed test doubles without a
    ``style`` method are skipped.
    """
    if sys.platform != "win32" or not hasattr(app, "style"):
        return
    available = {k.lower(): k for k in QStyleFactory.keys()}
    target = next((available[k] for k in _SCHEME_AWARE_STYLES if k in available), None)
    if target is None:
        return
    if (app.style().objectName() or "").lower() == target.lower():
        return
    app.setStyle(target)


def apply_theme(app, theme: str) -> None:
    """Force the app color scheme (``dark``/``light``) or follow the OS
    (``system``).

    Requires Qt 6.8+ (``QStyleHints::setColorScheme`` / ``unsetColorScheme``);
    on older Qt an explicit scheme is ignored with a warning (``system`` is
    trivially satisfied there, since the scheme cannot be overridden).
    """
    _force_scheme_aware_style(app)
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


def save_theme(theme: str) -> bool:
    """Persist *theme*; return False when the settings backend denied it."""

    settings = QSettings()
    settings.setValue(THEME_KEY, theme)
    settings.sync()
    if settings.status() != QSettings.NoError:
        # Never fail silently: a denied or read-only settings backend drops
        # the write, and the preference would look lost on the next start.
        warnings.warn(
            f"could not persist the theme preference (QSettings status "
            f"{settings.status()!r}); the theme will not survive a restart",
            RuntimeWarning,
            stacklevel=2,
        )
        return False
    return True