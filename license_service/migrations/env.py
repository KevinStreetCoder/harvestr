"""Alembic environment.

Reads the DB URL from ``$TROVE_DATABASE_URL`` / ``$DATABASE_URL`` (never from
alembic.ini) and targets :data:`license_service.db.metadata`, so migrations and
the app schema can never drift.
"""

from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

# Make the `license_service` package importable whether alembic is run from the
# repo root or from inside the service dir / container.
_HERE = Path(__file__).resolve()
for candidate in (_HERE.parents[2], _HERE.parents[1]):  # repo root, and license_service/..
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from license_service.db import metadata  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

_url = os.environ.get("TROVE_DATABASE_URL") or os.environ.get("DATABASE_URL")
if not _url:
    raise RuntimeError("TROVE_DATABASE_URL / DATABASE_URL must be set to run migrations")
config.set_main_option("sqlalchemy.url", _url)

target_metadata = metadata


def run_migrations_offline() -> None:
    context.configure(
        url=_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
