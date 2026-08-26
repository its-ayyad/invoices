"""Alembic environment.

Connects as the **owner** role (``DATABASE_URL_MIGRATE``), not as the
application role. That is deliberate and load-bearing: a table's owner bypasses
row-level security in PostgreSQL, so migrations can create, backfill, and verify
across all tenants, while the API -- connecting as ``chase_app`` -- cannot.
Running migrations as the application role would appear to work and would leave
every RLS policy in the schema inert.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from chase.config import get_settings

# Importing the package registers every model on Base.metadata. A model that is
# not imported is invisible to autogenerate, which then silently omits its table.
from chase.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

config.set_main_option("sqlalchemy.url", get_settings().database_url_migrate)


def include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Keep autogenerate focused on our own schema.

    PostgreSQL extensions bring their own objects (CITEXT's operator classes, for
    instance). Reflecting those into a revision would produce migrations that
    try to drop parts of an extension.
    """
    if type_ == "table" and name in {"spatial_ref_sys"}:
        return False
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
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
            compare_server_default=True,
            include_object=include_object,
            # One revision per logical change, applied in one transaction, so a
            # failure leaves no half-migrated schema behind (DATA_MODEL 6).
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
