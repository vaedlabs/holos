"""Secrets reach only the code that uses them, and never a log, a print or a message (R10).

Settings hides them from its own printed form (test_settings.py); this reads the code so a
single secret can't be written out either: each secret field is read only in the modules
listed here, for the reason given, and never inside a log call, a print, an f-string or an
exception's message; Settings is never copied out whole (`asdict`, `vars`, `__dict__`). A new
use of a secret is added to USES with its reason, which is the review it needs.
"""

import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"

# Each secret field, and the modules that may read it; app/observability/logs.py reads them
# all, to mask them in every log line (R14)
LOGS = "app/observability/logs.py"
USES = {
    "session_secret": {LOGS, "app/orchestration/principal.py",  # derives each CSRF token
                       "app/storage/guest_history.py"},  # signs a guest's history (C.8)
    "ip_salt_secret": {LOGS, "app/orchestration/principal.py"},  # hashes the client IP (C.12)
    "turnstile_secret": {LOGS, "app/orchestration/sessions.py"},  # verifies a Turnstile token
    "turnstile_interactive_secret": {LOGS, "app/orchestration/sessions.py"},
    "database_url": {LOGS, "app/data/engine.py"},  # the engines' connection
    "openai_api_key": {LOGS, "app/orchestration/services.py"},  # the OpenAI provider
    "tavily_api_key": {LOGS, "app/orchestration/services.py",  # whether web search is on
                       "app/agents/tools/web_search.py"},  # the Tavily client
    "object_store": {LOGS, "app/storage/images.py"},  # the photo store's credentials
}
LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical", "log"}


def _files():
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(BACKEND).as_posix()
        if rel != "app/config/settings.py":
            yield rel, ast.parse(path.read_text(), filename=rel)


def _secret_reads(node):
    return [n for n in ast.walk(node) if isinstance(n, ast.Attribute) and n.attr in USES]


def _writes_out(node) -> bool:
    """A log call, a print, an f-string or a raised exception: text that leaves the process."""
    if isinstance(node, ast.JoinedStr | ast.Raise):
        return True
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id == "print":
            return True
        if isinstance(func, ast.Attribute) and func.attr in LOG_METHODS:
            return True
    return False


def test_each_secret_is_read_only_where_it_is_used():
    found = {}
    for rel, tree in _files():
        for node in _secret_reads(tree):
            found.setdefault(node.attr, set()).add(rel)
    for name, files in found.items():
        extra = sorted(files - USES[name])
        assert not extra, f"{name} read in {extra}: add it to USES with why"


def test_no_secret_is_logged_printed_or_put_in_a_message():
    for rel, tree in _files():
        for node in ast.walk(tree):
            if _writes_out(node):
                leaked = [n.attr for n in _secret_reads(node)]
                assert not leaked, f"{rel}:{node.lineno} writes out {leaked}"


def test_settings_is_never_copied_out_whole():
    for rel, tree in _files():
        for node in ast.walk(tree):
            target = None
            copies = ("asdict", "dataclasses.asdict", "vars")
            if isinstance(node, ast.Call) and ast.unparse(node.func) in copies and node.args:
                target = node.args[0]
            elif isinstance(node, ast.Attribute) and node.attr == "__dict__":
                target = node.value
            if target is not None:
                text = ast.unparse(target)
                assert "settings" not in text.lower(), f"{rel}:{node.lineno} copies out {text}"


def test_the_checks_see_the_code():
    # Guards against a scan that silently finds nothing
    reads = {n.attr for _, tree in _files() for n in _secret_reads(tree)}
    assert {"openai_api_key", "database_url", "session_secret"} <= reads
