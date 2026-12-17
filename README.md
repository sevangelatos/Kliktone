# Shutterbox

A quick, non-destructive editor for JPEG photo libraries: open a folder,
fix exposure / white balance / tint with slider-step precision, neutralise
casts with a patch click or one-key auto white balance, hold Space to
compare against the unedited render, batch edits and exports across a
selection, and export upright JPEGs or HEICs with the original metadata
carried over. Nothing is ever written into the source files: every edit
lives in a small sidecar JSON next to the JPEG, and export renders a copy.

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

The menu bar (File / Edit / Adjust / View / Help) shares every QAction
with the toolbar, so every path below has exactly one implementation.

1. **File → Open folder…** (`Ctrl+O`) — scans the directory (root only,
   `.jpg`/`.jpeg`, case-insensitive, hidden files skipped). The folder is
   remembered in QSettings. Sorting defaults to capture time (header-only
   piexif reads per file; files piexif cannot parse fall back to one
   batched `exiftool` call; tag-less files last); **View → Sort by filename**
   (`Ctrl+Shift+S`) switches to natural filename order.
   - **Show in file manager** (File menu, and the list's context menu on
     the clicked row): opens the image's folder in the system file manager
     and highlights the file where the manager supports it (`nautilus
     --select`, `dolphin --select`, `caja --select`, bare `nemo`);
     folder-only managers (`thunar`, `pcmanfm`) open the folder; `xdg-open`
     on the folder is the last resort.
2. **File → Export all…** (`Ctrl+E`, every JPEG in the scanned folder —
   the favorites when the favorites-only filter is on) and
   **File → Export selected…** (`Ctrl+Shift+E`, the list selection) — dialog: JPEG/HEIC (quality defaults 90/50), optional
   downscale to a largest-side cap (presets Original/6000/4096/2048/1024/
   custom, never upscales), destination folder (remembered; defaults to
   `<photo-dir>/exports/`). The dialog title carries the image count for
   batch exports. The image is rendered full-res with the edits,
   orientation baked upright, metadata carried from the source via exiftool
   (including MakerNotes), and the file mtime is set from the EXIF capture
   time. Name collisions get `-2`, `-3`, … Exporting into the scanned
   folder refreshes the list and keeps the current image.
   Export-selected runs on a dedicated thread pool (max 8 concurrent
   files): pre-checks (exiftool present, destination writable) abort before
   the first write, the status bar shows an `Exporting n/N` progress bar
   with a Cancel button for the whole job; Cancel aborts queued files
   between files (in-flight files finish), and the summary dialog lists the
   count, the cancellations and the first error; export actions stay
   disabled for the whole job.
3. **Edit menu** — Undo / Redo; then Reset edits (`Ctrl+Shift+R`), Copy
   edits (`Ctrl+C`), Paste edits (`Ctrl+V`), Apply edits to selected…
   (`Ctrl+Shift+V`); then Rotate left / Rotate right (`Ctrl+Left` /
   `Ctrl+Right`); then Delete to trash (`Del`).
   - **Reset edits** clears the whole selection (or the current image
     alone) to default edits, one undo entry and one sidecar write per
     target. Rotation lives in the EXIF tag and is never reset.
   - **Apply edits to selected…** pushes the current image's edits onto
     every *other* selected image, one undo entry and one sidecar write per
     target. Also in the list's context menu.
   - **Copy / Paste edits** — copy stores the current edits in session
     state; paste applies them to every selected image (or the current one
     when nothing is selected).
   - **Rotate** composes the EXIF Orientation tag through exiftool
     (`-Orientation#=` spelling); pixels are untouched, the preview reloads
     under the new tag and the thumbnail is re-fetched. A read-only
     destination reports on the status bar and changes nothing.
   - **Delete** moves each selected JPEG *and its sidecar* to the
     freedesktop trash (`~/.local/share/Trash`); HEIC siblings are never
     touched.
