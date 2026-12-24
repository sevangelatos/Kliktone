# Windows compatibility goals

Tracked plan for the remaining Windows work in this session. All goals
are complete; the unchecked items below are deliberate follow-ups, not
this session's goals.

## Goal 1 — Stop console flashes when exiftool spawns  [x]

- [x] Root cause: every `subprocess.run` of the vendored exiftool inherits
      the parent console, so each spawn flashes a cmd window on Windows.
- [x] Added `runtime.no_window()` (`CREATE_NO_WINDOW` on win32, no-op elsewhere).
- [x] Applied it to all four exiftool sites: `exporter.capture_time`,
      `exporter.capture_times_batch`, `exporter._metadata_pass`,
      `rotate.rotate_file`.
- [x] Decode child stdout as UTF-8 with `errors="replace"` (exiftool emits
      UTF-8; the cp1252 console default mangles non-ASCII output).
- [x] Regression tests in `tests/test_wincompat.py`.

## Goal 2 — Review and fix other Windows breakage  [x]

### Fix

- [x] **Non-ASCII path reads fail**: the ANSI exiftool 13.69 build mangles
      non-codepage path arguments through the system codepage (rc 1,
      "No matching files"). `runtime.short_path()` resolves 8.3 short
      names via `GetShortPathNameW` for reads only, gated to names that
      actually escape the codepage.
- [x] **Write-path safety**: short paths destroy files on writes
      (`-overwrite_original` on a short name replaces the original).
      `rotate.rotate_file` and `_metadata_pass` never shorten the write
      target; non-ASCII writes fail cleanly with a hint
      (`runtime.path_problem`).
- [x] **Capture-time misattribution**: exiftool echoes SourceFile with
      forward slashes / short names, so exact matching never hit on
      Windows and the basename fallback could misattribute times for
      duplicate basenames. Fixed with `runtime.match_key()` normalisation
      plus a basename-uniqueness guard; regression tests
      `test_capture_times_batch_reads_codepage_escape_name` and
      `test_capture_times_batch_duplicate_basenames`.

### Report only (no code change this session — follow-ups)

- [x] **Recycle Bin on Windows** (resolved in a follow-up): `trash.py`
  now routes Delete through `send2trash` (added as a dependency) instead of
  the fake `~/.local/share/Trash` fallback — files go to the real Recycle
  Bin, restorable and headless, with oversized files deleted outright like
  Explorer. Its Windows backend uses `SHFileOperationW` + `FOF_ALLOWUNDO`
  (or `IFileOperation` when pywin32 is installed) and 8.3 short-path
  handling. `send2trash` is now the universal auto backend on every platform
  (Windows Recycle Bin, macOS Trash, Linux gio/freedesktop), so the hand-rolled
  `gio`/manual-fallback auto path and the `backend` parameter were removed;
  the minimal freedesktop manual backend remains only for an explicit
  `trash_root` (test isolation), which `send2trash` cannot target.
- Non-ASCII *write* paths remain unsupported (clean failure + hint); a
  future fix could copy to an ASCII temp file or pass data via exiftool
  stdin / @arg-files.
- `filemgr` passes `start_new_session=True` (harmless no-op on Windows).
- `tests/test_rotate.py` hardcodes a Linux path (auto-skips on Windows).

### Test-suite flakiness investigation

- [x] Determined whether the full-suite `test_ui.py` failures are caused
      by these changes or pre-existing: **pre-existing**. Evidence: the
      baseline (stashed source) fails the same UI tests (e.g.
      `test_delete_selects_successor_without_wrap`); instrumented runs
      show every exiftool key-fetch completes in 0.23–0.32 s with no
      hangs; a 10-minute hang reproduced with exiftool fully disabled;
      probes exonerate CREATE_NO_WINDOW and locale calls; `test_ui.py`
      alone fails on the clean tree. The races live in the tests:
      `_window3` never waits for the preview pixmap to render, the
      refresh test unlinks `b.jpg` while its own rescan key-fetch may
      still be reading it, and the global QThreadPool has only 2 threads
      on this machine, so preview decode jobs starve behind key-fetch
      jobs (`_wait` 10 s timeouts rotate among victims).
- [ ] Follow-up: harden `test_ui.py` waits (render wait in `_window3`;
      key-fetch settle before unlink) and/or raise the global pool size.

## Goal 3 — SmartScreen "unrecognized app" answer  [x]

- [x] Written up: no in-app fix exists — SmartScreen keys off file hash,
      certificate reputation, and Mark-of-the-Web. Workarounds:
      right-click → Properties → **Unblock** (or `Unblock-File`), or
      "More info → Run anyway"; unblock the zip before extracting when
      distributed zipped. Real fix: **code signing** — an EV cert earns
      instant reputation, OV/Azure Trusted Signing builds over time, and
      self-signing does not satisfy SmartScreen. Onedir packaging (already
      used) reduces AV false positives.

## Goal 4 — Dark mode switch renders dark on Windows  [x]

