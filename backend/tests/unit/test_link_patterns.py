"""The gate's link patterns: the same output as before R24, without the per-start rescans
that took seconds on a 20,000-character run (R24, D101)."""
import random
import re

import pytest

from app.guardrails import gate

_TAIL = r"""(?:[^\s<>]*[^\s<>.,;:!?)\]'"])?"""
# The patterns before R24: right, but each start rescanned the run after it
OLD = {
    "SPACE_BEFORE_PUNCT": re.compile(r" +([.,;:!?])"),
    "EMAIL": re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    "MARKDOWN_LINK": re.compile(r"!?\[([^\]]*)\]\([^)]*\)"),
}
OLD_BARE_DOMAIN = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|in|co|info|biz|xyz|app|ly|me|gov|edu|ai|dev"
    r"|link|site|online|top|club|shop|uk|us)\b(?:/" + _TAIL + ")?", re.IGNORECASE)
PIECES = ["a", "B", "9", ".", "..", "-", "-.", " ", "  ", "@", "+", "_", "é", "ü", "!", ",",
          "/", "x/y", "com", "co", "uk", ".com", "COM", "www.", "[", "]", "(", ")", "](", "\t"]


def _texts(count: int) -> list[str]:
    pick = random.Random(24)
    return ["".join(pick.choice(PIECES) for _ in range(pick.randint(1, 16)))
            for _ in range(count)]


@pytest.mark.parametrize("name", OLD)
def test_each_pattern_finds_what_it_found_before(name: str) -> None:
    for text in _texts(20_000):
        if name == "MARKDOWN_LINK" and text.count("[") > 1:
            continue  # a label no longer holds a "[": the link still goes, its label differs
        assert getattr(gate, name).sub("<>", text) == OLD[name].sub("<>", text), text


def test_bare_domains_are_found_as_before() -> None:
    for text in _texts(20_000):
        assert gate._bare_domains(text, lambda m: "<>") == OLD_BARE_DOMAIN.sub("<>", text), text


def test_a_domain_after_another_alphabets_letters_still_goes() -> None:
    assert gate.strip_links("see münchen.example.com, a.b.co.uk/x.") == "see münchen., ."


def test_a_nested_label_keeps_its_inner_link_text() -> None:
    assert gate.strip_links("[a [b](u)") == "[a b"


class _Counting:
    def __init__(self) -> None:
        self.tries = 0

    def match(self, text: str, at: int) -> re.Match[str] | None:
        self.tries += 1
        return OLD_BARE_DOMAIN.match(text, at)


@pytest.mark.parametrize("run", ["a.", "a-", "-.", "é.", "a.a-"])
def test_a_long_run_is_tried_once_not_once_per_label(
        run: str, monkeypatch: pytest.MonkeyPatch) -> None:
    counting = _Counting()
    monkeypatch.setattr(gate, "BARE_DOMAIN", counting)
    gate.strip_links(run * 5_000)
    assert counting.tries <= 1