4. **Adjust menu** — exposure ±⅓ EV, temperature ±250 K steps on the 250 K
   grid, tint ±10, contrast ±5, shadows ±10, saturation ±10, and
   **Auto white balance**
   (`A`): analyses the default-edits proxy frame (saturation-filtered,
   most-neutral subset), stores the gains as one undo step, and reports the
   kept-pixel count on the status bar. A frame with no surviving pixels
   reports and changes nothing. **Highlight protection** (`Ctrl+W`, toolbar
   button and Adjust menu item, checkable, per image) reshapes only the
   highlights of an exposure: below the knee (0.9 in linear light) the
   multiply is unchanged, above it a +EV compresses the slope instead of
   flat-clipping and a −EV decompresses the highlights, with both curve
   endpoints pinned at black and white. It is an edit like any other:
   undoable, sidecar-persisted, and cleared by Reset.
5. **View menu** — previous / next image (`Left` / `Right`), zoom out /
   fit / 1:1 / zoom in (`Ctrl+-`, `Ctrl+0`, `Ctrl+1`, `Ctrl+=`), sort
   toggle, collapse / expand the list (`Ctrl+B`), and the RGB histogram
   overlay (`Ctrl+H`): per-channel outlines on a translucent panel pinned
   to the bottom-right of the view, off by default.
6. **Help → About** — build and attribution notice.

Toolbar, left to right: collapse list, open folder, export, export
selected, undo, redo, reset, copy, paste, exposure cluster (the
highlight-protection toggle follows its readout label), temperature
cluster, tint cluster, picker + auto white balance, contrast cluster,
shadows cluster, saturation cluster, favorite star, favorites filter;
zoom cluster at the right end.
Every cluster boundary is a separator. Inside each adjustment cluster the
two step buttons sit adjacent with the signed numeric readout in a
fixed-width box after them, so the toolbar never reflows as values
change. Rotate and delete live in the Edit menu and on their keys
(Ctrl+Left/Ctrl+Right and Del), not on the toolbar.

### Favorites and filter

`S` or the toolbar star toggles the current photo's favorite; clicking a
thumbnail's star badge toggles that photo without moving the selection.
The toolbar funnel button shows favorites only for the session: the list
hides every other row, the current image falls to the nearest favorite
(upward first), and with zero favorites the list empties and the status bar
notes "0 favorites in this folder". Export all takes the visible rows, so
with the filter on it exports the favorites; the scope is snapshotted when
the batch starts. The favorite is a `favorite` bool in the sidecar outside
the edits: reset, undo and copy/paste never touch it.

### Comparing (hold-to-compare)

Holding **Space** shows the current image rendered at default edits;
releasing restores the edited render. The default render is computed once
per loaded image and cached. The gesture owns Space app-wide (a focused
toolbar button is never activated by it), except inside text fields and
while a modal dialog is open. A hold is exactly one press and one
release: key auto-repeats are ignored, and compare resets if the window
loses activation or a modal dialog opens.

### Info bar

A permanent status-bar widget shows
`Model · WB · time · f/ · ISO · mm · KB` for the open image, missing tags
as `–`. The white-balance slot resolves as: an EXIF ColorTemperature tag
first; else the mode string with a nominal K appended when the mode maps
onto the table below; `Auto` shows the mode with no K. The tooltip mirrors
the line.

## Keys

