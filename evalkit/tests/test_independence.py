"""evalkit stands alone: it imports only the standard library, pydantic, PyYAML and itself,
so it can be copied or installed into another project unchanged."""

import ast
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "evalkit"
ALLOWED = {"pydantic", "yaml", "evalkit"}


def test_evalkit_imports_nothing_outside_the_standard_library_and_its_two_dependencies():
    found, files = {}, sorted(PACKAGE.rglob("*.py"))
    assert len(files) >= 8  # the scan reads the whole package
    for path in files:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top not in ALLOWED and top not in sys.stdlib_module_names:
                    found.setdefault(top, []).append(path.name)
    assert found == {}
