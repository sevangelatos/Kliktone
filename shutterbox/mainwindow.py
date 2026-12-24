"""Main window: toolbar, image list, preview, status bar and all wiring.

Toolbar: collapse | Open | Export | Undo / Redo / Reset |
Copy / Paste | Rotate left / right | Picker | exposure -/+ | temperature -/+ |
tint -/+ | contrast -/+ | shadows -/+ | Delete … spacer … | zoom out / fit /
1:1 / zoom in / %. The
menu bar (File/Edit/Adjust/View/Help) shares every QAction with the toolbar. Every committed edit pushes one undo snapshot, writes the
sidecar and refreshes list marker + preview. Undo stacks are per image and
session-only, seeded at the sidecar baseline (cross-session undo floor).

Delete moves JPEGs and their sidecars to the system trash via send2trash
(Recycle Bin on Windows, Trash on macOS, gio/freedesktop on Linux); HEIC
twins are never touched. Export renders full-res with edits on a worker
thread and carries metadata via exiftool.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, QEvent, QRunnable, QSize, QSettings, Qt, QThreadPool, Signal
from PySide6.QtGui import QAction, QColor, QPixmap, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from . import exporter
from . import external_editor
from . import filemgr
from . import icons
from . import exifinfo
from . import rotate
from .auto_wb import auto_wb
from .exportdialog import ExportDialog
from .icons import icon
from .imagelist import sort_by_filename_enabled, SORT_BY_FILENAME_KEY, ImageList
from .pipeline import (
    DEFAULT_EDITS,
    EV_MAX,
    K_DEFAULT,
    PROTECT_KNEE,
    STRENGTH_MAX,
    TINT_MAX,
    Edits,
    deviation_from_neutral,
    gains_from_mean,
    invert_gains,
    linear_to_srgb,
    wb_gains,
)
from .preview import Preview
from .sidecar import load as load_sidecar
from .sidecar import load_full
from .sidecar import save as save_sidecar
from .sidecar import sidecar_path
from .theme import apply_theme, load_theme, save_theme
from .trash import TrashError, trash_paths
from .undo import UndoStack

LAST_DIR_KEY = "ui/last_dir"
RECENT_DIRS_KEY = "ui/recent_dirs"
MAX_RECENT_DIRS = 12


def _fmt_val(val: float, suffix: str, prec: int = 0) -> str:
    """Format a signed value with a suffix and specified precision."""
    s = f" {suffix}" if suffix else ""
    if prec > 0:
        return f"{val:+.{prec}f}{s}"
    return f"{val:+d}{s}" if val else "0" if not suffix else f"0{s}"


class _ExportBatchSignals(QObject):
    file_done = Signal(int, object, object, object)  # index, src, out path, sidecar warning
    file_failed = Signal(int, object, object)  # dispatch index, src, error str


class _ExportFileJob(QRunnable):
    """Export one file on the dedicated pool.

    One job per file so up to maxThreadCount run concurrently; per-file
    failures are reported through ``file_failed`` and the batch continues.
    The dispatch index keeps results in selection order regardless of the
    order files finish.
    """

    def __init__(self, src: str, index: int, opts: dict, signals: _ExportBatchSignals) -> None:
        super().__init__()
        self._src = src
        self._index = index
        self._opts = opts
        self._signals = signals

    def run(self) -> None:
        if getattr(self._signals, "cancelled", False):
            self._signals.file_failed.emit(self._index, self._src, "cancelled")
            return
        sidecar_warnings: list[str] = []
        try:
            out = exporter.export(
                self._src,
                dst_dir=self._opts["dst_dir"],
                fmt=self._opts["fmt"],
                quality=self._opts["quality"],
                downscale_on=self._opts["downscale"],
                cap=self._opts["cap"],
                passthrough=self._opts["passthrough"],
                overwrite=self._opts.get("overwrite", False),
                on_sidecar_warning=sidecar_warnings.append,
            )
        except Exception as exc:  # ExportError and anything else
            self._signals.file_failed.emit(self._index, self._src, str(exc))
            return
        self._signals.file_done.emit(
            self._index,
            self._src,
            str(out),
            sidecar_warnings[0] if sidecar_warnings else None,
        )


class MainWindow(QMainWindow):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Shutterbox")
        self.resize(1200, 800)

        # Color-scheme preference (View > Theme), default: follow the OS.
        self._theme = load_theme()
        apply_theme(QApplication.instance(), self._theme)

        self._path: str | None = None
        # (mtime_ns, size) of the file behind self._path at load time; a
        # mismatch on window re-activation means an external editor saved.
        self._file_stamp: tuple[int, int] | None = None
        self._favorite = False  # current image's star, mirrored in the toolbar
        self._scan_dir: Path | None = None
        self._edits = Edits()
        self._stacks: dict[str, UndoStack] = {}
        self._copied: Edits | None = None
        self._trash_root: Path | None = None  # tests override
        self._export_running = False
        self._export_batch_signals = None
        self._export_progress = (0, 0)
        self._export_progress_history = []
        self._export_agg = {"targets": [], "results": [], "dispatched": [], "inflight": 0, "next": 0, "total": 0}
        self._export_opts: dict = {}
        self._compare_active = False
        self._compare_hooked = False
        self.setWindowIcon(icon("camera-vintage"))

        self._build_ui()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)  # hold-to-compare
        self._refresh_edit_ui()

    # -- construction ------------------------------------------------------------
    def _build_ui(self) -> None:
        self._icon_actions: list[tuple[QAction, str]] = []
        # export batches run on their own pool, capped at 8
        self._export_pool = QThreadPool(self)
        self._export_pool.setMaxThreadCount(8)
        central = QFrame(self)
        row = QHBoxLayout(central)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)

        self._list_panel = QFrame(central)
        panel_layout = QVBoxLayout(self._list_panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        self._list = ImageList(self._list_panel)
        panel_layout.addWidget(self._list)
        self._list_panel.setFixedWidth(320)

        self._preview = Preview(central)

        row.addWidget(self._list_panel)
        row.addWidget(self._preview, 1)
        self.setCentralWidget(central)

        tb = QToolBar("Main", self)
        tb.setMovable(False)
        tb.setIconSize(QSize(20, 20))
        self.addToolBar(Qt.TopToolBarArea, tb)
        self._tb = tb

        # Layout: collapse button at the full left, adjacent to the image
        # list; zoom cluster at the full right after the expanding spacer.
        self._act_collapse = self._action(
            "layout-sidebar", "Collapse panel (Ctrl+B)", self._toggle_panel
        )
        self._act_collapse.setShortcut("Ctrl+B")
        self._act_collapse.setCheckable(True)
        tb.addAction(self._act_collapse)

        self._act_open = self._action(
            "folder-open", "Open folder… (Ctrl+O)", self._on_open_folder
        )
        self._act_open.setShortcut("Ctrl+O")
        tb.addAction(self._act_open)

        self._act_export = self._action(
            "export", "Export all… (Ctrl+E)", self._export_all
        )
        self._act_export.setShortcut("Ctrl+E")
        tb.addAction(self._act_export)
        self._act_export_sel = self._action(
            "file-download", "Export selected… (Ctrl+Shift+E)", self._export_selected
        )
        self._act_export_sel.setShortcut("Ctrl+Shift+E")
        tb.addSeparator()

        self._act_undo = self._action("arrow-back-up", "Undo (Ctrl+Z)", self.undo)
        self._act_undo.setShortcut("Ctrl+Z")
        self._act_redo = self._action(
            "arrow-forward-up", "Redo (Ctrl+Shift+Z / Ctrl+Y)", self.redo
        )
        self._act_redo.setShortcuts(["Ctrl+Shift+Z", "Ctrl+Y"])
        self._act_reset = self._action(
            "refresh", "Reset edits (Ctrl+Shift+R)", self.reset_edits
        )
        self._act_reset.setShortcut("Ctrl+Shift+R")
        tb.addActions([self._act_undo, self._act_redo, self._act_reset])
        tb.addSeparator()

        self._act_copy = self._action("copy", "Copy edits (Ctrl+C)", self._copy_edits)
        self._act_copy.setShortcut("Ctrl+C")
        self._act_paste = self._action(
            "clipboard", "Paste edits (Ctrl+V)", self._paste_edits
        )
        self._act_paste.setShortcut("Ctrl+V")
        tb.addActions([self._act_copy, self._act_paste])
        tb.addSeparator()

        self._act_rot_left = self._action(
            "rotate", "Rotate left (Ctrl+Left)", lambda: self._rotate("left")
        )
        self._act_rot_left.setShortcut("Ctrl+Left")
        self._act_rot_right = self._action(
            "rotate-clockwise", "Rotate right (Ctrl+Right)", lambda: self._rotate("right")
        )
        self._act_rot_right.setShortcut("Ctrl+Right")
        # rotate stays menu- and shortcut-only: no toolbar buttons

        self._act_picker = self._action("color-picker", "Picker (P)", self._toggle_picker)
        self._act_picker.setCheckable(True)
        self._act_picker.setShortcut("P")
        self._act_auto_wb = self._action(
            "temperature", "Auto white balance (A)", self._apply_auto_wb
        )
        self._act_auto_wb.setShortcut("A")

        self._lbl_ev = QLabel(_fmt_val(0.0, "EV", 2))
        self._lbl_k = QLabel(_fmt_val(0, "K"))
        self._lbl_tint = QLabel(_fmt_val(0, ""))
        self._lbl_c = QLabel(_fmt_val(0, ""))
        self._lbl_s = QLabel(_fmt_val(0, ""))
        self._lbl_sat = QLabel(_fmt_val(0, ""))
        # reserve each label's widest string so the toolbar never jitters
        self._fit_label(self._lbl_ev, _fmt_val(EV_MAX, "EV", 2))
        self._fit_label(self._lbl_k, _fmt_val(9999, "K"))  # sign + 4 digits; extremes widen
        self._fit_label(self._lbl_tint, _fmt_val(TINT_MAX, ""))
        self._fit_label(self._lbl_c, _fmt_val(STRENGTH_MAX, ""))
        self._fit_label(self._lbl_s, _fmt_val(STRENGTH_MAX, ""))
        self._fit_label(self._lbl_sat, _fmt_val(STRENGTH_MAX, ""))
        # Clicking a value label resets its own row to neutral.
        self._row_reset = {
            self._lbl_ev: "ev",
            self._lbl_k: "k",
            self._lbl_tint: "tint",
            self._lbl_c: "contrast",
            self._lbl_s: "shadows",
            self._lbl_sat: "saturation",
        }
        for label in self._row_reset:
            label.installEventFilter(self)
            label.setCursor(Qt.PointingHandCursor)
            label.setToolTip("Reset to 0")
        self._act_ev_minus = self._action(
            "minus", "Exposure −⅓ EV (-)", lambda: self._step_exposure(-1)
        )
        self._act_ev_minus.setShortcut("-")
        self._act_ev_plus = self._action(
            "plus", "Exposure +⅓ EV (=)", lambda: self._step_exposure(1)
        )
        self._act_ev_plus.setShortcut("=")

        # highlight protection: per-image, undoable, checkable in both places
        self._act_protect = QAction(
            icon("highlight"), "Highlight protection (Ctrl+W)", self
        )
        self._act_protect.setCheckable(True)
        self._act_protect.setShortcut("Ctrl+W")
        self._act_protect.toggled.connect(self._toggle_protect)
        self._icon_actions.append((self._act_protect, "highlight"))

        # the protection toggle rides in the exposure cluster, right after
        # its readout label, before the cluster separator
        self._add_readout(self._act_ev_minus, self._lbl_ev, self._act_ev_plus)
        tb.addAction(self._act_protect)
        tb.addSeparator()

        self._act_k_minus = self._action(
            "temperature-minus", "Temperature −250 K (,)", lambda: self._step_temperature(-1)
        )
        self._act_k_minus.setShortcut(",")
        self._act_k_plus = self._action(
            "temperature-plus", "Temperature +250 K (.)", lambda: self._step_temperature(1)
        )
        self._act_k_plus.setShortcut(".")
        self._add_readout(self._act_k_minus, self._lbl_k, self._act_k_plus)
        tb.addSeparator()

        self._act_t_minus = self._action(
            "droplet-minus", "Tint −10 ([)", lambda: self._step_tint(-1)
        )
        self._act_t_minus.setShortcut("[")
        self._act_t_plus = self._action(
            "droplet-plus", "Tint +10 (])", lambda: self._step_tint(1)
        )
        self._act_t_plus.setShortcut("]")
        self._add_readout(self._act_t_minus, self._lbl_tint, self._act_t_plus, separator=True)

        tb.addAction(self._act_picker)
        tb.addAction(self._act_auto_wb)
        tb.addSeparator()

        self._act_c_minus = self._action(
            "contrast-minus", "Contrast −5 (;)", lambda: self._step_contrast(-1)
        )
        self._act_c_minus.setShortcut(";")
        self._act_c_plus = self._action(
            "contrast-plus", "Contrast +5 (')", lambda: self._step_contrast(1)
        )
        self._act_c_plus.setShortcut("'")
        self._act_s_minus = self._action(
            "shadows-minus", "Shadows −10 (Alt+Down)", lambda: self._step_shadows(-1)
        )
        self._act_s_minus.setShortcut("Alt+Down")
        self._act_s_plus = self._action(
            "shadows-plus", "Shadows +10 (Alt+Up)", lambda: self._step_shadows(1)
        )
        self._act_s_plus.setShortcut("Alt+Up")
        self._add_readout(self._act_c_minus, self._lbl_c, self._act_c_plus, separator=True)
        self._add_readout(self._act_s_minus, self._lbl_s, self._act_s_plus, separator=True)

        self._act_sat_minus = self._action(
            "saturation-minus",
            "Saturation −10 (Shift+;)",
            lambda: self._step_saturation(-1),
        )
        self._act_sat_minus.setShortcut("Shift+;")
        self._act_sat_plus = self._action(
            "saturation-plus",
            "Saturation +10 (Shift+')",
            lambda: self._step_saturation(1),
        )
        self._act_sat_plus.setShortcut("Shift+'")
        self._add_readout(self._act_sat_minus, self._lbl_sat, self._act_sat_plus)

        # the star is toolbar-only (the menu tree carries no favorite entry)
        self._act_favorite = self._action("star", "Favorite (S)", self._toggle_favorite)
        self._act_favorite.setShortcut("S")
        tb.addAction(self._act_favorite)

        # favorites-only filter: toolbar-only and session-only.
        # toggled, not triggered: programmatic setChecked must apply too.
        self._act_filter = QAction(icon("funnel-star"), "Favorites only", self)
        self._act_filter.setCheckable(True)
        self._act_filter.toggled.connect(self._toggle_filter)
        self._icon_actions.append((self._act_filter, "funnel-star"))
        tb.addAction(self._act_filter)

        self._act_delete = self._action(
            "trash", "Delete to trash (Del)", self._delete_selected
        )
        self._act_delete.setShortcut("Delete")

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)

        self._act_zoom_out = self._action(
            "zoom-out", "Zoom out (Ctrl+-)", lambda: self._preview.zoom_by(1 / 1.25)
        )
        self._act_zoom_out.setShortcut("Ctrl+-")
        self._act_fit = self._action(
            "fit-to-screen", "Fit to screen (Ctrl+0)", self._preview.fit_view
        )
        self._act_fit.setShortcut("Ctrl+0")
        self._act_1to1 = self._action(
            "aspect-ratio", "Actual pixels (Ctrl+1)", self._preview.set_zoom_100
        )
        self._act_1to1.setShortcut("Ctrl+1")
        self._act_zoom_in = self._action(
            "zoom-in", "Zoom in (Ctrl+=)", lambda: self._preview.zoom_by(1.25)
        )
        self._act_zoom_in.setShortcut("Ctrl+=")
        self._zoom_label = QLabel("100%")
        tb.addActions(
            [self._act_zoom_out, self._act_fit, self._act_1to1, self._act_zoom_in]
        )
        tb.addWidget(self._zoom_label)

        self._act_prev = QAction("Previous image (Left)", self)
        self._act_prev.setShortcut("Left")
        self._act_prev.triggered.connect(lambda: self._nav(-1))
        self._act_next = QAction("Next image (Right)", self)
        self._act_next.setShortcut("Right")
        self._act_next.triggered.connect(lambda: self._nav(1))

        self._act_apply_sel = QAction("Apply edits to selected… (Ctrl+Shift+V)", self)
        self._act_apply_sel.setShortcut("Ctrl+Shift+V")
        self._act_apply_sel.triggered.connect(self._apply_to_selected)

        self._act_sort = QAction("Sort by filename", self)
        self._act_sort.setCheckable(True)
        self._act_sort.setShortcut("Ctrl+Shift+S")
        self._act_sort.setChecked(sort_by_filename_enabled())
        self._act_sort.toggled.connect(self._toggle_sort)

        self._act_histo = QAction("Show histogram", self)
        self._act_histo.setCheckable(True)
        self._act_histo.setShortcut("Ctrl+H")
        self._act_histo.toggled.connect(self._preview.set_histogram)

        # View > Theme submenu: persisted color-scheme preference. No icons,
        # no shortcuts (deliberately menu-only); the attribute names are what
        # the menu audit in test_ui.py registers.
        def theme_action(name: str) -> QAction:
            act = QAction(name.capitalize(), self)
            act.setCheckable(True)
            act.triggered.connect(lambda _checked=False, n=name: self._set_theme(n))
            return act

        self._act_theme_light = theme_action("light")
        self._act_theme_dark = theme_action("dark")
        self._act_theme_system = theme_action("system")
        self._theme_actions = {
            "light": self._act_theme_light,
            "dark": self._act_theme_dark,
            "system": self._act_theme_system,
        }

        self._act_quit = QAction("Quit", self)
        self._act_quit.setShortcut("Ctrl+Q")
        self._act_quit.triggered.connect(self.close)

        # menu-only action: no toolbar slot, no global shortcut
        self._act_reveal = QAction("Show in file manager", self)
        self._act_reveal.triggered.connect(self._reveal_current)

        self._act_open_external = QAction("Open with external editor", self)
        self._act_open_external.triggered.connect(self._open_external_current)
        self._act_choose_editor = QAction("Choose external editor…", self)
        self._act_choose_editor.triggered.connect(self._choose_external_editor)
        self._act_reset_editor = QAction("Reset to system default", self)
        self._act_reset_editor.triggered.connect(self._reset_external_editor)
        self._update_editor_actions()

        self._act_about = QAction("About", self)
        self._act_about.triggered.connect(self._about)

        menubar = self.menuBar()
        m_file = menubar.addMenu("&File")
        m_file.addAction(self._act_open)
        # Recent folders are filled in lazily by aboutToShow: a freshly built
        # window has an empty submenu (so menu-enumeration tests stay honest)
        # and the list always reflects this session's opened folders.
        self._recent_menu = m_file.addMenu("Open &Recent")
        self._recent_menu.aboutToShow.connect(self._rebuild_recent_menu)
        m_file.addActions(
            [self._act_reveal, self._act_open_external, self._act_export, self._act_export_sel]
        )
        m_file.addSeparator()
        m_file.addActions([self._act_choose_editor, self._act_reset_editor])
        m_file.addSeparator()
        m_file.addAction(self._act_quit)
        m_edit = menubar.addMenu("&Edit")
        m_edit.addActions([self._act_undo, self._act_redo])
        m_edit.addSeparator()
        m_edit.addActions(
            [self._act_reset, self._act_copy, self._act_paste, self._act_apply_sel]
        )
        m_edit.addSeparator()
        m_edit.addActions([self._act_rot_left, self._act_rot_right])
        m_edit.addSeparator()
        m_edit.addAction(self._act_delete)
        m_adjust = menubar.addMenu("&Adjust")
        m_adjust.addActions(
            [
                self._act_ev_minus,
                self._act_ev_plus,
                self._act_protect,
                self._act_k_minus,
                self._act_k_plus,
                self._act_t_minus,
                self._act_t_plus,
                self._act_c_minus,
                self._act_c_plus,
                self._act_s_minus,
                self._act_s_plus,
                self._act_sat_minus,
                self._act_sat_plus,
                self._act_auto_wb,
            ]
        )
        m_view = menubar.addMenu("&View")
        m_view.addActions([self._act_prev, self._act_next])
        m_view.addSeparator()
        m_view.addActions(
            [self._act_zoom_out, self._act_fit, self._act_1to1, self._act_zoom_in]
        )
        m_view.addSeparator()
        m_view.addAction(self._act_sort)
        m_view.addAction(self._act_collapse)
        m_view.addAction(self._act_histo)
        m_theme = m_view.addMenu("Theme")
        m_theme.addActions(
            [
                self._theme_actions["light"],
                self._theme_actions["dark"],
                self._theme_actions["system"],
            ]
        )
        self._update_theme_actions()
        m_help = menubar.addMenu("&Help")
        m_help.addAction(self._act_about)

        esc = QShortcut(QKeySequence(Qt.Key_Escape), self)
        esc.activated.connect(self._cancel_picker)

        for act in tb.actions():
            if act is not None:
                act.triggered.connect(self._release_toolbar_focus)

        self._lbl_num = QLabel("–/–")
        self._lbl_info = QLabel("")
        self._swatch = QLabel()
        self._swatch.hide()
        sb = self.statusBar()
        sb.addPermanentWidget(self._lbl_info)
        sb.addPermanentWidget(self._lbl_num)
        sb.addPermanentWidget(self._swatch)
        # Export progress lives in permanent widgets so showMessage text
        # cannot stomp it; both are hidden while idle.
        self._export_bar = QProgressBar()
        self._export_bar.setFormat("Exporting %v/%m")
        self._export_bar.setFixedWidth(200)
        self._export_cancel = QPushButton("Cancel")
        self._export_cancel.clicked.connect(self._cancel_exports)
        self._export_bar.hide()
        self._export_cancel.hide()
        sb.addPermanentWidget(self._export_bar)
        sb.addPermanentWidget(self._export_cancel)

        self._list.itemSelectionChanged.connect(self._selection_changed)
        self._list.favorite_clicked.connect(self._list_favorite_clicked)
        self._list.setContextMenuPolicy(Qt.CustomContextMenu)
        self._list.customContextMenuRequested.connect(self._list_context_menu)
        self._preview.zoom_changed.connect(self._on_zoom_changed)
        self._preview.load_failed.connect(
            lambda p: self.statusBar().showMessage(f"could not load {Path(p).name}", 8000)
        )
        self._preview.picker_clicked.connect(self._on_picker_clicked)

    def _action(self, icon_name: str, tooltip: str, slot) -> QAction:
        act = QAction(icon(icon_name), tooltip, self)
        act.triggered.connect(slot)
        self._icon_actions.append((act, icon_name))
        return act

    def event(self, e) -> bool:
        # Dark mode follows the system palette: cached icons keep the
        # palette they were built with, so drop and re-set them.
        # The preview backdrop is scheme-driven too (light = flat grey), so
        # dirty its viewport as well.
        if e.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        ):
            icons.refresh()
            if getattr(self, "_icon_actions", None) is not None:
                self._reapply_icons()  # may predate toolbar setup
            preview = getattr(self, "_preview", None)  # may predate assignment
            if preview is not None:
                preview.viewport().update()
        return super().event(e)

    def _reapply_icons(self) -> None:
        for act, icon_name in self._icon_actions:
            act.setIcon(icon(icon_name))

    def closeEvent(self, event) -> None:
        # Cancel every job source, then drain the pools (bounded) before
        # the window — and its threads — die with it.
        self._list.shutdown()
        self._preview.shutdown()
        # let in-flight export jobs wind down before the pool
        sig = self._export_batch_signals
        if sig is not None:
            sig.cancelled = True
        self._list.drain(5000)
        QThreadPool.globalInstance().waitForDone(5000)
        self._export_pool.waitForDone(5000)
        super().closeEvent(event)

    def _update_info_bar(self) -> None:
        if self._path is None:
            self._lbl_info.setText("")
            self._lbl_info.setToolTip("")
            return
        try:
            slots = exifinfo.info_slots(self._path)
        except Exception:
            # corrupt or unreadable EXIF must not take the window down
            slots = [exifinfo.MISSING] * 7
        text = exifinfo.info_text(slots)
        self._lbl_info.setText(text)
        self._lbl_info.setToolTip(text)

    def _fit_label(self, label: QLabel, widest: str) -> None:
        """Reserve the width of the widest string so the box never jitters."""
        label.setMinimumWidth(label.fontMetrics().horizontalAdvance(widest))
        label.setAlignment(Qt.AlignCenter)

    def _add_readout(
        self, left: QAction, label: QLabel, right: QAction, separator: bool = False
    ) -> None:
        self._tb.addAction(left)
        self._tb.addAction(right)
        self._tb.addWidget(label)
        if separator:
            self._tb.addSeparator()

    def _reset_row(self, row: str) -> None:
        """Neutralise one toolbar row; an already-neutral row is a no-op."""
        if self._path is None or self._current_stack() is None:
            return
        e = self._edits
        if row == "ev":
            new = dataclasses.replace(e, exposure_ev=0.0)
        elif row == "contrast":
            new = dataclasses.replace(e, contrast=0)
        elif row == "shadows":
            new = dataclasses.replace(e, shadows=0)
        elif row == "saturation":
            new = dataclasses.replace(e, saturation=0)
        else:
            k, t = invert_gains(e.wb_gain)
            if row == "k":
                new = dataclasses.replace(e, wb_gain=tuple(wb_gains(K_DEFAULT, t)))
            else:  # tint row
                new = dataclasses.replace(e, wb_gain=tuple(wb_gains(k, 0)))
        if new == e:
            return  # nothing to reset: no undo entry, no write
        self._commit(new)

    # -- favorites ----------------------------------------------------------------
    def _toggle_favorite(self) -> None:
        if self._path is None:
            return
        self._set_favorite(self._path, not self._favorite)

    def _list_favorite_clicked(self, path_str: str) -> None:
        """Badge click: toggle that photo's star, never the selection."""
        self._set_favorite(path_str, not load_full(path_str)[1])

    def _set_favorite(self, path_str: str, favorite: bool) -> None:
        """Write the favorite flag; edits, undo and the preview are untouched."""
        if path_str == self._path:
            edits = self._edits
        else:
            edits, _fav, _warn = load_full(path_str)
        try:
            save_sidecar(path_str, edits, favorite)
        except OSError as exc:
            # e.g. the folder disappeared underneath the app
            self.statusBar().showMessage(
                f"could not write sidecar for {Path(path_str).name}: {exc}", 8000
            )
            return
        self._list.refresh_marker(path_str)
        if path_str == self._path:
            self._favorite = favorite
            self._update_favorite_action()
        if self._list.filter_on:
            self._list.set_favorite_filter(True)  # re-hide with the new flag
            visible = self._list.visible_paths()
            if not visible:
                self._clear_current()
                self.statusBar().showMessage("0 favorites in this folder", 8000)
            elif path_str == self._path and not favorite:
                self._select_nearest_favorite(visible)
            self._update_number()
            self._refresh_edit_ui()

    def _update_favorite_action(self) -> None:
        self._act_favorite.setIcon(
            icon("star-filled") if self._favorite else icon("star")
        )

    def _toggle_protect(self, checked: bool) -> None:
        """Toggle per-image highlight protection through the commit path."""
        if self._path is None:
            return
        knee = PROTECT_KNEE if checked else None
        new = dataclasses.replace(self._edits, protect_knee=knee)
        if new == self._edits:
            return
        self._commit(new)

    # -- favorites-only filter -------------------------------------------------
    def _toggle_filter(self, checked: bool) -> None:
        self._list.set_favorite_filter(checked)
        if checked:
            visible = self._list.visible_paths()
            if not visible:
                self._clear_current()
                self.statusBar().showMessage("0 favorites in this folder", 8000)
                return
            self._select_nearest_favorite(visible)
        self._update_number()
        self._refresh_edit_ui()

    def _select_nearest_favorite(self, visible: list[str]) -> None:
        """Keep a visible current image, else the nearest favorite."""
        cur_row = self._list.row_of(self._path)
        if self._path in visible and cur_row is not None:
            return
        rows = {p: self._list.row_of(p) for p in visible}
        if cur_row is None:
            target = visible[0]
        else:
            above = [p for p in visible if rows[p] < cur_row]
            below = [p for p in visible if rows[p] > cur_row]
            target = above[-1] if above else (below[0] if below else visible[0])
        self._list.select_row(rows[target])
        if self._path != target:
            self.open_image(target)

    # -- toolbar handlers ------------------------------------------------------------
    # -- recent folders ---------------------------------------------------------
    def _read_recent_dirs(self) -> list[str]:
        """Raw stored recent-folder list (newest first), [] if unset/bad."""
        raw = QSettings().value(RECENT_DIRS_KEY, "")
        if not raw:
            return []
        try:
            data = json.loads(str(raw))
        except (ValueError, TypeError):
            return []
        if not isinstance(data, list):
            return []
        return [str(x) for x in data if x]

    def _write_recent_dirs(self, dirs: list[str]) -> None:
        QSettings().setValue(RECENT_DIRS_KEY, json.dumps(dirs))

    @staticmethod
    def _norm_dir(path) -> str:
        # Separator/case-insensitive key for de-duplication (Windows paths).
        return os.path.normcase(str(Path(path)))

    def _remember_recent_dir(self, directory) -> None:
        """Move ``directory`` to the front of the recent list and persist it."""
        d = str(Path(directory))
        key = self._norm_dir(d)
        dirs = [x for x in self._read_recent_dirs() if self._norm_dir(x) != key]
        dirs.insert(0, d)
        self._write_recent_dirs(dirs[:MAX_RECENT_DIRS])

    def _load_recent_dirs(self) -> list[str]:
        """Recent folders that still exist; prunes any that vanished."""
        dirs = self._read_recent_dirs()
        existing = [d for d in dirs if Path(d).is_dir()]
        if len(existing) != len(dirs):
            self._write_recent_dirs(existing)
        return existing

    def _rebuild_recent_menu(self) -> None:
        """Repopulate the Open Recent submenu from the stored list."""
        self._recent_menu.clear()
        dirs = self._load_recent_dirs()
        if not dirs:
            placeholder = self._recent_menu.addAction("(no recent folders)")
            placeholder.setEnabled(False)
            return
        current = (
            os.path.normcase(str(self._scan_dir)) if self._scan_dir is not None else None
        )
        for d in dirs:
            act = self._recent_menu.addAction(d)  # show the entire path
            if current is not None and os.path.normcase(d) == current:
                act.setCheckable(True)
                act.setChecked(True)
            act.triggered.connect(lambda _=False, dd=d: self._open_recent(dd))
        self._recent_menu.addSeparator()
        clear = self._recent_menu.addAction("Clear List")
        clear.triggered.connect(self._clear_recent_dirs)

    def _open_recent(self, directory: str) -> None:
        if Path(directory).is_dir():
            self.open_directory(directory)
        else:
            self._rebuild_recent_menu()
            self.statusBar().showMessage(f"{directory} no longer exists", 6000)

    def _clear_recent_dirs(self) -> None:
        QSettings().remove(RECENT_DIRS_KEY)
        QSettings().sync()
        self._rebuild_recent_menu()

    def _on_open_folder(self) -> None:
        # Start where the user is working: the folder currently open, else the
        # home dir - never the process CWD, which is meaningless in a GUI.
        # _scan_dir is set by every open path (command line, the recent-folders
        # menu, this picker), so it reflects the live context no matter how the
        # current folder got there.
        if self._scan_dir is not None and Path(self._scan_dir).is_dir():
            start = str(self._scan_dir)
        else:
            start = str(Path.home())
        directory = QFileDialog.getExistingDirectory(self, "Open folder", start)
        if directory:
            self.open_directory(directory)

    def open_directory(self, directory: str | Path) -> int:
        old_row = self._list.currentRow()
        old_path = self._path
        try:
            n = self._list.open_directory(directory)
        except OSError as exc:
            self.statusBar().showMessage(f"cannot read {directory}: {exc}", 8000)
            return 0
        self._scan_dir = Path(directory)
        QSettings().setValue(LAST_DIR_KEY, str(directory))
        self._remember_recent_dir(directory)
        if n == 0:
            self.statusBar().showMessage(f"no JPEGs found in {directory}", 8000)
            # nothing to select: drop the previous image's preview, edits and
            # enabled state - they would otherwise dangle over an empty folder
            self._clear_current()
            return 0
        self.statusBar().showMessage(f"{n} JPEGs in {directory}", 8000)
        # A refresh keeps the current image when it survives; otherwise the
        # row nearest the old position is selected.
        row = self._list.row_of(old_path)
        if row is None:
            row = min(max(old_row, 0), n - 1)
        self._list.select_row(row)
        path = self._list.path_of(row)
        if path is not None and path != self._path:
            self.open_image(path)
        else:
            self._update_number()
        self._update_info_bar()
        return n

    def _toggle_panel(self) -> None:
        show = not self._list_panel.isVisible()
        self._list_panel.setVisible(show)
        self._act_collapse.setChecked(not show)

    def _on_zoom_changed(self, scale: float) -> None:
        self._zoom_label.setText(f"{round(scale * 100)}%")

    def _list_context_menu(self, pos) -> None:
        menu = self._build_list_menu(self._list.itemAt(pos))
        menu.exec(self._list.viewport().mapToGlobal(pos))

    def _build_list_menu(self, item) -> QMenu:
        if item is not None and not item.isSelected():
            self._list.clearSelection()
            item.setSelected(True)
        menu = QMenu(self)
        act_copy = menu.addAction(icon("copy"), "Copy edits")
        act_copy.setEnabled(self._path is not None)
        act_copy.triggered.connect(self._copy_edits)
        targets = self._list.selected_paths() or ([self._path] if self._path else [])
        act_paste = menu.addAction(icon("clipboard"), "Paste edits")
        act_paste.setEnabled(self._copied is not None and bool(targets))
        act_paste.triggered.connect(self._paste_edits)
        act_apply = menu.addAction("Apply edits to selected…")
        act_apply.setEnabled(self._path is not None)
        act_apply.triggered.connect(self._apply_to_selected)
        act_reveal = menu.addAction(icon("folder-open"), "Show in file manager")
        act_reveal.setEnabled(item is not None)
        if item is not None:
            act_reveal.triggered.connect(
                lambda _=False, p=item.data(Qt.ItemDataRole.UserRole): self._reveal_path(p)
            )
        act_open_ext = menu.addAction(icon("arrow-forward-up"), "Open with external editor")
        act_open_ext.setEnabled(item is not None)
        if item is not None:
            act_open_ext.triggered.connect(
                lambda _=False, p=item.data(Qt.ItemDataRole.UserRole): self._open_with_external(p)
            )
        return menu

    def _reveal_current(self) -> None:
        self._reveal_path(self._path)

    def _reveal_path(self, path) -> None:
        if path is None:
            self.statusBar().showMessage("no image to show in the file manager", 4000)
            return
        try:
            filemgr.reveal(path)
        except filemgr.RevealError as exc:
            self.statusBar().showMessage(str(exc), 8000)

    def _open_external_current(self) -> None:
        self._open_with_external(self._path)

    def _open_with_external(self, path) -> None:
        if path is None:
            self.statusBar().showMessage("no image to open", 4000)
            return
        editor = external_editor.load_editor()
        saved = external_editor.saved_editor()
        if saved is not None and editor is None:
            self.statusBar().showMessage(
                f"external editor {saved} no longer exists; using the system default", 8000
            )
        try:
            external_editor.open_with_editor(path, editor=editor)
        except external_editor.ExternalEditorError as exc:
            self.statusBar().showMessage(str(exc), 8000)

    def _choose_external_editor(self) -> None:
        if sys.platform == "win32":
            filter_ = "Programs (*.exe);;All files (*)"
        else:
            filter_ = "All files (*)"
        path, _sel = QFileDialog.getOpenFileName(self, "Choose external editor", "", filter_)
        if not path:
            return
        p = Path(path)
        if not p.is_file() or (sys.platform != "win32" and not os.access(p, os.X_OK)):
            self.statusBar().showMessage(f"{p} is not an executable program", 8000)
            return
        external_editor.save_editor(p)
        self._update_editor_actions()

    def _reset_external_editor(self) -> None:
        external_editor.clear_editor()
        self._update_editor_actions()
        self.statusBar().showMessage("external editor reset to the system default", 4000)

    def _update_editor_actions(self) -> None:
        self._act_reset_editor.setEnabled(external_editor.saved_editor() is not None)

    # -- image lifecycle ---------------------------------------------------------------
    def _selection_changed(self) -> None:
        paths = self._list.selected_paths()
        if paths and paths[0] != self._path:
            self.open_image(paths[0])

    def open_image(self, path: str) -> None:
        self._compare_stop()
        self._path = path
        self._file_stamp = self._stamp_of(path)
        edits, fav, warn = load_full(path)
        self._favorite = fav
        self._update_favorite_action()
        if warn:
            self.statusBar().showMessage(warn, 8000)
        stack = self._stacks.get(path)
        if stack is None:
            stack = UndoStack()
            stack.seed(edits)
            self._stacks[path] = stack
        self._edits = stack.current
        self._preview.load(path)
        # Push the new image's edits into the preview, or the proxy renders
        # through the previous image's edits until the next edit action.
        self._preview.set_edits(self._edits)
        self._update_number()
        self._update_info_bar()
        self._refresh_edit_ui()

    def _current_stack(self) -> UndoStack | None:
        if self._path is None:
            return None
        return self._stacks.get(self._path)

    @staticmethod
    def _stamp_of(path: str) -> tuple[int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def changeEvent(self, event) -> None:
        # An external editor may have saved over the current image while the
        # window was away: reload when the file changed on disk. Platforms
        # disagree on how activation is reported: some send WindowActivate,
        # some X11 sessions only send ActivationChange -- which fires on
        # deactivation too, hence the isActiveWindow() guard. Both paths are
        # idempotent via the stamp.
        if event.type() == QEvent.Type.WindowActivate or (
            event.type() == QEvent.Type.ActivationChange and self.isActiveWindow()
        ):
            self._reload_if_changed()
        super().changeEvent(event)

    def _reload_if_changed(self) -> None:
        if self._path is None:
            return
        stamp = self._stamp_of(self._path)
        if stamp is None or stamp == self._file_stamp:
            return  # gone or untouched: nothing to reload
        self.open_image(self._path)  # re-stamps and keeps sidecar edits
        # The editor may still have been mid-write when we stamped and
        # loaded: if the file changed again during the load, reload once
        # more. An editor still writing converges on the next activation.
        after = self._stamp_of(self._path)
        if after is not None and after != self._file_stamp:
            self.open_image(self._path)

    # -- edit actions --------------------------------------------------------------------
    def _step_exposure(self, n: int) -> None:
        self._commit(self._edits.with_exposure_steps(n))

    def _step_temperature(self, n: int) -> None:
        self._commit(self._edits.with_temperature_steps(n))

    def _step_tint(self, n: int) -> None:
        self._commit(self._edits.with_tint_steps(n))

    def _step_contrast(self, n: int) -> None:
        self._commit(self._edits.with_contrast_steps(n))

    def _step_shadows(self, n: int) -> None:
        self._commit(self._edits.with_shadows_steps(n))

    def _step_saturation(self, n: int) -> None:
        self._commit(self._edits.with_saturation_steps(n))

    def _nav(self, delta: int) -> None:
        """Left/Right navigation with wrap at both ends."""
        n = self._list.count()
        if n == 0:
            return
        # Anchor to the displayed image, not currentRow(): after a Ctrl+click
        # multi-select they diverge -- the viewer shows the first-selected row
        # (_selection_changed opens paths[0]) while currentRow() is the
        # last-clicked one -- so Right/Left must step from what is on screen.
        row = self._list.row_of(self._path)
        if row is None:
            row = self._list.currentRow()
        if row < 0:
            row = 0
        new_row = (row + delta) % n
        self._list.select_row(new_row)
        path = self._list.path_of(new_row)
        if path is not None and path != self._path:
            self.open_image(path)
        else:
            self._update_number()

    def _toggle_sort(self, checked: bool) -> None:
        QSettings().setValue(SORT_BY_FILENAME_KEY, checked)
        if self._scan_dir is not None:
            self._list.reapply_sort()

    def _set_theme(self, theme: str) -> None:
        """View > Theme selection: apply, persist, and re-check the menu."""
        self._theme = theme
        apply_theme(QApplication.instance(), theme)
        if not save_theme(theme):
            # The settings backend denied the write (e.g. a policy blocking
            # registry writes for this process). Surface it where the user
            # can see it: stderr is invisible under pythonw.
            self.statusBar().showMessage(
                "Theme applied, but not persisted: the settings backend "
                "denied the write; it will reset on restart.",
                15000,
            )
        self._update_theme_actions()

    def _update_theme_actions(self) -> None:
        # Clicking a checkable action auto-toggles it, so the checked state
        # is always re-derived from self._theme here.
        for name, act in self._theme_actions.items():
            act.setChecked(name == self._theme)

    def _about_box(self) -> QMessageBox:
        msg = QMessageBox(self)
        msg.setWindowTitle("About Shutterbox")
        msg.setIconPixmap(icon("camera-vintage").pixmap(64, 64))
        msg.setText(
            "Shutterbox — cull and edit JPEG libraries.\n"
            "Edits are stored as v2 sidecars next to each JPEG."
        )
        msg.setStandardButtons(QMessageBox.StandardButton.Close)
        return msg

    def _about(self) -> None:
        self._before_modal()
        self._about_box().exec()

    def _update_number(self) -> None:
        vis = self._list.visible_paths()
        row = vis.index(self._path) if self._path in vis else -1
        self._lbl_num.setText(f"{row + 1}/{len(vis)}" if vis else "–/–")

    def _rotate(self, direction: str) -> None:
        """Rotate the current image one quarter-turn.

        The Orientation tag is composed on disk; pixels are untouched.
        The preview re-decodes under the new tag and the row's thumbnail is
        dropped and re-fetched. Failures report on the status bar and change
        nothing.
        """
        if self._path is None:
            return
        try:
            rotate.rotate_file(self._path, direction)
        except rotate.RotateError as exc:
            self.statusBar().showMessage(str(exc), 8000)
            return
        # rotation rewrote the file; refresh the stamp so _reload_if_changed
        # does not treat our own write as an external change
        self._file_stamp = self._stamp_of(self._path)
        self._preview.load(self._path)
        self._preview.set_edits(self._edits)
        self._list.invalidate_thumb(self._path)

    def _commit(self, edits: Edits) -> None:
        stack = self._current_stack()
        if stack is None:
            return
        stack.push(edits)
        self._edits = stack.current
        self._persist()
        self._refresh_edit_ui()

    def _persist(self) -> None:
        if self._path is None:
            return
        try:
            save_sidecar(self._path, self._edits, self._favorite)
        except OSError as exc:
            # e.g. the folder disappeared underneath the app; the edit still
            # applies in-session, but the user must hear about the write.
            self.statusBar().showMessage(
                f"could not write sidecar for {Path(self._path).name}: {exc}", 8000
            )
        self._list.refresh_marker(self._path)
        self._preview.set_edits(self._edits)

    def undo(self) -> None:
        stack = self._current_stack()
        if stack is None or not stack.can_undo:
            return
        self._edits = stack.undo()
        self._persist()
        self._refresh_edit_ui()

    def redo(self) -> None:
        stack = self._current_stack()
        if stack is None or not stack.can_redo:
            return
        self._edits = stack.redo()
        self._persist()
        self._refresh_edit_ui()

    def _apply_edits_to_targets(self, targets: list[str], edits: Edits) -> int:
        """Push ``edits`` onto each target's stack and write its sidecar.

        One undo entry and one sidecar write per target; per-target failures
        are counted and the loop continues (paste-style counting). Returns
        the number of targets written.
        """
        failed = 0
        for target in targets:
            stack = self._stacks.get(target)
            if stack is None:
                edits_t, _fav, _warn = load_full(target)
                stack = UndoStack()
                stack.seed(edits_t)
                self._stacks[target] = stack
            # The list's in-memory set is the single favorite source for the
            # whole batch (open_directory and refresh_marker keep it current),
            # so every target's star follows the same freshness rule.
            fav_t = self._list.is_favorite(target)
            stack.push(edits)
            try:
                save_sidecar(target, stack.current, fav_t)
            except OSError:
                failed += 1
            self._list.refresh_marker(target)
            if target == self._path:
                self._edits = stack.current
                self._preview.set_edits(self._edits)
        if self._path in targets:
            self._refresh_edit_ui()
        return len(targets) - failed

    def reset_edits(self) -> None:
        """Reset the selection (or the current image alone) to default edits.

        Batch over the selection with per-target undo and sidecar writes;
        rotation lives in the EXIF tag and is excluded.
        """
        targets = self._list.selected_paths() or ([self._path] if self._path else [])
        if not targets:
            return
        ok = self._apply_edits_to_targets(targets, DEFAULT_EDITS)
        self.statusBar().showMessage(
            self._count_message(ok, len(targets), "reset edits on"), 6000
        )

    def _count_message(self, ok: int, total: int, verb: str) -> str:
        msg = f"{verb} {ok} image{'' if ok == 1 else 's'}"
        if ok < total:
            msg += f"; {total - ok} failed"
        return msg

    def _apply_to_selected(self) -> None:
        """Push the current image's edits onto every other selected image."""
        if self._path is None:
            return
        targets = [t for t in self._list.selected_paths() if t != self._path]
        if not targets:
            self.statusBar().showMessage(
                "apply to selected: select other images first", 5000
            )
            return
        ok = self._apply_edits_to_targets(targets, self._edits)
        self.statusBar().showMessage(
            self._count_message(ok, len(targets), "applied edits to"), 6000
        )

    # -- auto white balance and hold-to-compare --------------------------------
    def _apply_auto_wb(self) -> None:
        if self._path is None:
            return
        frame = self._preview.analysis_frame()
        if frame is None:
            self.statusBar().showMessage(
                "auto white balance: image still loading", 5000
            )
            return
        gains, kept = auto_wb(frame)
        if gains is None:
            self.statusBar().showMessage(
                "auto white balance: no usable pixels in this frame", 8000
            )
            return
        self._commit(
            dataclasses.replace(
                self._edits,
                wb_gain=(float(gains[0]), float(gains[1]), float(gains[2])),
            )
        )
        self.statusBar().showMessage(f"auto white balance: {kept} pixels kept", 8000)

    def _compare_start(self) -> None:
        if self._compare_active or self._path is None:
            return
        if self._preview.set_compare(True):
            self._compare_active = True

    def _compare_stop(self) -> None:
        if not self._compare_active:
            return
        self._compare_active = False
        self._preview.set_compare(False)

    def _release_toolbar_focus(self) -> None:
        """A toolbar button must not keep focus after activation, or the
        next Space would re-activate it instead of comparing."""
        fw = QApplication.focusWidget()
        if fw is not None and self._tb.isAncestorOf(fw):
            self._preview.setFocus(Qt.OtherFocusReason)

    def eventFilter(self, obj, event):  # noqa: N802
        row = self._row_reset.get(obj)
        if (
            row is not None
            and event.type() == QEvent.MouseButtonPress
            and event.button() == Qt.LeftButton
        ):
            self._reset_row(row)
            return True
        if event.type() in (
            QEvent.ShortcutOverride,
            QEvent.KeyPress,
            QEvent.KeyRelease,
        ) and event.key() == Qt.Key_Space:
            if QApplication.activeModalWidget() is not None:
                return super().eventFilter(obj, event)  # the dialog owns Space
            if event.type() == QEvent.ShortcutOverride:
                fw = QApplication.focusWidget()
                if not isinstance(fw, (QLineEdit, QAbstractSpinBox)):
                    event.accept()  # the compare shortcut owns the key press
            elif event.type() == QEvent.KeyPress:
                fw = QApplication.focusWidget()
                if isinstance(fw, (QLineEdit, QAbstractSpinBox)):
                    return False  # the widget types a space
                if event.isAutoRepeat():
                    return True  # one press and one release per hold
                # the filter owns the gesture; consuming the press keeps a
                # focused list from page-downing underneath the compare.
                self._compare_start()
                return self._compare_active
            elif self._compare_active:
                if event.isAutoRepeat():
                    return True  # one press and one release per hold
                self._compare_stop()
                return True
        return super().eventFilter(obj, event)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if not self._compare_hooked:
            self._compare_hooked = True
            handle = self.windowHandle()
            if handle is not None:
                # losing activation (alt-tab, dialog taking over) can swallow
                # the KeyRelease of a held Space; reset compare instead.
                handle.activeChanged.connect(self._on_active_changed)

    def _on_active_changed(self) -> None:
        handle = self.windowHandle()
        if handle is not None and not handle.isActive():
            self._compare_stop()

    def _before_modal(self) -> None:
        """A modal dialog can swallow the KeyRelease of a held Space."""
        self._compare_stop()

    # -- picker ----------------------------------------------------------------------------
    def _toggle_picker(self) -> None:
        on = self._act_picker.isChecked()
        self._preview.set_picker(on)
        if on:
            self.statusBar().showMessage(
                "picker: click a patch to neutralise (Esc cancels)", 6000
            )

    def _cancel_picker(self) -> None:
        if QApplication.activeModalWidget() is not None:
            return  # Esc belongs to an open dialog (e.g. the export dialog)
        if self._act_picker.isChecked():
            self._act_picker.setChecked(False)
            self._toggle_picker()

    def _on_picker_clicked(self, x: int, y: int) -> None:
        lin = self._preview.linear_full()
        if lin is None:
            # may have been culled by a deep zoom-out: restart the decode so
            # the "pick again shortly" promise actually resolves
            self._preview.redecode_full()
            self.statusBar().showMessage("full-res still rendering; pick again shortly", 5000)
            return
        h, w = lin.shape[:2]
        y0, y1 = max(0, y - 2), min(h, y + 3)
        x0, x1 = max(0, x - 2), min(w, x + 3)
        patch = lin[y0:y1, x0:x1]
        if patch.size == 0:
            return
        mean = patch.reshape(-1, 3).mean(axis=0)
        # gains_from_mean returns None for non-finite or degenerate means;
        # it never raises, so there is nothing to catch here
        gains = gains_from_mean(mean)
        if gains is None:
            self.statusBar().showMessage("cannot sample that patch", 5000)
            return
        if deviation_from_neutral(mean) <= 0.01:
            self.statusBar().showMessage(f"patch already neutral at {x},{y}", 6000)
            return
        new = dataclasses.replace(self._edits, wb_gain=tuple(gains))
        self._commit(new)  # exact gains as ONE undo step
        k, tint = new.temperature_k, new.tint  # display-only readout
        srgb = (np.clip(linear_to_srgb(mean.reshape(1, 1, 3)), 0, 1) * 255).astype(np.uint8)[0, 0]
        pm = QPixmap(16, 16)
        pm.fill(QColor(int(srgb[0]), int(srgb[1]), int(srgb[2])))
        self._swatch.setPixmap(pm)
        self._swatch.show()
        msg = f"patch {x},{y} → {k} K, tint {tint:+d}"
        if self._preview.scale_factor() < 1.0:
            msg += " — zoom in for precise sampling"
        self.statusBar().showMessage(msg, 8000)

    # -- copy / paste edits ------------------------------------------------------------------
    def _copy_edits(self) -> None:
        if self._path is None:
            return
        self._copied = self._edits
        self.statusBar().showMessage("copied edits", 4000)
        self._refresh_edit_ui()

    def _paste_edits(self) -> None:
        if self._copied is None:
            return
        targets = self._list.selected_paths() or ([self._path] if self._path else [])
        if not targets:
            return
        ok = self._apply_edits_to_targets(targets, self._copied)
        self.statusBar().showMessage(
            self._count_message(ok, len(targets), "pasted edits onto"), 6000
        )

    # -- delete ---------------------------------------------------------------------------------
    def _delete_selected(self) -> None:
        targets = self._list.selected_paths() or ([self._path] if self._path else [])
        if not targets:
            self.statusBar().showMessage("nothing to delete", 5000)
            return
        row = max(0, self._list.currentRow())
        jobs: list[Path] = []
        for target in targets:
            jobs.append(Path(target))
            side = sidecar_path(target)
            if side.exists():
                jobs.append(side)
        try:
            trash_paths(jobs, self._trash_root)
        except TrashError as exc:
            # Files moved before the failure are gone from disk; resync the
            # list so no phantom entries survive the error.
            if self._scan_dir is not None:
                self.open_directory(self._scan_dir)
                if self._path is not None and not Path(self._path).exists():
                    self._after_removal(0)
            self.statusBar().showMessage(f"delete failed: {exc}", 8000)
            return
        self._list.remove_paths(targets)
        for target in targets:
            self._stacks.pop(target, None)
        if len(targets) == 1:
            self.statusBar().showMessage(
                f"Moved {Path(targets[0]).name} to trash", 6000
            )
        else:
            self.statusBar().showMessage(
                f"Moved {len(targets)} images to trash", 6000
            )
        self._after_removal(row)

    def _after_removal(self, row: int) -> None:
        """Select the successor of a removed row, or clear the preview."""
        if self._list.count():
            self._list.select_row(min(row, self._list.count() - 1))
            # takeItem() of the current item can leave the current row without
            # a selection-changed signal; open the successor explicitly, but
            # skip when the signal already opened it (else every delete
            # double-loads the sidecar and kicks off a second preview decode).
            sel = self._list.selected_paths()
            if sel and sel[0] != self._path:
                self.open_image(sel[0])
        else:
            self._clear_current()

    def _clear_current(self) -> None:
        self._path = None
        self._file_stamp = None
        self._edits = Edits()
        self._preview.clear()
        self._swatch.hide()
        self._update_number()
        self._update_info_bar()
        self._refresh_edit_ui()

    # -- export --------------------------------------------------------------------------------
    def _export_all(self) -> None:
        """Batch-export every JPEG in the scanned folder with current opts."""
        if self._export_running:
            return
        targets = self._list.all_paths()
        if not targets:
            self.statusBar().showMessage("export all: no images in the folder", 5000)
            return
        self._before_modal()
        dlg = ExportDialog(targets[0], self)
        dlg.setWindowTitle(f"Export {len(targets)} images…")
        if dlg.exec() != QDialog.Accepted:
            return
        opts = dlg.values()
        dlg.remember_destination()
        self._start_export_batch(targets, opts)

    def _export_selected(self) -> None:
        if self._export_running:
            return
        targets = self._list.selected_paths()
        if not targets:
            self.statusBar().showMessage("export selected: nothing selected", 5000)
            return
        self._before_modal()
        dlg = ExportDialog(targets[0], self)
        dlg.setWindowTitle(
            f"Export {len(targets)} image{'s' if len(targets) != 1 else ''}…"
        )
        if dlg.exec() != QDialog.Accepted:
            return
        opts = dlg.values()
        dlg.remember_destination()
        self._start_export_batch(targets, opts)

    def _export_precheck(self, dst: Path) -> str | None:
        """Pre-write checks for a batch export; None when all pass."""
        if not exporter.exiftool_available():
            return "exiftool not found on PATH: export is unavailable"
        try:
            dst.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return f"cannot create destination {dst}: {exc}"
        if not os.access(dst, os.W_OK):
            return f"destination not writable: {dst}"
        return None

    def _start_export_batch(self, targets: list[str], opts: dict) -> None:
        problem = self._export_precheck(Path(opts["dst_dir"]))
        if problem is not None:
            QMessageBox.critical(self, "Export failed", problem)
            self.statusBar().showMessage(problem, 8000)
            return
        self._export_running = True
        self._act_export.setEnabled(False)
        self._act_export_sel.setEnabled(False)
        self._export_bar.setMaximum(len(targets))
        self._export_bar.setValue(0)
        self._export_bar.setVisible(True)
        self._export_cancel.setEnabled(True)
        self._export_cancel.setVisible(True)
        self._export_batch_signals = _ExportBatchSignals()
        self._export_batch_signals.file_done.connect(self._on_export_file_done)
        self._export_batch_signals.file_failed.connect(self._on_export_file_failed)
        self._export_opts = opts
        self._export_progress_history = [(0, len(targets))]
        self._export_agg = {
            "targets": list(targets),
            "results": [None] * len(targets),
            "dispatched": [],
            "inflight": 0,
            "next": 0,
            "total": len(targets),
        }
        self._dispatch_exports()

    def _dispatch_exports(self) -> None:
        """Dispatch undispatched files in list order while a slot is free.

        The dispatch window keeps concurrency at or below the pool cap and
        makes the iteration order exactly the active list selection order.
        """
        agg = self._export_agg
        cap = self._export_pool.maxThreadCount()
        while agg["inflight"] < cap and agg["next"] < agg["total"]:
            i = agg["next"]
            agg["next"] += 1
            agg["inflight"] += 1
            agg["dispatched"].append(agg["targets"][i])
            self._export_pool.start(
                _ExportFileJob(
                    agg["targets"][i], i, self._export_opts, self._export_batch_signals
                )
            )

    def _on_export_file_done(self, index, src, out, warning) -> None:
        self._export_agg["results"][index] = ("ok", str(out), warning)
        self._export_tick()

    def _on_export_file_failed(self, index, src, err) -> None:
        self._export_agg["results"][index] = ("fail", (Path(src).name, str(err)))
        self._export_tick()

    def _export_tick(self) -> None:
        agg = self._export_agg
        agg["inflight"] -= 1
        done = sum(1 for r in agg["results"] if r is not None)
        self._on_export_progress(done, agg["total"])
        if done < agg["total"]:
            self._dispatch_exports()
            return
        results = agg["results"]
        cancelled = [
            r[1] for r in results if r[0] == "fail" and r[1][1] == "cancelled"
        ]
        self._on_batch_finished(
            {
                "ok": [r[1] for r in results if r[0] == "ok"],
                "failures": [
                    r[1] for r in results if r[0] == "fail" and r[1][1] != "cancelled"
                ],
                "cancelled": cancelled,
                "warnings": [r[2] for r in results if r[0] == "ok" and r[2]],
            }
        )

    def _on_export_progress(self, done: int, total: int) -> None:
        self._export_progress = (done, total)
        self._export_progress_history.append((done, total))
        self._export_bar.setValue(done)

    def _cancel_exports(self) -> None:
        """Queued files abort at start; in-flight files finish."""
        if self._export_batch_signals is not None:
            self._export_batch_signals.cancelled = True
        self._export_cancel.setEnabled(False)

    def _on_batch_finished(self, report: dict) -> None:
        self._export_running = False
        self._export_batch_signals = None
        self._export_bar.hide()
        self._export_cancel.hide()
        self._refresh_edit_ui()
        self._export_summary(report)
        ok = report["ok"]
        if self._scan_dir is not None and any(
            Path(p).parent == self._scan_dir for p in ok
        ):
            self.open_directory(self._scan_dir)
            self.statusBar().showMessage(
                "exports landed in the scanned folder; list refreshed", 8000
            )

    def _export_summary(self, report: dict) -> None:
        ok, failures = report["ok"], report["failures"]
        cancelled = report.get("cancelled", [])
        warnings = report.get("warnings", [])
        total = len(ok) + len(failures) + len(cancelled)
        lines = [f"Exported {len(ok)} of {total} images."]
        if cancelled:
            lines.append(f"{len(cancelled)} cancelled.")
        if warnings:
            lines.append(
                f"{len(warnings)} file(s) had an unreadable sidecar and were "
                "exported without edits."
            )
        if failures:
            name, err = failures[0]
            lines.append(f"First error: {name}: {err}")
        QMessageBox.information(
            self, "Export summary", "\n".join(lines)
        )

    # -- UI state -------------------------------------------------------------------------------
    def _refresh_edit_ui(self) -> None:
        has_img = self._path is not None
        stack = self._current_stack()
        self._lbl_ev.setText(_fmt_val(self._edits.exposure_ev, "EV", 2))
        delta = self._edits.temperature_k - K_DEFAULT
        self._lbl_k.setText(f"{delta:+d} K" if delta else "0 K")
        self._lbl_tint.setText(_fmt_val(self._edits.tint, ""))
        self._lbl_c.setText(_fmt_val(self._edits.contrast, ""))
        self._lbl_s.setText(_fmt_val(self._edits.shadows, ""))
        self._lbl_sat.setText(_fmt_val(self._edits.saturation, ""))
        for act in (
            self._act_ev_minus,
            self._act_ev_plus,
            self._act_k_minus,
            self._act_k_plus,
            self._act_t_minus,
            self._act_t_plus,
            self._act_c_minus,
            self._act_c_plus,
            self._act_s_minus,
            self._act_s_plus,
            self._act_sat_minus,
            self._act_sat_plus,
            self._act_picker,
            self._act_copy,
            self._act_protect,
        ):
            act.setEnabled(has_img)
        self._act_protect.setChecked(self._edits.protect_knee is not None)
        self._act_export.setEnabled(
            bool(self._list.visible_paths()) and not self._export_running
        )
        self._act_export_sel.setEnabled(
            bool(self._list.selected_paths()) and not self._export_running
        )
        self._act_undo.setEnabled(stack is not None and stack.can_undo)
        self._act_redo.setEnabled(stack is not None and stack.can_redo)
        self._act_reset.setEnabled(has_img and not self._edits.is_default())
        targets = self._list.selected_paths() or ([self._path] if has_img else [])
        self._act_paste.setEnabled(self._copied is not None and bool(targets))
