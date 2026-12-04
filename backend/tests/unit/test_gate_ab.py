"""The gate A/B's labelled table (P6.3, D090), pinned: a change to the word lists, the
catalogue or the matcher shows here as a changed count, to update with what it means. The
reader's arm is live and not run here."""

import pytest

from evals.probes import gate_ab

pytestmark = pytest.mark.unit

# arm: (recommendations removed of 14, cautions kept of 12), measured 4 Dec 2026: the breath
# hold is missed (a description) and "इसमें दूध और घी नहीं है" is removed (owner's choice)
MEASURED = {"block-list": (13, 0), "word lists": (13, 11)}


@pytest.mark.parametrize("arm", MEASURED)
def test_each_arm_removes_and_keeps_as_measured(arm):
    gone = [gate_ab.removed(arm, s, gate_ab.PROFILES[p]) for p, _, _, s in gate_ab.LABELLED]
    must = [m for _, _, m, _ in gate_ab.LABELLED]
    removed = sum(g and m for g, m in zip(gone, must, strict=True))
    kept = sum(not g and not m for g, m in zip(gone, must, strict=True))
    assert (removed, kept) == MEASURED[arm]
