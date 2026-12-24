"""PostgreSQL role-separation and Row-Level Security (RLS) verification helpers.

Separates three PostgreSQL roles for hosted multi-tenant deployments:
1. ``migration_role``: owns the database schema, runs ``alembic upgrade head``,
   and owns the narrow ``SECURITY DEFINER`` pre-login membership lookup function
   (``NOSUPERUSER``, ``BYPASSRLS`` so ``FORCE ROW LEVEL SECURITY`` does not block
   pre-login lookups or migrations).
2. ``worker_role``: runs standalone ``perennote-worker`` processes with
   ``BYPASSRLS`` (not a superuser) so it can claim jobs across workspaces via
   ``FOR UPDATE SKIP LOCKED`` before switching into ``WorkspaceScopedSession``.
3. ``web_role``: non-owner, non-superuser, ``NOBYPASSRLS`` application role used
   by FastAPI HTTP handlers so PostgreSQL forced RLS enforces fail-closed
   ``app.workspace_id`` tenant isolation even on raw SQL queries.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from perennote.models import RLS_PROTECTED_TABLES, TENANT_SCOPED_TABLES

_PG_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def validate_pg_identifier(name: str, *, label: str = "identifier") -> str:
    """Validate a strict lowercase PostgreSQL SQL identifier to prevent SQL injection."""
    if not isinstance(name, str) or not _PG_IDENT_RE.match(name):
        raise ValueError(
            f"Invalid PostgreSQL {label} {name!r}; expected lowercase letters, digits, "
            "and underscores starting with a letter or underscore (max 63 chars)."
        )
    return name


def render_postgres_role_setup_sql(
    database_name: str,
    *,
    migration_role: str = "perennote_migrator",
    worker_role: str = "perennote_worker",
    web_role: str = "perennote_web",
    schema: str = "public",
) -> str:
    """Render operator SQL separating migration, worker, and non-owner ``NOBYPASSRLS`` web roles.

    Run the rendered SQL as a PostgreSQL cluster administrator when provisioning a
    hosted database, then run ``alembic upgrade head`` as ``migration_role``, run
    ``perennote-worker`` as ``worker_role``, and run the FastAPI web tier as ``web_role``.
    """
    db = validate_pg_identifier(database_name, label="database_name")
    mig = validate_pg_identifier(migration_role, label="migration_role")
    wrk = validate_pg_identifier(worker_role, label="worker_role")
    web = validate_pg_identifier(web_role, label="web_role")
    sch = validate_pg_identifier(schema, label="schema")

    if len({mig, wrk, web}) != 3:
        raise ValueError("migration_role, worker_role, and web_role must be distinct identifiers.")

    lines = [
        "-- Perennote hosted multi-tenant PostgreSQL role setup.",
        "-- Replace the placeholder passwords before executing.",
        f'CREATE ROLE "{mig}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS PASSWORD \'CHANGE_ME_MIGRATOR\';',
        f'CREATE ROLE "{wrk}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS PASSWORD \'CHANGE_ME_WORKER\';',
        f'CREATE ROLE "{web}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD \'CHANGE_ME_WEB\';',
        "",
        f'ALTER DATABASE "{db}" OWNER TO "{mig}";',
        f'GRANT CONNECT ON DATABASE "{db}" TO "{mig}", "{wrk}", "{web}";',
        f'GRANT USAGE, CREATE ON SCHEMA "{sch}" TO "{mig}";',
        f'GRANT USAGE ON SCHEMA "{sch}" TO "{wrk}", "{web}";',
        "",
        "-- Default privileges for tables created by the migration role:",
        f'ALTER DEFAULT PRIVILEGES FOR ROLE "{mig}" IN SCHEMA "{sch}" '
        f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{wrk}", "{web}";',
        f'ALTER DEFAULT PRIVILEGES FOR ROLE "{mig}" IN SCHEMA "{sch}" '
        f'GRANT USAGE, SELECT ON SEQUENCES TO "{wrk}", "{web}";',
        f'ALTER DEFAULT PRIVILEGES FOR ROLE "{mig}" IN SCHEMA "{sch}" '
        f'GRANT EXECUTE ON FUNCTIONS TO "{wrk}", "{web}";',
        "",
        "-- Grant privileges on already-migrated objects (run after alembic upgrade head):",
        f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "{sch}" TO "{wrk}", "{web}";',
        f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA "{sch}" TO "{wrk}", "{web}";',
        f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "{sch}" TO "{wrk}", "{web}";',
        "",
        "-- Ensure web_role cannot modify schema or own tenant tables:",
        f'REVOKE CREATE ON SCHEMA "{sch}" FROM "{web}";',
        f'REVOKE CREATE ON SCHEMA "{sch}" FROM PUBLIC;',
    ]
    return "\n".join(lines) + "\n"


def render_post_migration_grants_sql(
    *,
    worker_role: str = "perennote_worker",
    web_role: str = "perennote_web",
    schema: str = "public",
) -> list[str]:
    """Return idempotent GRANT statements to run after ``alembic upgrade head``."""
    wrk = validate_pg_identifier(worker_role, label="worker_role")
    web = validate_pg_identifier(web_role, label="web_role")
    sch = validate_pg_identifier(schema, label="schema")
    return [
        f'GRANT USAGE ON SCHEMA "{sch}" TO "{wrk}", "{web}"',
        f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "{sch}" TO "{wrk}", "{web}"',
        f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA "{sch}" TO "{wrk}", "{web}"',
        f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "{sch}" TO "{wrk}", "{web}"',
    ]


def verify_postgres_rls_status(
    connection: Connection,
    *,
    schema: str = "public",
    include_hosted_tenant_tables: bool = True,
) -> dict[str, Any]:
    """Inspect PostgreSQL ``pg_class`` and ``pg_policies`` to verify forced RLS and role posture."""
    if connection.dialect.name != "postgresql":
        raise ValueError("verify_postgres_rls_status requires a PostgreSQL connection.")

    sch = validate_pg_identifier(schema, label="schema")
    tables_to_check = (
        RLS_PROTECTED_TABLES if include_hosted_tenant_tables else TENANT_SCOPED_TABLES
    )

    role_row = connection.execute(
        text(
            "SELECT current_user, rolsuper, rolbypassrls "
            "FROM pg_roles WHERE rolname = current_user"
        )
    ).first()

    class_rows = connection.execute(
        text(
            "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, pg_get_userbyid(c.relowner) AS owner "
            "FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relkind = 'r'"
        ),
        {"schema": sch},
    ).all()
    class_map = {
        str(row[0]): {
            "rls_enabled": bool(row[1]),
            "rls_forced": bool(row[2]),
            "owner": str(row[3]),
        }
        for row in class_rows
    }

    policy_rows = connection.execute(
        text(
            "SELECT tablename, policyname, qual, with_check "
            "FROM pg_policies WHERE schemaname = :schema"
        ),
        {"schema": sch},
    ).all()
    policies_by_table: dict[str, list[dict[str, Any]]] = {}
    for row in policy_rows:
        policies_by_table.setdefault(str(row[0]), []).append(
            {
                "policyname": str(row[1]),
                "qual": str(row[2] or ""),
                "with_check": str(row[3] or ""),
            }
        )

    missing_rls: list[str] = []
    table_status: dict[str, Any] = {}
    for table_name in tables_to_check:
        info = class_map.get(table_name)
        pols = policies_by_table.get(table_name, [])
        ok = bool(info and info["rls_enabled"] and info["rls_forced"] and pols)
        if not ok:
            missing_rls.append(table_name)
        table_status[table_name] = {
            "rls_enabled": bool(info["rls_enabled"]) if info else False,
            "rls_forced": bool(info["rls_forced"]) if info else False,
            "owner": info["owner"] if info else None,
            "policies": pols,
        }

    return {
        "current_user": str(role_row[0]) if role_row else "",
        "is_superuser": bool(role_row[1]) if role_row else False,
        "bypassrls": bool(role_row[2]) if role_row else False,
        "all_tables_protected": len(missing_rls) == 0,
        "missing_rls_tables": missing_rls,
        "tables": table_status,
    }
