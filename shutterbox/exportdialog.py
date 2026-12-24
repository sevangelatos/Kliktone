"""Export dialog: format, quality, downscale + presets, destination.

Defaults switch quality with format (JPEG 90 / HEIC 50). The destination
folder is remembered per photo directory (and globally as a fallback); the
initial value falls back to ``<photo-dir>/exports/``. Presets set the
"largest side" cap; Original disables downscaling. Passthrough copies
unedited JPEGs byte-for-byte instead of re-encoding; it is remembered in
QSettings and disabled by HEIC output or downscale. Overwrite replaces an
existing destination file instead of adding a -2, -3, ... suffix.
"""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .exporter import PRESET_CAPS

_LAST_DIR_KEY = "export/last_dir"
_PASSTHROUGH_KEY = "export/passthrough"
_PER_DIR_KEY = "export/per_dir"
_PRESET_NAMES = ("Original", "6000", "4096", "2048", "1024", "Custom")


def _load_per_dir() -> dict:
    """Per-photo-directory export folders remembered from past exports.

    Stored as a JSON ``{photo_dir: export_dir}`` map so the dialog can
    pre-fill the destination with the folder this photo's directory was
    last exported to, rather than always reusing the global last folder.
    """
    raw = QSettings().value(_PER_DIR_KEY, "")
    if not raw:
        return {}
    try:
        data = json.loads(str(raw))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_per_dir(mapping: dict) -> None:
    QSettings().setValue(_PER_DIR_KEY, json.dumps(mapping))


