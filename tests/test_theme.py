"""Theme tests (offscreen Qt).

Covers the persisted View > Theme preference (check state, QSettings
round-trip, fallbacks), :func:`shutterbox.theme.apply_theme` mapping themes
onto ``QStyleHints.setColorScheme``/``unsetColorScheme``, and the preview
backdrop. The real scheme setters are not asserted against because the
offscreen platform ignores them (colorScheme stays Unknown); a duck-typed
fake records the calls instead.
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt, QSettings
from PySide6.QtGui import QColor, QPalette

from shutterbox.preview import LIGHT_BG, Preview
from shutterbox.theme import THEME_KEY, apply_theme, load_theme, save_theme


class _FakeHints:
    def __init__(self):
        self.calls = []
        self.unsets = 0

    def setColorScheme(self, scheme):
        self.calls.append(scheme)

    def unsetColorScheme(self):
        self.unsets += 1


class _FakeApp:
    def __init__(self, hints):
        self._hints = hints

    def styleHints(self):
        return self._hints


# -- apply_theme mapping ------------------------------------------------------


@pytest.mark.parametrize(
    "theme,expected",
    [("dark", Qt.ColorScheme.Dark), ("light", Qt.ColorScheme.Light)],
)
def test_apply_theme_maps_theme_to_color_scheme(theme, expected):
    hints = _FakeHints()
    apply_theme(_FakeApp(hints), theme)
    assert hints.calls == [expected]
    assert hints.unsets == 0


def test_apply_theme_system_unsets_override():
    hints = _FakeHints()
    apply_theme(_FakeApp(hints), "system")
    assert hints.calls == []
    assert hints.unsets == 1


def test_apply_theme_ignored_on_old_qt(capsys):
    class _OldHints:
        pass

    apply_theme(_FakeApp(_OldHints()), "dark")  # must not raise
    assert "theme 'dark' ignored" in capsys.readouterr().err


def test_apply_theme_system_silent_on_old_qt(capsys):
    class _OldHints:
        pass

    apply_theme(_FakeApp(_OldHints()), "system")  # must not raise or warn
    assert capsys.readouterr().err == ""


# -- preference persistence ---------------------------------------------------


def _reset_theme_setting():
    QSettings().remove(THEME_KEY)
    QSettings().sync()


def test_theme_preference_round_trip_and_fallbacks(qapp):
    _reset_theme_setting()
    assert load_theme() == "system"  # nothing stored

    save_theme("dark")
    assert load_theme() == "dark"

    QSettings().setValue(THEME_KEY, "sepia")  # garbage value
    QSettings().sync()
    assert load_theme() == "system"
    _reset_theme_setting()


# -- View > Theme menu ---------------------------------------------------------


def _theme_submenu(win):
    """Locate the View > Theme submenu via the real menu bar."""
    for top in win.menuBar().actions():
        menu = top.menu()
        if menu is not None and "&View" in top.text():
            for act in menu.actions():
                sub = act.menu()
                if sub is not None and act.text() == "Theme":
                    return sub
    raise AssertionError("View > Theme menu not found")


def test_theme_menu_structure(qapp):
    from shutterbox.mainwindow import MainWindow

    _reset_theme_setting()
    win = MainWindow()
    sub = _theme_submenu(win)
    texts = [a.text() for a in sub.actions()]
    assert texts == ["Light", "Dark", "System"]
    for act in sub.actions():
        assert act.isCheckable()
        assert act.icon().isNull()  # no icons
        assert act.shortcut().toString() == ""  # no shortcuts
    # exactly one checked, matching the default preference
    checked = [a.text() for a in sub.actions() if a.isChecked()]
    assert checked == ["System"]


def test_theme_menu_switch_persists(qapp):
    from shutterbox.mainwindow import MainWindow

    _reset_theme_setting()
    win = MainWindow()
    by_text = {a.text(): a for a in _theme_submenu(win).actions()}

    by_text["Dark"].trigger()
    assert win._theme == "dark"
    assert str(QSettings().value(THEME_KEY)) == "dark"
    assert by_text["Dark"].isChecked()
    assert not by_text["Light"].isChecked()
    assert not by_text["System"].isChecked()

    # clicking the already-checked entry must not un-check it
    by_text["Dark"].trigger()
    assert by_text["Dark"].isChecked()

    by_text["Light"].trigger()
    assert win._theme == "light"
    assert str(QSettings().value(THEME_KEY)) == "light"
    assert by_text["Light"].isChecked()
    assert not by_text["Dark"].isChecked()
    _reset_theme_setting()


def test_theme_preference_survives_restart(qapp):
    from shutterbox.mainwindow import MainWindow

    _reset_theme_setting()
    win = MainWindow()
    _theme_submenu(win).actions()[1].trigger()  # Dark
    del win

    win2 = MainWindow()  # fresh window: preference must be re-applied
    assert win2._theme == "dark"
    assert _theme_submenu(win2).actions()[1].isChecked()
    _reset_theme_setting()


# -- preview backdrop -----------------------------------------------------------


def _backdrop_pixel(preview):
    preview.show()
    preview.repaint()
    img = preview.grab().toImage()
    return img.pixelColor(5, 5)


def test_preview_backdrop_is_grey_in_light_theme(qapp):
    # offscreen reports ColorScheme.Unknown, so the palette-lightness fallback
    # decides; the default palette is light.
    p = Preview()
    p.resize(120, 90)
    assert _backdrop_pixel(p).getRgb() == LIGHT_BG.getRgb()


def test_preview_backdrop_follows_system_into_dark(qapp):
    saved = qapp.palette()
    try:
        pal = QPalette(saved)
        pal.setColor(QPalette.ColorRole.Window, QColor(30, 30, 30))
        pal.setColor(QPalette.ColorRole.WindowText, QColor(230, 230, 230))
        qapp.setPalette(pal)
        p = Preview()
        p.resize(120, 90)
        assert _backdrop_pixel(p) != LIGHT_BG
    finally:
        qapp.setPalette(saved)