"""Alembic migration environment for Perennote (SQLite WAL + batch mode and PostgreSQL)."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool

from perennote.db_session import create_db_engine, resolve_database_url
from perennote.models import Base, UTCDateTime

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _render_item(type_: str, obj: object, autogen_context: object) -> str | bool:
    if type_ == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime(timezone=True)"
    return False


def _get_url() -> str:
    configured = (config.get_main_option("sqlalchemy.url") or "").strip()
    return resolve_database_url(configured or None)


def run_migrations_offline() -> None:
    """Run migrations in offline mode emitting SQL without a live DB connection."""
    url = _get_url()
    is_sqlite = url.startswith("sqlite")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=is_sqlite,
        compare_type=True,
        render_item=_render_item,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in online mode using a configured connection or dynamic engine."""
    existing_connection = config.attributes.get("connection")
    if existing_connection is not None:
        is_sqlite = existing_connection.dialect.name == "sqlite"
        context.configure(
            connection=existing_connection,
            target_metadata=target_metadata,
            render_as_batch=is_sqlite,
            compare_type=True,
            render_item=_render_item,
        )
        with context.begin_transaction():
            context.run_migrations()
        return

    url = _get_url()
    connectable = create_db_engine(url, poolclass=pool.NullPool)
    try:
        with connectable.connect() as connection:
            is_sqlite = connection.dialect.name == "sqlite"
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=is_sqlite,
                compare_type=True,
                render_item=_render_item,
            )

            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