| Key | Action |
| --- | --- |
| `Ctrl+O` | open folder |
| `Ctrl+E` | export all |
| `Ctrl+Shift+E` | export selected |
| `Ctrl+Q` | quit |
| `Ctrl+Z` / `Ctrl+Shift+Z` / `Ctrl+Y` | undo / redo |
| `Ctrl+Shift+R` | reset edits |
| `Ctrl+C` / `Ctrl+V` | copy / paste edits |
| `Ctrl+Shift+V` | apply edits to selected |
| `Del` | delete selection to trash |
| `Ctrl+Left` / `Ctrl+Right` | rotate left / right |
| `A` | auto white balance |
| `P` | toggle picker |
| `Esc` | cancel picker |
| `-` / `=` | exposure − / + ⅓ EV |
| `,` / `.` | temperature − / + 250 K |
| `[` / `]` | tint − / + 10 |
| `;` / `'` | contrast − / + 5 |
| `Alt+Up` / `Alt+Down` | shadows + / − 10 |
| `Shift+;` / `Shift+'` | saturation − / + 10 |
| `Left` / `Right` | previous / next image |
| `Ctrl+-` / `Ctrl+0` / `Ctrl+1` / `Ctrl+=` | zoom out / fit / 1:1 / zoom in |
| `Ctrl+Shift+S` | sort by filename |
| `Ctrl+B` | collapse / expand the list |
| `Ctrl+H` | toggle the RGB histogram overlay |
| `Ctrl+W` | toggle highlight protection on the current image |
| `Space` (hold) | compare against default edits |
| `1` / `0` / `F` (in preview) | 100% / fit zoom |
| double-click (in preview) | toggle fit ↔ 1:1 |
| wheel / drag (in preview) | zoom at cursor / pan |
| click (value label) | reset that row to 0 |

## Sidecar schema

`<photo>.jpg` → `<photo>.json` next to it, written atomically (tmp +
`os.replace`) on every edit. Schema v2 (Rev 5):

```json
{
  "version": 2,
  "exposure_ev": 0.0,
  "wb_gain": [1.0, 1.0, 1.0],
  "contrast": 0,
  "shadows": 0,
  "saturation": 0
}
```

- Gains are the source of truth; temperature and tint are derived from
  them. Values are on the slider grid after a step (snap-then-step), but
  picker and auto-WB may store exact off-manifold gains.
- v1 sidecars are neither migrated nor deleted: on load a v1 file is
  ignored (defaults, no warning) and the first new edit overwrites the
  path with v2.
- A corrupt sidecar is renamed to `<photo>.json.corrupt` once and defaults
  are used with a status-bar warning.
- `protect_knee` is written only while highlight protection is on (0 <
  knee < 1); its absence means off, and the identity fast path skips the
  curve entirely.

## Preview and memory

Two rendering tiers: a ≤1600 px proxy is re-rendered synchronously on
every edit commit (< 100 ms on 24 MP sources), while the full-resolution
render is debounced (250 ms) on a worker thread. Zoom is bilinear off 1:1
and pixel-exact at 1:1, from 1% to 400%.

Memory notes:

- The open image's full-resolution linear float32 buffer is the largest
  single allocation (≈288 MB for 24 MP); one is held at a time and
  replaced on image switch.
- Thumbnails keep a 96-image decode LRU. A thumbnail first tries the
  JPEG's embedded EXIF thumbnail (header-only piexif read) when its long
  side is at least `THUMB_PX`, and falls back to the draft-mode full
  decode otherwise; the stored Orientation tag is read the same header-only
  way, with the exiftool and PIL paths kept as fallbacks.
- Auto white balance analyses a proxy frame downsampled to ≤512 px.
- Hold-to-compare caches one extra proxy-sized pixmap per loaded image.
- Export-selected runs up to 8 concurrent full-resolution renders; each
  holds one temporary array, and the pool is wound down on window close.

## White-balance nominal map

Source: **Nikon D5600 reference manual**, Color Temperature section; Nikon
states all values are approximate. The mode enums were verified against
this machine's exiftool: tag 41987 (new EXIF) uses 0 = Auto, 1 = Manual;
the classic tag 4198 uses the scene enum below.

| Mode | Nominal K |
| --- | --- |
| sodium vapour | 2700 |
| incandescent | 3000 |
| white fluorescent | 3700 |
| cool white | 4200 |
| day white | 5000 |
| direct sunlight | 5200 |
| flash | 5400 |
| cloudy | 6000 |
| daylight fluorescent | 6500 |
| mercury vapour | 7200 |
| shade | 8000 |

## Constants

