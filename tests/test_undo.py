"""Stage 1 checks for undo.py."""

from __future__ import annotations

from shutterbox.pipeline import Edits
from shutterbox.undo import CAP, UndoStack

A = Edits()
B = Edits(exposure_ev=1 / 3)
C = Edits(exposure_ev=2 / 3, wb_gain=(1.3, 1.0, 0.75))


def test_push_undo_redo_ordering():
    st = UndoStack()
    st.seed(A)
    assert st.current == A
    assert not st.can_undo and not st.can_redo
    st.push(B)
    st.push(C)
    assert st.current == C
    assert st.can_undo and not st.can_redo
    assert st.undo() == B
    assert st.undo() == A
    assert not st.can_undo  # floor reached
    assert st.undo() is None
    assert st.redo() == B
    assert st.redo() == C
    assert not st.can_redo
    assert st.redo() is None


def test_push_after_undo_truncates_redo_tail():
    st = UndoStack()
    st.seed(A)
    st.push(B)
    st.push(C)
    st.undo()
    st.push(Edits(exposure_ev=-1.0))
    assert not st.can_redo
    assert st.undo() == B
    assert st.undo() == A


def test_cap_drops_oldest():
    st = UndoStack(cap=5)
    st.seed(A)
    for i in range(10):
        st.push(Edits(exposure_ev=i / 3 if i else 0.0))
    # cap 5: [e3? ...] only the newest 5 survive, index at newest
    seen = []
    while st.can_undo:
        seen.append(st.undo())
    assert len(seen) == 4  # 5 items total -> 4 undos back to the floor
    assert seen[-1] == st.current


def test_default_cap_is_200():
    assert CAP == 200
    st = UndoStack()
    st.seed(A)
    for i in range(250):
        st.push(Edits(exposure_ev=(i % 30) / 3))
    n = 0
    while st.can_undo:
        st.undo()
        n += 1
    assert n == 199  # 200 items -> 199 undos to the floor


def test_seeded_floor_stops_at_sidecar_baseline():
    st = UndoStack()
    baseline = Edits(exposure_ev=1 / 3, wb_gain=(1.3, 1.0, 0.75))  # from sidecar
    st.seed(baseline)
    st.push(Edits(exposure_ev=2 / 3))
    st.push(Edits(exposure_ev=1.0))
    assert st.undo() == Edits(exposure_ev=2 / 3)
    assert st.undo() == baseline
    assert not st.can_undo
    assert st.undo() is None  # floor: never crosses into pre-sidecar state


def test_snapshots_are_independent():
    st = UndoStack()
    st.seed(A)
    st.push(B)
    st.push(C)
    assert st.undo() == B
    assert st.undo() == A
    # frozen dataclass: a stored snapshot can never be mutated in place
    import dataclasses

    try:
        B.exposure_ev = 5.0  # type: ignore[misc]
        raise AssertionError("Edits must be frozen")
    except dataclasses.FrozenInstanceError:
        pass
