"""Main window: toolbar, image list, preview, status bar and all wiring.

Toolbar (plan Rev 4): Open folder | exposure -/+ | temperature -/+ |
tint -/+ | Undo / Redo / Reset edits | Copy / Paste edits | collapse
panel. Copy/Paste buttons exist with enable-state logic in Stage 2; their
behaviour lands in Stage 3. Every committed edit is written to the file's
sidecar immediately (non-destructive workflow).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, QSettings, Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QToolBar,
    QVBoxLayout,
)

from .icons import icon
from .imagelist import ImageList
from .pipeline import DEFAULT_EDITS, Edits
from .preview import Preview
from .sidecar import load as load_sidecar
from .sidecar import save as save_sidecar
from .undo import UndoStack

LAST_DIR_KEY = "ui/last_dir"


def _fmt_ev(ev: float) -> str:
    return f"{ev:+.2f} EV"


def _fmt_tint(t: int) -> str:
    return f"{t:+d}" if t else "0"


class MainWindow(QMainWindow):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Shutterbox")
        self.resize(1200, 800)

        self._path: str | None = None
        self._edits = Edits()
        self._stack: UndoStack | None = None
        self._copied: Edits | None = None  # behaviour wired in Stage 3

        self._build_ui()
        self._refresh_edit_ui()

    # -- construction ------------------------------------------------------------
    def _build_ui(self) -> None:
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

        self._act_open = self._action("folder-open", "Open folder…", self._on_open_folder)
        tb.addAction(self._act_open)
        tb.addSeparator()

        self._lbl_ev = QLabel(_fmt_ev(0.0))
        self._lbl_k = QLabel("5600 K")
        self._lbl_tint = QLabel(_fmt_tint(0))
        self._act_ev_minus = self._action(
            "minus", "Exposure −⅓ EV", lambda: self._step_exposure(-1)
        )
        self._act_ev_plus = self._action(
            "plus", "Exposure +⅓ EV", lambda: self._step_exposure(1)
        )
        self._add_readout(self._act_ev_minus, self._lbl_ev, self._act_ev_plus)

        self._act_k_minus = self._action(
            "temperature-minus", "Temperature −200 K", lambda: self._step_temperature(-1)
        )
        self._act_k_plus = self._action(
            "temperature-plus", "Temperature +200 K", lambda: self._step_temperature(1)
        )
        self._add_readout(self._act_k_minus, self._lbl_k, self._act_k_plus)

        self._act_t_minus = self._action(
            "droplet-minus", "Tint −10", lambda: self._step_tint(-1)
        )
        self._act_t_plus = self._action(
            "droplet-plus", "Tint +10", lambda: self._step_tint(1)
        )
        self._add_readout(self._act_t_minus, self._lbl_tint, self._act_t_plus)

        tb.addSeparator()
        self._act_undo = self._action("arrow-back-up", "Undo (Ctrl+Z)", self.undo)
        self._act_undo.setShortcuts(["Ctrl+Z"])
        self._act_redo = self._action("arrow-forward-up", "Redo (Ctrl+Shift+Z / Ctrl+Y)", self.redo)
        self._act_redo.setShortcuts(["Ctrl+Shift+Z", "Ctrl+Y"])
        self._act_reset = self._action("refresh", "Reset edits", self.reset_edits)
        tb.addActions([self._act_undo, self._act_redo, self._act_reset])
        tb.addSeparator()

        self._act_copy = self._action("copy", "Copy edits", self._copy_edits)
        self._act_paste = self._action("clipboard", "Paste edits", self._paste_edits)
        tb.addActions([self._act_copy, self._act_paste])
        tb.addSeparator()

        self._act_collapse = self._action(
            "layout-sidebar", "Collapse panel (Ctrl+B)", self._toggle_panel
        )
        self._act_collapse.setShortcut("Ctrl+B")
        self._act_collapse.setCheckable(True)
        tb.addAction(self._act_collapse)

        self._zoom_label = QLabel("100%")
        self.statusBar().addPermanentWidget(self._zoom_label)

        self._list.itemSelectionChanged.connect(self._selection_changed)
        self._preview.zoom_changed.connect(self._on_zoom_changed)
        # window-level so the keys work without focusing the preview first
        for key, slot in (
            ("1", self._preview.set_zoom_100),
            ("0", self._preview.fit_view),
            ("F", self._preview.fit_view),
        ):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(slot)
        self._preview.load_failed.connect(
            lambda p: self.statusBar().showMessage(f"could not load {Path(p).name}", 8000)
        )

    def _action(self, icon_name: str, tooltip: str, slot) -> QAction:
        act = QAction(icon(icon_name), tooltip, self)
        act.triggered.connect(slot)
        return act

    def _add_readout(self, left: QAction, label: QLabel, right: QAction) -> None:
        self._tb.addAction(left)
        self._tb.addWidget(label)
        self._tb.addAction(right)

    # -- toolbar handlers ------------------------------------------------------------
    def _on_open_folder(self) -> None:
        start = ""
        last = QSettings().value(LAST_DIR_KEY, "")
        if last and Path(str(last)).is_dir():
            start = str(last)
        directory = QFileDialog.getExistingDirectory(self, "Open folder", start)
        if directory:
            self.open_directory(directory)

    def open_directory(self, directory: str | Path) -> int:
        try:
            n = self._list.open_directory(directory)
        except OSError as exc:
            self.statusBar().showMessage(f"cannot read {directory}: {exc}", 8000)
            return 0
        QSettings().setValue(LAST_DIR_KEY, str(directory))
        if n == 0:
            self.statusBar().showMessage(f"no JPEGs found in {directory}", 8000)
        else:
            self.statusBar().showMessage(f"{n} JPEGs in {directory}", 8000)
        return n

    def _toggle_panel(self) -> None:
        show = not self._list_panel.isVisible()
        self._list_panel.setVisible(show)
        self._act_collapse.setChecked(not show)

    def _on_zoom_changed(self, scale: float) -> None:
        self._zoom_label.setText(f"{round(scale * 100)}%")

    # -- image lifecycle ---------------------------------------------------------------
    def _selection_changed(self) -> None:
        paths = self._list.selected_paths()
        if paths and paths[0] != self._path:
            self.open_image(paths[0])

    def open_image(self, path: str) -> None:
        self._path = path
        edits, warn = load_sidecar(path)
        if warn:
            self.statusBar().showMessage(warn, 8000)
        self._stack = UndoStack()
        self._stack.seed(edits)
        self._edits = edits
        self._preview.load(path)
        self._refresh_edit_ui()

    # -- edit actions --------------------------------------------------------------------
    def _step_exposure(self, n: int) -> None:
        self._commit(self._edits.with_exposure_steps(n))

    def _step_temperature(self, n: int) -> None:
        self._commit(self._edits.with_temperature_steps(n))

    def _step_tint(self, n: int) -> None:
        self._commit(self._edits.with_tint_steps(n))

    def _commit(self, edits: Edits) -> None:
        if self._stack is None:
            return
        self._stack.push(edits)
        self._edits = self._stack.current
        self._persist()
        self._refresh_edit_ui()

    def _persist(self) -> None:
        if self._path is None:
            return
        save_sidecar(self._path, self._edits)
        self._list.refresh_marker(self._path)
        self._preview.set_edits(self._edits)

    def undo(self) -> None:
        if self._stack is None or not self._stack.can_undo:
            return
        self._edits = self._stack.undo()
        self._persist()
        self._refresh_edit_ui()

    def redo(self) -> None:
        if self._stack is None or not self._stack.can_redo:
            return
        self._edits = self._stack.redo()
        self._persist()
        self._refresh_edit_ui()

    def reset_edits(self) -> None:
        self._commit(DEFAULT_EDITS)

    def _copy_edits(self) -> None:
        # Stage 3: store self._edits into self._copied
        pass

    def _paste_edits(self) -> None:
        # Stage 3: apply self._copied to selection / current image
        pass

    # -- UI state ----------------------------------------------------------------------------
    def _refresh_edit_ui(self) -> None:
        has_img = self._path is not None
        self._lbl_ev.setText(_fmt_ev(self._edits.exposure_ev))
        self._lbl_k.setText(f"{self._edits.temperature_k} K")
        self._lbl_tint.setText(_fmt_tint(self._edits.tint))
        for act in (
            self._act_ev_minus,
            self._act_ev_plus,
            self._act_k_minus,
            self._act_k_plus,
            self._act_t_minus,
            self._act_t_plus,
            self._act_copy,
        ):
            act.setEnabled(has_img)
        self._act_undo.setEnabled(
            has_img and self._stack is not None and self._stack.can_undo
        )
        self._act_redo.setEnabled(
            has_img and self._stack is not None and self._stack.can_redo
        )
        self._act_reset.setEnabled(has_img and not self._edits.is_default())
        targets = self._list.selected_paths() or ([self._path] if has_img else [])
        self._act_paste.setEnabled(self._copied is not None and bool(targets))
