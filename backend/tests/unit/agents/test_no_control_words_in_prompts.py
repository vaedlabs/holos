"""E075 (1): the text a model reads describes what was staged, never the screen. Told of
"the card below your reply", the coach repeated it where no card was (D067, D082).

Every string in `app/agents` (prompts, tool descriptions, tool results, retry texts),
docstrings aside, is read for the app's control words; comments aren't strings.
"""

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

AGENTS = Path(__file__).resolve().parents[3] / "app" / "agents"
# The control words, and the card's button labels as the card writes them
CONTROL = re.compile(
    r"(?i:\bcards?\b|\bbuttons?\b|\btap(?:s|ped|ping)?\b|\bclick\w*\b|\bpress\b(?!-)"
    r"|\b(?:below|under|above) (?:your|the|this) (?:reply|answer|message)\b)"
    r"|\b(?:Replace|Log again|Don't log|Confirm)\b")


def _strings(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
            and n.body and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant)}
    return [(n.lineno, n.value) for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]


def test_no_text_a_model_reads_names_the_apps_controls():
    found = [f"{path.relative_to(AGENTS)}:{line}: {match.group(0)!r}"
             for path in sorted(AGENTS.rglob("*.py"))
             for line, text in _strings(path)
             for match in CONTROL.finditer(text)]
    assert found == []


@pytest.mark.parametrize(("text", "named"), [
    ("It waits on the card below your reply.", True),
    ("tap Replace", True),
    ("press Confirm", True),
    ("choose Don't log", True),
    ("A press-up is a push-up.", False),  # an exercise, not a control
    ("Holos asks them whether it replaces the earlier one.", False),
    ("the catalogue below", False),
])
def test_the_word_list_both_ways(text, named):
    assert bool(CONTROL.search(text)) is named
