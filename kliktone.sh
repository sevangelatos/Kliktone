#!/bin/sh
# Kliktone launcher.
#
# Runs the `kliktone` entry point inside this project's uv-managed
# environment. Dependencies come from this directory's pyproject.toml
# (pinned by uv.lock); `uv` creates or updates the virtualenv on demand, so
# there is nothing to install by hand.
#
# The project root is resolved from the location of this script, so it works
# from any current directory and follows symlinks (you can put a link on your
# PATH, e.g. ~/bin/kliktone).
#
# Usage:
#   ./kliktone.sh            # open the last folder (restored from settings)
#   ./kliktone.sh /photos    # open a specific folder
set -eu

# Canonical path of this script (resolves symlinks); its directory is the root.
SELF="$(readlink -f -- "$0")"
ROOT="$(cd -- "$(dirname -- "$SELF")" && pwd)"

exec uv run --project "$ROOT" kliktone "$@"