| Constant | Value | Meaning |
| --- | --- | --- |
| `EV_MIN, EV_MAX` | −5.0, 5.0 EV | exposure range |
| `EV_STEP` | ⅓ EV | exposure step |
| `K_MIN, K_MAX, K_STEP` | 1750, 100000, 250 K | temperature grid (1750 K floor: 0 fold-backs measured) |
| `K_DEFAULT` | 5500 K | default temperature, exactly on grid |
| `TINT_MIN, TINT_MAX, TINT_STEP` | −150, 150, 10 | tint range / step (>0 magenta) |
| `TINT_GREEN_SCALE` | 0.002 | green gain per tint unit |
| `CONTRAST_SLOPE_MAX` | 3.0 | S-curve slope parameter at strength 100 |
| `SHADOWS_MASK_EXP` | 2 | darks mask exponent |
| `SHADOWS_GAIN_MAX` | 1.0 | max lift at pure darks, strength 100 |
| `TONE_LUT_SIZE` | 4096 | tone-curve LUT resolution |
| `CONTRAST_STEP` | 5 | contrast slider / key step |
| `SHADOWS_STEP, SATURATION_STEP` | 10 | shadows / saturation slider / key step |
| `STRENGTH_MIN, STRENGTH_MAX` | −100, 100 | contrast / shadows / saturation range |
| `PROXY_MAX` | 1600 px | proxy long edge (plan ceiling 2048) |
| `ZOOM_MIN, ZOOM_MAX` | 0.01, 4.0 | zoom range |
| `DEBOUNCE_MS` | 250 ms | full-res render debounce |
| `_LRU_CAP` | 96 | decoded-thumbnail LRU |
| export pool cap | 8 | concurrent export-selected files |
| `SAT_HI, SAT_LO` | 210, 15 (sRGB) | auto-WB clip / crush filter bounds |
| `DOWNSAMPLE_CAP` | 512 px | auto-WB analysis frame cap |
| `NEUTRAL_FRACTION` | 0.10 | most-neutral fraction of survivors used for the gain solve |

## Icons

Toolbar glyphs are vendored from **Tabler Icons** (outline style, MIT
license): 20 SVGs. The four contrast/shadows ± glyphs (`contrast-plus`,
`contrast-minus`, `shadows-plus`, `shadows-minus`), the two saturation
rainbow rings (`saturation-plus`, `saturation-minus`, fixed colour), the
export tray glyph (`export`), the reset-edits glyph (`refresh`, a clock ring
with a counter-clockwise arrow), the favorite star pair (`star`,
`star-filled`), the favorites-filter glyph (`funnel-star`), the
highlight-protection curve (`highlight`) and the application icon
(`camera-vintage`, a flat-colour stylised 1900s box camera, window icon
and About box) are hand-drawn for this project. See
`shutterbox/icons/ATTRIBUTION` for the full notice and file list.

## Known limitations

- **JPEG input only.** HEIC is an export format, not an input format.
- **Trash backend**: `gio trash` when installed (re-probed 2026-12-17:
  gio 2.72 accepts this filesystem and writes restorable `.trashinfo`
  entries in `~/.local/share/Trash`), falling back to the manual freedesktop
  home trash on machines without gio. The manual fallback keeps the
  single-filesystem assumption: one folder at a time on the home
  filesystem; no per-mount `.Trash-<uid>` handling.
- **Undo is session-only** and per image; the sidecar is the floor.
- **HEIC metadata** is carried by an exiftool second pass over the encoded
  file (EXIF + MakerNotes verified present in exports); anything the pass
  cannot express in HEIC is lost. Note: this exiftool build misinterprets
  `-Orientation=1` (it writes 3), so all orientation writes use the
  numeric spelling `-Orientation#=`.
- The interaction proxy is capped at 1600 px (plan ceiling 2048) to keep
  synchronous re-render inside the < 100 ms budget.

## Tests

```sh
uv run pytest
```

Programmatic checks are the pass/fail gates; offscreen screenshots under
`.screenshots/` (gitignored) back the visual inspections.