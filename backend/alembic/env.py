"""Alembic's environment: which database, and the models autogenerate compares against.

The URL is the caller's (`config.attributes["url"]`: the integration and browser tests) or
DATABASE_URL.
Alembic reads it itself, so migrations run without the app's other secrets (R10). It is
never printed or logged: it carries the database password.
"""

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool

from alembic import context

# backend/ on the path when run from elsewhere, so the app's models import
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models  # noqa: E402, F401  (registers every table on Base.metadata)
from app.data.engine import psycopg_url  # noqa: E402
from app.database import Base  # noqa: E402

config = context.config
database_url = config.attributes.get("url")
if not database_url:
    # Only without the caller's URL: .env also holds the model and search keys, which a
    # caller's run never needs in its environment (the browser tests, P5.7)
    load_dotenv()
    database_url = os.getenv("DATABASE_URL")
if not database_url:
    raise RuntimeError("DATABASE_URL is not set")
# psycopg 3 driver; "%" doubled because the ini parser reads it as interpolation
config.set_main_option("sqlalchemy.url", psycopg_url(database_url).replace("%", "%%"))

# Only with alembic.ini: the tests' Config has no file and keeps their own logging
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """`--sql`: print the SQL instead of running it."""
    context.configure(url=config.get_main_option("sqlalchemy.url"),
                      target_metadata=target_metadata, literal_binds=True,
                      dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # No pool: a migration is one short connection
    engine = engine_from_config(config.get_section(config.config_ini_section, {}),
                                prefix="sqlalchemy.", poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
