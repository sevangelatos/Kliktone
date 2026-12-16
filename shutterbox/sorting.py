"""Natural (digit-aware) sort keys, e.g. DSC_9779 < DSC_9780 < DSC_10000."""

from __future__ import annotations

import re

_DIGITS = re.compile(r"(\d+)")


def natural_key(name: str):
    """Sort key that compares embedded digit runs numerically.

    Text runs lower-case; digit runs become ints tagged with 0 so a digit
    run and a text run at the same position can never be compared against
    each other with mismatched types (``(0, int)`` vs ``(1, str)``).
    """
    return [
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in _DIGITS.split(name)
    ]
