# AGENTS.md

Notes for coding agents working in this repository.

## Test scratch: never in the repo

The root `conftest.py` puts every scratch directory the suite creates into
the OS temp dir, or into a fallback outside the repo when the temp is
unwritable (sandboxed shells). Plain `pytest` from the repo root needs no
setup or flags.

Rules:

- Use `tempfile` or `tmp_path` for temporary files. Never create scratch
  directories in the tree by hand.
- Never pass a relative `--basetemp`; pytest resolves it against the working
  directory. (Absolute paths are respected as deliberate overrides.)
- Scratch dirs left in the repo root (`pytest-of-*/`, `tmp*/`,
  `shutterbox-grad-*/`, `shutterbox-win-*/`) are stale: delete them.
- `.shutterbox-tmp` and `.Shutterbox` next to the repo are expected,
  gitignored fallbacks — leave them alone. The suite deletes its own scratch
  at session end.