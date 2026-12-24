"""Repo-root pytest bootstrap: keep every scratch directory out of the repo.

pytest loads this file before any test module and before its own tmp_path
machinery resolves a base directory, which makes it the earliest point at
which the test environment can be steered. Standard library only, so it is
safe (and fast) to import under any circumstances.

Why this exists
---------------
``tempfile`` falls back to the *current working directory* when no platform
temp directory is usable: missing TMP/TEMP/TMPDIR variables, or a temp
directory the process may not write to (both observed in sandboxed agent
shells). Without intervention every ``tempfile.mkdtemp()`` in the suite then
drops ``tmp*/``, ``shutterbox-grad-*/`` and ``shutterbox-win-*/`` scratch
directories into the repo root, and pytest's ``pytest-of-<user>/`` base lands
there too.

What it does
------------
When the intended platform temp is not writable, point TEMP/TMP/TMPDIR (and
tempfile's cached choice) at a dedicated scratch directory, preferring
locations outside the repo:

1. the platform temp named by TMPDIR/TEMP/TMP -- normal case: nothing changes;
2. a per-user cache dir (``%LOCALAPPDATA%\\Shutterbox\\test-scratch`` on
   Windows, ``$XDG_CACHE_HOME/shutterbox`` or ``~/.cache/shutterbox``
   elsewhere);
3. ``.shutterbox-tmp`` next to the repository (e.g. inside a workspace whose
   sandbox denies writes to the user cache);
4. ``.shutterbox-tmp`` inside the repository root (last resort when nothing
   outside the repo is writable; covered by .gitignore).

Do not "simplify" this by always pinning to one fixed location: on a normal
machine step 1 succeeds and the scratch stays in the OS temp directory where
it belongs.
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent

# The whole suite runs headless: no test may open a real window, even on a
# machine with a display. Must be set before any QApplication is created.
# (tests/conftest.py repeats this as a belt-and-braces measure.)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _writable(directory: str) -> bool:
    """True if a file can be created and removed in ``directory``."""
    try:
        # Unique per process: xdist workers probe concurrently.
        probe = os.path.join(directory, f".shutterbox-temp-probe-{os.getpid()}")
        with open(probe, "w"):
            pass
        os.remove(probe)
        return True
    except OSError:
        return False


def _scratch_candidates() -> list[Path]:
    """Fallback scratch locations, most preferred first."""
    candidates: list[Path] = []
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Shutterbox" / "test-scratch")
    else:
        cache = os.environ.get("XDG_CACHE_HOME")
        if not cache and os.environ.get("HOME"):
            cache = str(Path(os.environ["HOME"]) / ".cache")
        if cache:
            candidates.append(Path(cache) / "shutterbox")
    candidates.append(REPO_ROOT.parent / ".shutterbox-tmp")
    candidates.append(REPO_ROOT / ".shutterbox-tmp")
    return candidates


def _pin_scratch_dir() -> None:
    # Probe the *intended* platform temp, not tempfile's cached fallback:
    # gettempdir() may already have degraded to the cwd, which is writable
    # and would mask a denied TEMP.
    intended = [os.environ[v] for v in ("TMPDIR", "TEMP", "TMP") if os.environ.get(v)]
    if any(_writable(d) for d in intended):
        return
    for candidate in _scratch_candidates():
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if _writable(str(candidate)):
            tempfile.tempdir = None  # drop any cached cwd fallback
            for var in ("TMPDIR", "TEMP", "TMP"):
                os.environ[var] = str(candidate)
            return


_pin_scratch_dir()


# --- test scratch cleanup -------------------------------------------------
# Nothing in the suite removes the directories it creates with
# tempfile.mkdtemp(), so every run leaves tmp*/, shutterbox-grad-*/ and
# shutterbox-win-*/ dirs behind in the scratch location. Wrap mkdtemp to
# remember what was created and remove all of it when the session ends.
# The wrapper is installed here, before any test module is imported, and
# every test module uses the ``import tempfile`` attribute style, so all
# call sites (including module-level caches like test_ui._GRAD_DIR) are
# covered. Under xdist each worker process tracks and cleans its own dirs.
_created_scratch: list[str] = []
_real_mkdtemp = tempfile.mkdtemp


def _tracking_mkdtemp(*args, **kwargs):
    path = _real_mkdtemp(*args, **kwargs)
    _created_scratch.append(path)
    return path


tempfile.mkdtemp = _tracking_mkdtemp


def pytest_configure(config) -> None:
    """Keep a relative ``--basetemp`` from resolving into the repo root.

    pytest resolves ``--basetemp`` against the *current working directory*,
    so an agent tidying up with ``--basetemp=.tmp`` would recreate exactly
    the clutter this file exists to prevent. Relocate such a value into the
    (already pinned) platform temp, preserving the requested directory name.
    Absolute ``--basetemp`` values are left alone: that is a deliberate
    override.
    """
    given = config.option.basetemp
    if given is None:
        return
    given_str = str(given)
    if os.path.isabs(given_str):
        return
    name = Path(given_str).name or "pytest-basetemp"
    relocated = Path(tempfile.gettempdir()) / name
    config.issue_config_time_warning(
        f"--basetemp={given_str} is relative; pytest would resolve it against "
        f"the working directory. Using {relocated} instead to keep the repo clean.",
        stacklevel=2,
    )
    config.option.basetemp = str(relocated)


def pytest_sessionfinish(session, exitstatus) -> None:
    """Remove every tempfile.mkdtemp() directory created during the run."""
    for path in _created_scratch:
        shutil.rmtree(path, ignore_errors=True)
    _created_scratch.clear()
