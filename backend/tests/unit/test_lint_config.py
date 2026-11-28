"""Every file ruff leaves out must still exist: a deleted or moved file comes off the list
(Plan Part E #3), or the list hides what it no longer names."""

import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

BACKEND = Path(__file__).resolve().parents[2]


def test_every_file_ruff_leaves_out_exists():
    excluded = tomllib.loads((BACKEND / "ruff.toml").read_text())["extend-exclude"]
    assert excluded  # the list is read, not silently empty
    assert [path for path in excluded if not (BACKEND / path).exists()] == []


def test_only_settings_reads_the_environment():
    """Settings checks each value once at start-up (R10): a module reading os.getenv or
    os.environ itself would skip that, or read a value Settings rejected. Alembic reads
    DATABASE_URL itself, so migrations run without the app's other secrets."""
    allowed = {"app/config/settings.py", "alembic/env.py"}
    readers = set()
    for path in [*(BACKEND / "app").rglob("*.py"), BACKEND / "alembic" / "env.py"]:
        text = path.read_text()
        if "os.getenv" in text or "os.environ" in text or "load_dotenv(" in text:
            readers.add(path.relative_to(BACKEND).as_posix())
    assert "app/config/settings.py" in readers  # the scan sees the code
    assert readers - allowed == set()


def test_the_old_service_and_schema_folders_stay_gone():
    """R10 folded app/services/ into its two routers and moved app/schemas/ under
    app/routers/crud/: "schemas" means only agents/schemas.py and the CRUD models."""
    assert not (BACKEND / "app" / "services").exists()
    assert not (BACKEND / "app" / "schemas").exists()


def test_ruff_leaves_out_no_app_code():
    """R10 took every app/ file off the list as it was rewritten; only the old migrations stay,
    until R13 squashes them."""
    excluded = tomllib.loads((BACKEND / "ruff.toml").read_text())["extend-exclude"]
    assert [path for path in excluded if path.startswith("app/")] == []
