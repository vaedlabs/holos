"""Ruff checks every file: R13 squashed the last old code, the pre-rebuild migrations, so
nothing is left out; and only Settings reads the environment."""

import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

BACKEND = Path(__file__).resolve().parents[2]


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


def test_ruff_leaves_out_nothing():
    """R10 took the app's old files off the list as it rewrote them and R13 squashed the old
    migrations: a file left out again would hide whatever it gets wrong."""
    config = tomllib.loads((BACKEND / "ruff.toml").read_text())
    assert config["line-length"] == 100  # the file is read
    assert "exclude" not in config and "extend-exclude" not in config
