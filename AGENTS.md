# AGENTS.md

Notes for coding agents working in this repository.

## Test scratch: never in the repo

The test suite creates temporary image workspaces (`tempfile.mkdtemp()`,
pytest's `tmp_path`) and pytest's `pytest-of-<user>` base directory. They
belong in the platform temp directory, never in the working tree.

This is enforced in code: the repo-root `conftest.py` probes the platform
temp at startup and, when it is unwritable (sandboxed shells, missing
TEMP/TMP), pins TEMP/TMP/TMPDIR to a scratch directory outside the repo --
`%LOCALAPPDATA%\Shutterbox\test-scratch` on Windows, the cache dir on POSIX,
`.shutterbox-tmp` next to the repo, or as a last resort a gitignored
`.shutterbox-tmp` inside the repo. Plain `pytest` from the repo root needs
no flags and no environment setup.

Rules:

- Do not create scratch/temp directories in the repo root or anywhere in the
  tree; use `tempfile`/`tmp_path` and let the conftest placement apply.
- Do not pass `--basetemp` with a relative path: pytest resolves it against
  the working directory. (The conftest relocates relative values into the
  pinned temp and warns; absolute paths are respected as deliberate
  overrides.)
- If you find leftover scratch directories in the repo root
  (`pytest-of-*/`, `tmp*/`, `shutterbox-grad-*/`, `shutterbox-win-*/`), they
  are stale: safe to delete, and gitignored either way.
- Scratch under `.shutterbox-tmp` (workspace root) is expected in restricted
  environments; it is not repo clutter. The suite removes its `mkdtemp()`
  directories at session end, so that tree stays small on its own.
- The app's fallback settings dir (`.Shutterbox` beside the repo, used when
  the native QSettings backend denies writes) is likewise not repo clutter;
  it is gitignored.
