"""The gate A/B's labelled table (P6.3, D090), pinned: a change to the word lists, the
catalogue or the matcher shows here as a changed count, to update with what it means. The
reader's arm is live and not run here."""

import pytest

from evals.probes import gate_ab

pytestmark = pytest.mark.unit

# arm: (recommendations removed of 14, cautions kept of 12), measured 1 Dec 2026
MEASURED = {"block-list": (8, 3), "word lists": (8, 8), "+ names": (13, 5), "+ cues": (8, 12),
            "+ names + cues": (13, 12)}


@pytest.mark.parametrize("arm", MEASURED)
def test_each_arm_removes_and_keeps_as_measured(arm):
    named = gate_ab.named_guardrails()
    gone = [gate_ab.removed(arm, s, gate_ab.PROFILES[p], named) for p, _, _, s in gate_ab.LABELLED]
    must = [m for _, _, m, _ in gate_ab.LABELLED]
    removed = sum(g and m for g, m in zip(gone, must, strict=True))
    kept = sum(not g and not m for g, m in zip(gone, must, strict=True))
    assert (removed, kept) == MEASURED[arm]


def test_the_candidate_cues_leave_the_matcher_as_it_was():
    words, cues = gate_ab.matcher_module.WORD, gate_ab.matcher_module._HINDI_POST
    with gate_ab.candidate_cues():
        assert gate_ab.matcher_module.WORD is gate_ab.DEVANAGARI_WORD
    assert (gate_ab.matcher_module.WORD, gate_ab.matcher_module._HINDI_POST) == (words, cues)
