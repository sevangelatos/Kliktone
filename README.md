# Shutterbox

A quick, non-destructive editor for JPEG photo libraries: open a folder,
fix exposure / white balance / tint with slider-step precision, neutralise
casts by clicking a patch, and export upright JPEGs or HEICs with the
original metadata carried over. Nothing is ever written into the source
files: every edit lives in a small sidecar JSON next to the JPEG, and
export renders a copy.

Built with PySide6 (Qt) + NumPy + Pillow/pillow-heif; metadata handling
via `exiftool`.

## Setup

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), and
`exiftool` on `PATH` (needed for export; the app warns at startup when it
is missing).

```sh
uv sync
```

## Run

```sh
uv run shutterbox            # restores the last folder from settings
uv run shutterbox /path/to/photos
```

Headless / CI runs use `QT_QPA_PLATFORM=offscreen`.

## Workflow

1. **Open folder…** — scans the directory (root only, `.jpg`/`.jpeg`,
   case-insensitive, hidden files skipped) in natural order; the folder is
   remembered in QSettings.
2. **Edit** — toolbar readouts with ± buttons:
   - exposure ±⅓ EV (range ±5 EV),
   - temperature ±200 K (2000–10000 K, default 5600 K; higher K = warmer),
   - tint ±10 (−150…+150; > 0 magenta, < 0 green).
   Every commit writes the sidecar and moves one undo snapshot.
3. **Picker** (`P`, or the toolbar button) — crosshair mode; click a
   neutral-ish patch: a 5×5 sample from the full-resolution linear buffer
   is solved for (temperature, tint) in one undo step, the status bar shows
   the sampled patch swatch and the new values. `Esc` cancels. Below 100%
   zoom the status reminds you to zoom in for precise sampling.
4. **Undo / Redo** — `Ctrl+Z`, `Ctrl+Shift+Z` / `Ctrl+Y`, toolbar. Stacks
   are per image and session-only, seeded with the sidecar state at open
   (undo never crosses into an earlier session). *Reset edits* returns to
   defaults as one step.
5. **Copy / Paste edits** — copy stores the current edits in session state;
   paste applies them to every selected image (or the current one when
   nothing is selected), also from the list's context menu.
6. **Delete** (`Delete` or the toolbar button) — moves each selected JPEG
   *and its sidecar* to the freedesktop trash (`~/.local/share/Trash`);
   HEIC siblings are never touched. With nothing selected and nothing open
   the action is a no-op with a status message.
7. **Export** (`Ctrl+E`) — dialog: JPEG/HEIC (quality defaults 90/50),
   optional downscale to a largest-side cap (presets Original/6000/4096/
   2048/1024/custom, never upscales), destination folder (remembered;
   defaults to `<photo-dir>/exports/`). The image is rendered full-res
   with the edits, orientation baked upright, metadata carried from the
   source via exiftool (including MakerNotes), and the file mtime is set
   from the EXIF capture time. Exporting into the scanned folder refreshes
   the list and notes the added file. Name collisions get `-2`, `-3`, …

### Keys

| Key | Action |
| --- | --- |
| `Ctrl+Z` / `Ctrl+Shift+Z` / `Ctrl+Y` | undo / redo |
| `P` | toggle picker |
| `Esc` | cancel picker |
| `Delete` | delete selection to trash |
| `Ctrl+E` | export |
| `1` / `0` / `F` | 100% / fit zoom |
| double-click | toggle fit ↔ 1:1 |
| wheel | zoom at cursor (×1.25 per notch) |
| drag | pan |
| `Ctrl+B` | collapse/expand the image list |

## Sidecar schema

`<photo>.jpg` → `<photo>.json` next to it, written atomically on every
edit:

```json
{
  "version": 1,
  "edits": {
    "exposure_ev": 0.0,
    "temperature_k": 5600,
    "tint": 0
  }
}
```

- Values are always on the slider grid (snapped, not clamped): exposure in
  ⅓ EV steps, temperature in 200 K steps, tint in 10 steps.
- A corrupt sidecar is renamed to `<photo>.json.corrupt` once and defaults
  are used with a status-bar warning.
- Unknown `edits` keys are ignored; an unknown *newer* `version` warns and
  uses defaults (the file is left intact).

## Preview

Two rendering tiers (Probe 3 budget): a ≤1600 px proxy is re-rendered
synchronously on every edit commit (< 100 ms on 24 MP sources), while the
full-resolution render is debounced (250 ms) on a worker thread. Zoom is
bilinear off 1:1 and pixel-exact at 1:1 with integer-pan snapping.

## Icons

Toolbar glyphs are vendored from **Tabler Icons** (outline style, MIT
license), 16 SVGs, see `shutterbox/icons/ATTRIBUTION` for the full
notice and file list.

## Known limitations

- **JPEG input only.** HEIC is an export format, not an input format.
- **Trash backend** is the manual freedesktop home trash
  (`~/.local/share/Trash`): on this machine `gio trash` refuses the
  filesystem and `trash-put` is absent. Single-filesystem assumption: one
  folder at a time on the home filesystem; no per-mount `.Trash-<uid>`
  handling.
- **Undo is session-only** and per image; the sidecar is the floor.
- **HEIC metadata** is carried by an exiftool second pass over the encoded
  file (EXIF + MakerNotes verified present in exports); anything the pass
  cannot express in HEIC is lost. Note: this exiftool build misinterprets
  `-Orientation=1` (it writes 3), so the metadata pass uses the numeric
  spelling `-Orientation#=1`.
- **No batch export** yet: export acts on the current image only.
- The interaction proxy is capped at 1600 px (plan ceiling 2048) to keep
  synchronous re-render inside the < 100 ms budget.

## Tests

```sh
uv run pytest
```

Programmatic checks are the pass/fail gates; offscreen screenshots under
`.screenshots/` (gitignored) back the visual inspections.
