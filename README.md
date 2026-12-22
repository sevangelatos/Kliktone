# Shutterbox

Shutterbox is a fast, simple editor for JPEG photos. It is **non-destructive**, meaning your original files are never changed. Instead, every edit is saved in a small settings file (a "sidecar" JSON) next to your photo. When you are happy with the result, you can export a new version of the image.

## Getting Started

### Setup
You need Python 3.12+ and [uv](https://docs.astral.sh/uv/). Exporting and
rotating photos needs `exiftool`: if it is not installed on your system,
Shutterbox falls back to the vendored copy in `third_party/exiftool` (the
[ExifTool Windows package](https://exiftool.org/install.html), extracted so
that `third_party/exiftool/exiftool.exe` exists — that directory is
gitignored, so fetch it once per checkout).

```sh
uv sync
```

### Run
```sh
uv run shutterbox            # Opens the last folder you used
uv run shutterbox /path/to/photos
```

The theme (Light / Dark / System) is switched from **View → Theme** and
persists in the app preferences; the default follows the OS setting.

#### Or launch it as a program
The `shutterbox.sh` script at the project root starts the app the same way,
but can be run directly from any folder (it finds the project and sets up its
dependencies automatically, using `pyproject.toml`). Make a shortcut on your
`PATH` and it becomes a normal command:

```sh
ln -s "$PWD/shutterbox.sh" ~/bin/shutterbox   # then just run: shutterbox
shutterbox /path/to/photos
```

On first run (or after you change `pyproject.toml`), `uv` installs or refreshes
the environment automatically — no manual `uv sync` needed.

## What you can do

### 1. Browse and Organize
- **Open Folders**: Quickly scan a folder for JPEGs.
- **Smart Sorting**: Sort your photos by the date they were taken (capture time) or by their filename.
- **Favorites**: Mark your best shots with a star (`S`). You can filter the list to show only your favorites, making it easy to export a curated selection.
- **Quick Comparison**: Hold **Space** to instantly see the original, unedited photo. Release it to go back to your edits.

### 2. Adjust Light and Color
Shutterbox provides precise tools to fix the look of your photos:
- **Exposure**: Brighten or darken your image in ⅓ EV steps.
- **Highlight Protection**: Prevent bright areas (like skies) from becoming pure white ("clipping") by compressing the highlights.
- **White Balance**: Fix color casts by adjusting the **Temperature** (blue to yellow) and **Tint** (green to magenta).
- **Auto White Balance**: Let the program analyze the image and suggest the best colors with one key (`A`).
- **Fine Tuning**: Adjust contrast, shadows, and saturation.

### 3. View and Review
- **Fast Previews**: The program uses a smart "proxy" system, so you see your edits instantly even with very large files.
- **Zoom and Pan**: Smoothly zoom into details or snap to 1:1 pixel view.
- **Histogram**: Toggle an RGB histogram (`Ctrl+H`) to see the distribution of light and color in your image.

### 4. Export
When you are ready to save your work:
- **Batch Export**: Save a single photo, a selection, or the entire folder (or just your favorites).
- **Formats**: Export as high-quality JPEGs or HEICs.
- **Passthrough**: Photos you have not edited are copied without changes. Export is faster and keeps full quality.
- **Keep Metadata**: Your original EXIF data (camera model, lens, date, etc.) is carried over to the exported file.
- **Resizing**: Optionally downscale images to common sizes (e.g., 2048px) during export.

## Quick Guide to Controls

| Key | Action |
| --- | --- |
| `Ctrl+O` | Open folder |
| `Ctrl+E` | Export all (or filtered favorites) |
| `Ctrl+Shift+E` | Export selected photos |
| `Ctrl+Z` / `Ctrl+Y` | Undo / Redo |
| `Ctrl+Shift+R` | Reset all edits |
| `Del` | Move photo and its settings to trash |
| `Ctrl+Left / Right` | Rotate photo left or right |
| `A` | Auto white balance |
| `S` | Toggle favorite (star) |
| `Space` (hold) | Compare with original |
| `-` / `=` | Exposure − / + ⅓ EV |
| `,` / `.` | Temperature − / + 250 K |
| `[` / `]` | Tint − / + 10 |
| `Ctrl+W` | Toggle highlight protection |
| `Left / Right` | Previous / Next photo |
| `Ctrl+0` / `Ctrl+1` | Fit to screen / 1:1 Zoom |

## Important Notes

- **Supported Formats**: Shutterbox opens **JPEG** files. It can export to **JPEG** and **HEIC**.
- **Where are my edits?**: Every edit is saved in a `.json` file with the same name as your photo. If you move the photo, move the `.json` file with it to keep your edits.
- **Rotation**: Rotating a photo changes the "Orientation" tag in the file's metadata. This is a standard way to rotate images without changing the actual pixels.

## Building the Windows executable

The repo produces a standalone Windows build with
[PyInstaller](https://pyinstaller.org/):

```sh
uv sync --group dev
uv run pyinstaller --noconfirm Shutterbox.spec   # or: pwsh -File tools/build_exe.ps1
```

The result is `dist/Shutterbox/Shutterbox.exe`. It is a folder rather than a
single packed file on purpose: Qt and the Python runtime are large, and a
onefile build would re-extract its whole payload to a temp directory on every
launch. The ExifTool distribution is bundled into
`_internal/third_party/exiftool` and put on PATH at startup by
`shutterbox/runtime.py`, so the built app needs nothing installed on the
target machine. Building it, on the other hand, expects `third_party/exiftool`
to be present (see Setup above).

### Automatic Windows releases

The workflow
[`.github/workflows/windows-release.yml`](.github/workflows/windows-release.yml)
does this build for you on GitHub: publishing a release, pushing a `v*` tag,
or running the workflow manually (Actions → *Windows release build* → *Run
workflow*, which takes a tag name) builds `dist/Shutterbox` with PyInstaller,
zips it, and attaches `Shutterbox-<tag>-windows-x64.zip` to the GitHub release
for that tag. If the tag has no release yet (tag push or manual run), the
workflow creates one. The workflow downloads a pinned, checksum-verified
ExifTool 13.69 from SourceForge, so no vendored copy is needed in CI.
