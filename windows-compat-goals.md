# Windows compatibility goals

Tracked plan for the remaining Windows work in this session. Goal boxes
are checked as they land; findings and follow-ups are recorded as they
are established.

## Goal 1 — Stop console flashes when exiftool spawns

- [ ] Root cause: every `subprocess.run` of the vendored exiftool inherits
      the parent console, so each spawn flashes a cmd window on Windows.
- [ ] Add `runtime.no_window()` (`CREATE_NO_WINDOW` on win32, no-op elsewhere).
- [ ] Apply it to all four exiftool sites: `exporter.capture_time`,
      `exporter.capture_times_batch`, `exporter._metadata_pass`,
      `rotate.rotate_file`.
- [ ] Decode child stdout as UTF-8 with `errors="replace"` (exiftool emits
      UTF-8; the cp1252 console default mangles non-ASCII output).
- [ ] Regression tests in `tests/test_wincompat.py`.

## Goal 2 — Review and fix other Windows breakage

### Fix

- [ ] **Non-ASCII path reads fail**: the ANSI exiftool 13.69 build mangles
      non-codepage path arguments through the system codepage (rc 1,
      "No matching files"). Resolve 8.3 short names via
      `GetShortPathNameW` (`runtime.short_path`) for reads only, gated to
      names that actually escape the codepage.
- [ ] **Write-path safety**: short paths destroy files on writes
      (`-overwrite_original` on a short name replaces the original).
      `rotate.rotate_file` and `_metadata_pass` must never shorten the
      write target; non-ASCII writes fail cleanly with a hint
      (`runtime.path_problem`).
- [ ] **Capture-time misattribution**: exiftool echoes SourceFile with
      forward slashes / short names, so exact matching never hits on
      Windows and the basename fallback can misattribute times for
      duplicate basenames. Normalise keys (`runtime.match_key`) and add a
      basename-uniqueness guard.

### Report only (no code change this session)

- `trash.py` is Linux-only (`gio trash`); Delete on Windows silently falls
  back to a fake `~/.local/share/Trash` folder instead of the Recycle Bin.
  Suggested fix: `send2trash` or `SHFileOperationW` via ctypes.
- Non-ASCII *write* paths remain unsupported (clean failure + hint); a
  future fix could copy to an ASCII temp file or pass data via exiftool
  stdin / @arg-files.
- `filemgr` passes `start_new_session=True` (harmless no-op on Windows).
- `tests/test_rotate.py` hardcodes a Linux path (auto-skips on Windows).

### Test-suite flakiness investigation

- [ ] Determine whether the full-suite `test_ui.py` failures are caused by
      these changes or pre-existing.

## Goal 3 — SmartScreen "unrecognized app" answer

- [ ] Write up the workaround and the real fix (code signing).

## Findings so far

- Empirically verified with the vendored exiftool 13.69 (ANSI build):
  non-ASCII path arguments fail reads (rc 1, "No matching files"); 8.3
  short paths fix reads; short paths destroy files on writes. If
  `GetShortPathNameW` echoes the input, 8.3 generation is disabled and
  reads degrade gracefully.
- `tests/test_ui.py` cannot run standalone (preview tests fail on the
  clean tree) and the full suite shows rotating UI failures on **both**
  the baseline and the modified tree — pre-existing timing races
  (unguarded pixmap reads, unlink racing its own key-fetch, a 2-thread
  global QThreadPool), not caused by these changes.