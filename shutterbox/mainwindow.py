"""Main window: toolbar, image list, preview, status bar and all wiring.

Toolbar: Open folder | exposure -/+ | temperature -/+ | tint -/+ |
Undo / Redo / Reset edits | Picker / Copy / Paste edits | Delete / Export |
collapse panel. Every committed edit pushes one undo snapshot, writes the
sidecar and refreshes list marker + preview. Undo stacks are per image and
session-only, seeded at the sidecar baseline (cross-session undo floor).

Delete moves JPEGs and their sidecars to the freedesktop trash (manual
backend, Probe 1); HEIC twins are never touched. Export renders full-res
with edits on a worker thread and carries metadata via exiftool (Probe 2).
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, QRunnable, QSize, QSettings, Qt, QThreadPool, Signal
from PySide6.QtGui import QAction, QColor, QPixmap, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QToolBar,
    QVBoxLayout,
)

from . import exporter
from .exportdialog import ExportDialog
from .icons import icon
from .imagelist import ImageList
from .pipeline import (
    DEFAULT_EDITS,
    Edits,
    deviation_from_neutral,
    gains_from_mean,
    linear_to_srgb,
)
from .preview import Preview
from .sidecar import load as load_sidecar
from .sidecar import save as save_sidecar
from .sidecar import sidecar_path
from .trash import TrashError, trash_paths
from .undo import UndoStack

LAST_DIR_KEY = "ui/last_dir"


def _fmt_ev(ev: float) -> str:
    return f"{ev:+.2f} EV"


def _fmt_tint(t: int) -> str:
    return f"{t:+d}" if t else "0"


class _ExportSignals(QObject):
    exported = Signal(object, object)  # Path | None, error str | None


class _ExportJob(QRunnable):
    def __init__(self, src: str, opts: dict, signals) -> None:
        super().__init__()
        self._src = src
        self._opts = opts
        self._signals = signals

    def run(self) -> None:
        out = None
        err = None
        try:
            out = exporter.export(
                self._src,
                dst_dir=self._opts["dst_dir"],
                fmt=self._opts["fmt"],
                quality=self._opts["quality"],
                downscale_on=self._opts["downscale"],
                cap=self._opts["cap"],
            )
        except Exception as exc:  # ExportError and anything else
            err = str(exc)
        try:
            self._signals.exported.emit(out, err)
        except RuntimeError:
            pass  # window gone at shutdown


class MainWindow(QMainWindow):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Shutterbox")
        self.resize(1200, 800)

        self._path: str | None = None
        self._scan_dir: Path | None = None
        self._edits = Edits()
        self._stacks: dict[str, UndoStack] = {}
        self._copied: Edits | None = None
        self._trash_root: Path | None = None  # tests override
        self._export_running = False
        self._export_signals = None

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

        self._act_picker = self._action("color-picker", "Picker (P)", self._toggle_picker)
        self._act_picker.setCheckable(True)
        self._act_picker.setShortcut("P")
        self._act_copy = self._action("copy", "Copy edits", self._copy_edits)
        self._act_paste = self._action("clipboard", "Paste edits", self._paste_edits)
        tb.addActions([self._act_picker, self._act_copy, self._act_paste])
        tb.addSeparator()

        self._act_delete = self._action("trash", "Delete to trash (Del)", self._delete_selected)
        self._act_delete.setShortcut("Delete")
        self._act_export = self._action("share", "Export… (Ctrl+E)", self._export_current)
        self._act_export.setShortcut("Ctrl+E")
        tb.addActions([self._act_delete, self._act_export])
        tb.addSeparator()

        self._act_collapse = self._action(
            "layout-sidebar", "Collapse panel (Ctrl+B)", self._toggle_panel
        )
        self._act_collapse.setShortcut("Ctrl+B")
        self._act_collapse.setCheckable(True)
        tb.addAction(self._act_collapse)

        esc = QShortcut(QKeySequence(Qt.Key_Escape), self)
        esc.activated.connect(self._cancel_picker)

        self._zoom_label = QLabel("100%")
        self._swatch = QLabel()
        self._swatch.hide()
        sb = self.statusBar()
        sb.addPermanentWidget(self._swatch)
        sb.addPermanentWidget(self._zoom_label)

        self._list.itemSelectionChanged.connect(self._selection_changed)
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
        self._scan_dir = Path(directory)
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

    def _list_context_menu(self, pos) -> None:
        item = self._list.itemAt(pos)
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
        menu.exec(self._list.viewport().mapToGlobal(pos))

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
        stack = self._stacks.get(path)
        if stack is None:
            stack = UndoStack()
            stack.seed(edits)
            self._stacks[path] = stack
        self._edits = stack.current
        self._preview.load(path)
        self._refresh_edit_ui()

    def _current_stack(self) -> UndoStack | None:
        if self._path is None:
            return None
        return self._stacks.get(self._path)

    # -- edit actions --------------------------------------------------------------------
    def _step_exposure(self, n: int) -> None:
        self._commit(self._edits.with_exposure_steps(n))

    def _step_temperature(self, n: int) -> None:
        self._commit(self._edits.with_temperature_steps(n))

    def _step_tint(self, n: int) -> None:
        self._commit(self._edits.with_tint_steps(n))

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
            save_sidecar(self._path, self._edits)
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

    def reset_edits(self) -> None:
        self._commit(DEFAULT_EDITS)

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
            self.statusBar().showMessage("full-res still rendering; pick again shortly", 5000)
            return
        h, w = lin.shape[:2]
        y0, y1 = max(0, y - 2), min(h, y + 3)
        x0, x1 = max(0, x - 2), min(w, x + 3)
        patch = lin[y0:y1, x0:x1]
        if patch.size == 0:
            return
        mean = patch.reshape(-1, 3).mean(axis=0)
        try:
            gains = gains_from_mean(mean)
        except ValueError:
            self.statusBar().showMessage("cannot sample that patch", 5000)
            return
        if deviation_from_neutral(mean) <= 0.01:
            self.statusBar().showMessage(f"patch already neutral at {x},{y}", 6000)
            return
        new = dataclasses.replace(self._edits, wb_gain=tuple(gains))
        self._commit(new)  # exact gains as ONE undo step (decision 6)
        k, tint = new.temperature_k, new.tint  # display-only readout (decision 2)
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
        failed = 0
        for target in targets:
            stack = self._stacks.get(target)
            if stack is None:
                edits_t, _warn = load_sidecar(target)
                stack = UndoStack()
                stack.seed(edits_t)
                self._stacks[target] = stack
            stack.push(self._copied)
            try:
                save_sidecar(target, stack.current)
            except OSError:
                failed += 1
            self._list.refresh_marker(target)
            if target == self._path:
                self._edits = stack.current
                self._preview.set_edits(self._edits)
        if failed:
            self.statusBar().showMessage(
                f"Pasted edits; could not write {failed} sidecar(s)", 8000
            )
        else:
            self.statusBar().showMessage(f"Pasted edits to {len(targets)} image(s)", 6000)
        self._refresh_edit_ui()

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
            # a selection-changed signal; open the successor explicitly.
            sel = self._list.selected_paths()
            if sel:
                self.open_image(sel[0])
        else:
            self._path = None
            self._edits = Edits()
            self._preview.clear()
            self._swatch.hide()
            self._refresh_edit_ui()

    # -- export --------------------------------------------------------------------------------
    def _export_current(self) -> None:
        if self._path is None or self._export_running:
            return
        dlg = ExportDialog(self._path, self)
        if dlg.exec() != QDialog.Accepted:
            return
        opts = dlg.values()
        dlg.remember_destination()
        self._export_running = True
        self._act_export.setEnabled(False)
        self._export_signals = _ExportSignals()
        self._export_signals.exported.connect(self._on_exported)
        self.statusBar().showMessage(f"Exporting {Path(self._path).name}…", 5000)
        QThreadPool.globalInstance().start(
            _ExportJob(self._path, opts, self._export_signals)
        )

    def _on_exported(self, out, err) -> None:
        self._export_running = False
        self._act_export.setEnabled(True)
        if err is not None:
            QMessageBox.critical(self, "Export failed", err)
            self.statusBar().showMessage(f"export failed: {err}", 8000)
            return
        self.statusBar().showMessage(f"Exported {Path(out).name}", 6000)
        if self._scan_dir is not None and Path(out).parent == self._scan_dir:
            self.open_directory(self._scan_dir)
            self.statusBar().showMessage(
                f"Exported {Path(out).name} into the scanned folder; list refreshed", 8000
            )

    # -- UI state -------------------------------------------------------------------------------
    def _refresh_edit_ui(self) -> None:
        has_img = self._path is not None
        stack = self._current_stack()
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
            self._act_picker,
            self._act_copy,
        ):
            act.setEnabled(has_img)
        self._act_export.setEnabled(has_img and not self._export_running)
        self._act_undo.setEnabled(stack is not None and stack.can_undo)
        self._act_redo.setEnabled(stack is not None and stack.can_redo)
        self._act_reset.setEnabled(has_img and not self._edits.is_default())
        targets = self._list.selected_paths() or ([self._path] if has_img else [])
        self._act_paste.setEnabled(self._copied is not None and bool(targets))