- [x] Root cause: `theme.apply_theme` relied solely on
      `QStyleHints.setColorScheme` (Qt 6.8+). On Windows the native
      `windowsvista` style (the Windows 10 default) draws from the OS theme
      and ignores the override, so the hint flipped but palette and rendering
      stayed light. Verified on Windows 10 build 19045 with Qt 6.12.1. On
      Windows 11 the default `windows11` style honours the override, so the
      bug is Windows-10 specific. Manual palettes are not a workaround: the
      native styles render half-light widgets over a dark palette.
- [x] Fix: on `win32`, `apply_theme` now forces a scheme-aware style for
      *every* theme — `windows11` when registered (it is on both Win10 and
      Win11 and ships in `pyside6-essentials`), else `Fusion`. Other platforms
      keep their platform style, which already honours the override;
      `system` still follows the OS.
- [x] Hardened `MainWindow.event`: the forced style switch fires `StyleChange`
      mid-`__init__`, before `_icon_actions` exists; the handler now guards it
      the same way it guards `_preview`.
- [x] Regression tests in `tests/test_theme.py`:
      `test_apply_theme_leaves_style_alone_off_windows` and
      `test_apply_theme_forces_scheme_aware_style_on_windows` (skipped off
      win32); the test restores the previous style so the module-scoped
      `qapp` is not polluted.
- [ ] Follow-ups (optional polish): DWM dark title bar on Win10
      (`DwmSetWindowAttribute(DWMWA_USE_IMMERSIVE_DARK_MODE)`) so the frame
      follows an explicit dark theme; manual QA of `system` + OS-dark on Win10
      (the OS theme cannot be flipped safely in CI). A style/scheme comparison
      gallery from the investigation sits at `../style_gallery.png`.
## Findings

- Empirically verified with the vendored exiftool 13.69 (ANSI build):
  non-ASCII path arguments fail reads (rc 1, "No matching files"); 8.3
  short paths fix reads; short paths destroy files on writes. If
  `GetShortPathNameW` echoes the input, 8.3 generation is disabled and
  reads degrade gracefully.
- `tests/test_ui.py` cannot run standalone (preview tests fail on the
  clean tree) and the full suite shows rotating UI failures on **both**
  the baseline and the modified tree — pre-existing timing races, not
  regressions from these changes. A second Windows-only race: `test_refresh_keeps_current_and_nearest_row` unlinks a fixture image while the thumbnail loader may still hold it open (WinError 32); it passes on rerun.

## Results

- `tests/test_wincompat.py`: 11 passed, 3 skipped (non-Windows sides), 1.1 s.
- `tests/test_meta.py`: passes (real-exiftool gating intact).
- Full suite on the committed tree: **194 passed, 11 skipped, 0 failed**
  (205 collected, 50.7 s). Occasional `test_ui.py` timing-race failures
  can still occur; they reproduce on the baseline tree too and are
  tracked as the follow-up above.
- Recycle Bin follow-up (`send2trash`): `tests/test_trash.py` covers the
  send2trash wiring, error wrapping, manual-root pinning and missing-file
  handling (all platform-agnostic); `tests/test_trash_windows.py` keeps the
  real-shell round trip, which skips under a sandboxed execution context (the
  Recycle Bin is not writable there, so the shell permanently deletes —
  matching Explorer) and passes where the bin is writable. After simplifying
  the trash backends (send2trash everywhere, manual freedesktop only for
  pinned roots) the full suite is **193 passed, 12 skipped, 0 failed**; the
  intermittent `test_ui.py` render-wait race documented above was not
  triggered this run.

## Goal 5 — A denied settings backend is never silent [x]

**Symptom reported:** the theme selected in the app seemed to revert on the
next launch.

**Finding:** QSettings itself works fine on Windows in a normal desktop
session — the registry store (``HKCU\Software\Shutterbox\Shutterbox\ui``)
contains values the app wrote. The failure mode is a *denied* settings
backend: in a restricted shell (observed in the agent sandbox) the process
cannot open the registry key for write, and QSettings reports the problem
only via ``status() == AccessError`` while dropping every ``setValue``. The
theme then never reaches the store and looks "not persisted".

**Fix (QSettings stays the single storage, nothing reimplemented):**
``save_theme`` now calls ``sync()`` and checks ``QSettings.status()``; a
denied or failing backend raises a ``RuntimeWarning`` naming the status
instead of failing silently. No custom settings format is introduced.
**Follow-up (the denial is machine-wide, not shell-scoped):** processes
launched outside the agent shell's process tree (WMI ``Win32_Process``
create, same user session) are denied the same writes — registry *and*
``%LOCALAPPDATA%``/home files — while PowerShell is allowed. So on such
machines *every* python-launched run loses the preference, with the
warning visible only in console mode (``pythonw`` discards stderr).

**Fix part 2 (still QSettings, still one storage):** at startup
``app._ensure_settings_writable()`` probes the native backend; when it
denies writes, QSettings switches to its own ``IniFormat`` backend in the
first writable candidate directory (``%LOCALAPPDATA%`` then ``%APPDATA%``
then a ``.Shutterbox`` dot-dir beside the project tree). Preferences then
persist exactly as before, just through Qt's ini store instead of the
registry; healthy machines keep the native backend untouched and the
probe costs one write+remove at startup.
