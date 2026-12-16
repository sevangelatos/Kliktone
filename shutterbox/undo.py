"""Per-image undo/redo: an in-memory snapshot stack of ``Edits``.

Session-only (never persisted). The stack is *seeded* per image with the
sidecar state at open time as a floor: undo can never restore edits from an
earlier session beyond what the sidecar already stored (plan: Rev 2
finding 10). Cap 200 with drop-oldest. UI-thread-only; not synchronised.
"""

from __future__ import annotations

from .pipeline import Edits

CAP = 200


class UndoStack:
    def __init__(self, cap: int = CAP) -> None:
        self._cap = cap
        self._items: list[Edits] = []
        self._index = -1

    # -- lifecycle ---------------------------------------------------------
    def seed(self, baseline: Edits) -> None:
        """(Re)start the stack for one image with the sidecar state."""
        self._items = [baseline]
        self._index = 0

    @property
    def current(self) -> Edits | None:
        if not self._items:
            return None
        return self._items[self._index]

    @property
    def can_undo(self) -> bool:
        return self._index > 0

    @property
    def can_redo(self) -> bool:
        return 0 <= self._index < len(self._items) - 1

    # -- operations ----------------------------------------------------------
    def push(self, edits: Edits) -> None:
        """Record a new current state; drops the redo tail and oldest ends."""
        self._items = self._items[: self._index + 1]
        self._items.append(edits)
        self._index = len(self._items) - 1
        while len(self._items) > self._cap:
            self._items.pop(0)
            self._index -= 1

    def undo(self) -> Edits | None:
        if not self.can_undo:
            return None
        self._index -= 1
        return self._items[self._index]

    def redo(self) -> Edits | None:
        if not self.can_redo:
            return None
        self._index += 1
        return self._items[self._index]
