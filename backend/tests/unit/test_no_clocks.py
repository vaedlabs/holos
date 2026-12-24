"""No clocks without the owner (CLAUDE.md, "No clocks"; R24, E097). Every timeout, sleep,
poll, TTL, deadline or timer in the code carries a `clock: <id>` comment naming its entry
in app/config/clocks.yaml, so a new one fails here until it has an approved entry; every
loop says what ends it (`ends:`), an event or a count (E097 #2)."""

import ast
import io
import re
import tokenize
from functools import cache
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
REGISTER = REPO / "backend/app/config/clocks.yaml"
ROOTS = ("backend/app", "evalkit/evalkit", "frontend/lib", "frontend/app", "frontend/components",
         "frontend/hooks", "backend/tests", "frontend/tests")
SELF = Path(__file__).resolve()

# The forms a clock takes (R24 step 1's scan, D101), and asyncio.wait's and SDKs' timeout=
PY_CLOCK = re.compile(
    r"sleep\(|\bwait_for\(|\btimeout\s*=|\.timeout\(|\btimeout_at\(|\bcall_later\(|"
    r"\bcall_at\(|\btimedelta\(|\bmake_interval\(|\binterval\s+'|\.poll\(|pg_sleep|"
    r"statement_timeout|lock_timeout|connect_timeout|keepalives?|tcp_user_timeout|"
    r"pool_timeout|deadlock_timeout|client_connection_check_interval|"
    r"\b[A-Z][A-Z0-9_]*_(?:S|MS|TTL|DAYS|SECONDS|MINUTES|HOURS)\s*[:=]")
JS_CLOCK = re.compile(r"\bsetTimeout\(|\bsetInterval\(|AbortSignal\.timeout|"
                      r"\b[A-Z][A-Z0-9_]*_(?:MS|S)\s*=")
TAG = re.compile(r"clock: ([a-z0-9_]+)")
YIELD = re.compile(r"sleep\(0\)|\btimeout=None\b")  # a turn of the loop, or no limit: no wait


def _files() -> list[Path]:
    out = []
    for root in ROOTS:
        for f in sorted((REPO / root).rglob("*")):
            if (f.suffix in (".py", ".js", ".mjs") and "node_modules" not in f.parts
                    and ".next" not in f.parts and f.resolve() != SELF):
                out.append(f)
    return out


def _code(line: str, js: bool) -> str:
    """The line without its comment (a `#` inside a string is rare enough here)."""
    i = line.find("//" if js else "#")
    return line if i < 0 else line[:i]


def _py_spans(tree: ast.AST) -> tuple[dict[int, tuple[int, int]], set[int]]:
    """Each line's statement (a compound one's header only), and the docstrings' lines."""
    spans: dict[int, tuple[int, int]] = {}
    docs: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                and body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            docs.update(range(body[0].lineno, (body[0].end_lineno or body[0].lineno) + 1))
        if not isinstance(node, ast.stmt):
            continue
        end = node.end_lineno or node.lineno
        if isinstance(body, list) and body:
            end = body[0].lineno - 1
        for n in range(node.lineno, end + 1):
            old = spans.get(n)
            if old is None or old[1] - old[0] > end - node.lineno:
                spans[n] = (node.lineno, end)
    return spans, docs