class ExportDialog(QDialog):
    def __init__(self, src: str | Path, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Export {Path(src).name}")
        self._src = Path(src)
        self._photo_dir = self._src.parent

        self._rb_jpeg = QRadioButton("JPEG")
        self._rb_heic = QRadioButton("HEIC")
        self._rb_jpeg.setChecked(True)
        fmt_group = QButtonGroup(self)
        fmt_group.addButton(self._rb_jpeg)
        fmt_group.addButton(self._rb_heic)
        fmt_row = QWidget()
        fl = QHBoxLayout(fmt_row)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.addWidget(self._rb_jpeg)
        fl.addWidget(self._rb_heic)
        fl.addStretch(1)

        self._quality = QSpinBox()
        self._quality.setRange(1, 100)
        self._quality.setValue(90)

        self._downscale = QCheckBox("Downscale")
        self._cap = QSpinBox()
        self._cap.setRange(100, 30000)
        self._cap.setValue(2048)
        self._cap.setEnabled(False)
        self._presets = QComboBox()
        self._presets.addItems(list(_PRESET_NAMES))
        self._presets.setCurrentText("Original")
        self._presets.setEnabled(False)
        self._downscale.toggled.connect(self._on_downscale_toggled)
        self._cap.valueChanged.connect(self._on_cap_changed)
        self._presets.currentTextChanged.connect(self._on_preset_changed)

        down_row = QWidget()
        dl = QHBoxLayout(down_row)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.addWidget(self._downscale)
        dl.addWidget(QLabel("largest side ≤"))
        dl.addWidget(self._cap)
        dl.addWidget(self._presets)
        dl.addStretch(1)

        # Byte-for-byte copy for unedited JPEGs; remembered between exports.
        self._passthrough = QCheckBox("Passthrough (copy unedited JPEGs)")
        self._passthrough.setChecked(
            str(QSettings().value(_PASSTHROUGH_KEY, False)).lower()
            in ("true", "1", "yes", "on")
        )

        # Replace an existing destination file instead of suffixing it. A
        # per-dialog choice: not persisted, so each export re-confirms.
        self._overwrite = QCheckBox("Overwrite existing files")
        self._overwrite.setToolTip(
            "Replace a file of the same name already in the destination "
            "folder instead of saving this export as 'name-2', 'name-3', ..."
        )

        self._dest = QLineEdit()
        self._dest.setText(self._default_dest())
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._on_browse)
        dest_row = QWidget()
        dr = QHBoxLayout(dest_row)
        dr.setContentsMargins(0, 0, 0, 0)
        dr.addWidget(self._dest)
        dr.addWidget(browse)

        self._rb_jpeg.toggled.connect(self._on_format_changed)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        form = QFormLayout()
        form.addRow("Format:", fmt_row)
        form.addRow("Quality:", self._quality)
        form.addRow("Downscale:", down_row)
        form.addRow("", self._passthrough)
        form.addRow("", self._overwrite)
        form.addRow("Destination:", dest_row)

        outer = QVBoxLayout(self)
        outer.addLayout(form)
        outer.addWidget(buttons)

        self._apply_passthrough_compatibility()

    # -- handlers ---------------------------------------------------------------
    def _on_format_changed(self) -> None:
        self._quality.setValue(50 if self._rb_heic.isChecked() else 90)
        self._apply_passthrough_compatibility()

    def _on_downscale_toggled(self, on: bool) -> None:
        self._cap.setEnabled(on)
        self._presets.setEnabled(on)
        if on and self._presets.currentText() == "Original":
            # "Original" means no downscale; keep label and state consistent
            self._presets.setCurrentText("Custom")
        self._apply_passthrough_compatibility()

    def _on_cap_changed(self, _value: int) -> None:
        if self._presets.currentText() != "Custom":
            self._presets.setCurrentText("Custom")

    def _on_preset_changed(self, name: str) -> None:
        cap = PRESET_CAPS.get(name)
        if cap is None:
            # "Original" means no downscale; "Custom" is the user's own cap
            if name == "Original":
                self._downscale.setChecked(False)
        else:
            if not self._downscale.isChecked():
                self._downscale.setChecked(True)
            self._cap.blockSignals(True)
            self._cap.setValue(cap)
            self._cap.blockSignals(False)

    def _apply_passthrough_compatibility(self) -> None:
        """Passthrough needs the plain JPEG path: HEIC output or the
        downscale pipeline force a re-encode, so un-tick and grey out
        until the state is compatible again. Quality is never disabled -
        edited files in the same batch still encode at that quality."""
        compatible = self._rb_jpeg.isChecked() and not self._downscale.isChecked()
        if not compatible:
            self._passthrough.setChecked(False)
        self._passthrough.setEnabled(compatible)

    def _default_dest(self) -> str:
        """Where the destination field should start.

        Preference order: the folder remembered for THIS photo's directory
        (per-directory memory), then the globally last-used folder, then a
        sensible ``<photo-dir>/exports`` default. A remembered path is only
        reused while it still exists, so a moved or deleted folder falls
        through to the next choice instead of pointing at nothing.
        """
        remembered = _load_per_dir().get(str(self._photo_dir))
        if remembered and Path(remembered).is_dir():
            return str(remembered)
        last = str(QSettings().value(_LAST_DIR_KEY, "") or "")
        if last and Path(last).is_dir():
            return last
        return str(self._photo_dir / "exports")

    def _on_browse(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "Export destination", self._dest.text() or str(self._src.parent)
        )
        if directory:
            self._dest.setText(directory)

    # -- results ------------------------------------------------------------------
    def accept(self) -> None:
        QSettings().setValue(_PASSTHROUGH_KEY, self._passthrough.isChecked())
        super().accept()

    def values(self) -> dict:
        downscale = self._downscale.isChecked()
        # dst falls back the way Browse starts when the field is empty:
        # Path("") would resolve to "." and export into the process CWD
        return {
            "fmt": "HEIC" if self._rb_heic.isChecked() else "JPEG",
            "quality": self._quality.value(),
            "downscale": downscale,
            "cap": self._cap.value() if downscale else None,
            "dst_dir": Path(self._dest.text() or str(self._src.parent)),
            "passthrough": self._passthrough.isChecked(),
            "overwrite": self._overwrite.isChecked(),
        }

    def remember_destination(self) -> None:
        dest = self._dest.text()
        QSettings().setValue(_LAST_DIR_KEY, dest)
        # Remember this folder for THIS photo directory too, so re-opening
        # the same folder restores its own last export destination.
        if dest:
            per_dir = _load_per_dir()
            per_dir[str(self._photo_dir)] = dest
            _save_per_dir(per_dir)