@cache
def scan() -> tuple[list[tuple[str, int, str, set[str]]], list[tuple[str, int, str, bool]]]:
    """Every clock line with the tags of its statement, and every loop with whether it
    says what ends it."""
    clocks, loops = [], []
    for f in _files():
        rel = str(f.relative_to(REPO))
        lines = f.read_text().splitlines()
        js = f.suffix != ".py"
        spans: dict[int, tuple[int, int]] = {}
        docs: set[int] = set()
        notes = dict(enumerate(lines, 1))  # JS: the whole line; Python: its comment only
        if not js:
            notes = {t.start[0]: t.string for t in tokenize.generate_tokens(
                io.StringIO(f.read_text()).readline) if t.type == tokenize.COMMENT}
            tree = ast.parse("\n".join(lines))
            spans, docs = _py_spans(tree)
            for node in ast.walk(tree):
                if isinstance(node, ast.While | ast.AsyncFor) and rel.startswith(
                        ("backend/app", "evalkit/evalkit")):
                    near = "\n".join(lines[max(node.lineno - 2, 0):node.body[0].lineno - 1])
                    loops.append((rel, node.lineno, lines[node.lineno - 1].strip(),
                                  "ends:" in near))
        for n, line in enumerate(lines, 1):
            if n in docs:
                continue
            code = _code(line, js)
            if js and re.match(r"\s*(while\s*\(|for await\b)", code) and rel.startswith(
                    "frontend/lib"):
                loops.append((rel, n, line.strip(), "ends:" in "\n".join(lines[max(n - 2, 0):n])))
            if not (JS_CLOCK if js else PY_CLOCK).search(code) or YIELD.search(code):
                continue
            first, last = spans.get(n, (n, n))
            above = lines[first - 2].strip() if first > 1 else ""
            # The statement's comments, and the line above it if that is a comment of its own
            near = [notes.get(i, "") for i in range(first, last + 1)]
            near += [above] if above.startswith(("#", "//")) else []
            clocks.append((rel, n, line.strip(), set(TAG.findall("\n".join(near)))))
    return clocks, loops


def register() -> dict[str, dict]:
    return {e["id"]: e for e in yaml.safe_load(REGISTER.read_text())["clocks"]}


def test_every_clock_names_its_entry():
    entries = register()
    untagged = [f"{f}:{n}: {line}" for f, n, line, tags in scan()[0] if not tags]
    unknown = [f"{f}:{n}: {t}" for f, n, _, tags in scan()[0] for t in tags if t not in entries]
    assert untagged == [], "a clock without `clock: <id>`: the owner approves it first"
    assert unknown == []


def test_the_app_uses_no_test_clock():
    tests = {i for i, e in register().items() if e["status"] == "test"}
    leaked = [f"{f}:{n}: {t}" for f, n, _, tags in scan()[0] for t in tags & tests
              if not f.startswith(("backend/tests", "frontend/tests"))]
    assert leaked == []


def test_no_clock_left_of_one_removed():
    gone = {i for i, e in register().items() if e["status"] in ("remove", "removed")}
    left = [f"{f}:{n}: {t}" for f, n, _, tags in scan()[0] for t in tags & gone]
    assert left == []


def test_every_entry_is_approved_and_used():
    used = {t for *_, tags in scan()[0] for t in tags}
    for i, e in register().items():
        if e["status"] in ("remove", "removed"):
            assert e.get("by"), i  # what replaced it
            continue
        assert e["status"] in ("kept", "rule", "calendar", "fake", "test"), i
        if e["status"] == "kept":
            assert str(e.get("approved", "")).startswith("owner"), i
        if e["status"] == "test":
            assert e.get("approved"), i
        # Tagged in the code, or a server's or library's own (in_code: false)
        assert i in used or e.get("in_code") is False or "pytest.ini" in e["where"], (
            f"{i}: no clock names it")


def test_every_loop_says_what_ends_it():
    """E097 #2: an open loop ends on an event or a count; the comment names which."""
    unsaid = [f"{f}:{n}: {line}" for f, n, line, said in scan()[1] if not said]
    assert unsaid == []


def test_the_scan_finds_an_untagged_clock(tmp_path, monkeypatch):
    """The checks above can fail: a sleep without its tag, and a loop without its end."""
    folder = tmp_path / "backend/app"
    folder.mkdir(parents=True)
    (folder / "x.py").write_text(
        "import asyncio\n\n\nasync def f():\n    while True:\n        await asyncio.sleep(1)\n"
        "    await asyncio.sleep(2)  # clock: request_deadline\n"
        '    await asyncio.sleep(3) or """# clock: request_deadline"""\n')
    monkeypatch.setattr("tests.unit.test_no_clocks.REPO", tmp_path)
    monkeypatch.setattr("tests.unit.test_no_clocks.ROOTS", ("backend/app",))
    scan.cache_clear()
    try:
        clocks, loops = scan()
    finally:
        scan.cache_clear()
    assert [(n, tags) for _, n, _, tags in clocks] == [
        (6, set()), (7, {"request_deadline"}), (8, set())]  # a string is no comment
    assert [(n, said) for _, n, _, said in loops] == [(5, False)]
