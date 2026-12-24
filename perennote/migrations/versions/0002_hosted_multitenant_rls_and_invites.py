"""hosted multi-tenant tables and PostgreSQL forced Row-Level Security

Revision ID: 0002_hosted_rls_invites
Revises: 0001_initial_v1_schema
Create Date: 2026-12-24 00:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from perennote.models import RLS_PROTECTED_TABLES


# revision identifiers, used by Alembic.
revision: str = "0002_hosted_rls_invites"
down_revision: Union[str, Sequence[str], None] = "0001_initial_v1_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _rls_policy_name(table_name: str) -> str:
    return f"tenant_isolation_{table_name}"


def upgrade() -> None:
    op.create_table(
        "invites",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("code_hash", sa.String(length=128), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("workspace_id", sa.String(length=128), nullable=True),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=False),
        sa.Column("uses_count", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("role IN ('owner', 'member')", name=op.f("ck_invites_invites_role_valid")),
        sa.CheckConstraint("max_uses >= 1", name=op.f("ck_invites_invites_max_uses_positive")),
        sa.CheckConstraint(
            "uses_count >= 0 AND uses_count <= max_uses",
            name=op.f("ck_invites_invites_uses_count_bounds"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_invites_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invites")),
    )
    with op.batch_alter_table("invites", schema=None) as batch_op:
        batch_op.create_index("ix_invites_code_hash", ["code_hash"], unique=True)
        batch_op.create_index("ix_invites_workspace_id", ["workspace_id"], unique=False)

    op.create_table(
        "workspace_rate_limits",
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("max_requests", sa.Integer(), nullable=False),
        sa.Column("window_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("workspace_id", sa.String(length=128), nullable=False),
        sa.CheckConstraint(
            "category IN ('llm_generation', 'outbound_mail')",
            name=op.f("ck_workspace_rate_limits_workspace_rate_limits_category_valid"),
        ),
        sa.CheckConstraint(
            "max_requests >= 0",
            name=op.f("ck_workspace_rate_limits_workspace_rate_limits_max_requests_nonneg"),
        ),
        sa.CheckConstraint(
            "window_seconds >= 1",
            name=op.f("ck_workspace_rate_limits_workspace_rate_limits_window_seconds_pos"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_workspace_rate_limits_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workspace_rate_limits")),
        sa.UniqueConstraint("workspace_id", "id", name="uq_workspace_rate_limits_workspace_id_id"),
        sa.UniqueConstraint("workspace_id", "category", name="uq_workspace_rate_limits_ws_category"),
    )
    with op.batch_alter_table("workspace_rate_limits", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_workspace_rate_limits_workspace_id"),
            ["workspace_id"],
            unique=False,
        )

    op.create_table(
        "rate_limit_events",
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("actor_user_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("workspace_id", sa.String(length=128), nullable=False),
        sa.CheckConstraint(
            "category IN ('llm_generation', 'outbound_mail')",
            name=op.f("ck_rate_limit_events_rate_limit_events_category_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_rate_limit_events_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rate_limit_events")),
        sa.UniqueConstraint("workspace_id", "id", name="uq_rate_limit_events_workspace_id_id"),
    )
    with op.batch_alter_table("rate_limit_events", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_rate_limit_events_workspace_id"),
            ["workspace_id"],
            unique=False,
        )
        batch_op.create_index(
            "ix_rate_limit_events_ws_cat_created",
            ["workspace_id", "category", "created_at"],
            unique=False,
        )

    # PostgreSQL-only forced Row-Level Security across all 22 core tenant-scoped
    # tables plus hosted tenant-scoped rate-limit tables. Guarded strictly by
    # dialect.name == "postgresql" so solo SQLite migrations remain 100% green.
    if op.get_bind().dialect.name == "postgresql":
        for table_name in RLS_PROTECTED_TABLES:
            policy_name = _rls_policy_name(table_name)
            op.execute(sa.text(f'ALTER TABLE "{table_name}" ENABLE ROW LEVEL SECURITY'))
            op.execute(sa.text(f'ALTER TABLE "{table_name}" FORCE ROW LEVEL SECURITY'))
            op.execute(sa.text(f'DROP POLICY IF EXISTS "{policy_name}" ON "{table_name}"'))
            op.execute(
                sa.text(
                    f'CREATE POLICY "{policy_name}" ON "{table_name}" '
                    "USING (workspace_id = NULLIF(current_setting('app.workspace_id', true), '')) "
                    "WITH CHECK (workspace_id = NULLIF(current_setting('app.workspace_id', true), ''))"
                )
            )

        # Narrow SECURITY DEFINER lookup helper owned by the migration role so the
        # non-owner NOBYPASSRLS web role can resolve a returning user's existing
        # membership during OIDC callback without weakening RLS on user_memberships.
        op.execute(
            sa.text(
                """
                CREATE OR REPLACE FUNCTION perennote_lookup_membership(
                    p_user_id TEXT,
                    p_email TEXT
                )
                RETURNS TABLE (
                    workspace_id VARCHAR(128),
                    user_id VARCHAR(255),
                    email VARCHAR(320),
                    role VARCHAR(32),
                    is_instance_admin BOOLEAN,
                    status VARCHAR(32)
                )
                LANGUAGE sql
                SECURITY DEFINER
                SET search_path = pg_catalog, public
                AS $$
                    SELECT
                        um.workspace_id,
                        um.user_id,
                        um.email,
                        um.role,
                        um.is_instance_admin,
                        um.status
                    FROM user_memberships AS um
                    WHERE um.user_id = p_user_id
                       OR (p_email <> '' AND lower(um.email) = lower(p_email))
                    ORDER BY
                        CASE WHEN um.user_id = p_user_id THEN 0 ELSE 1 END,
                        um.created_at ASC,
                        um.id ASC
                    LIMIT 1;
                $$
                """
            )
        )
        op.execute(
            sa.text(
                "REVOKE ALL ON FUNCTION perennote_lookup_membership(TEXT, TEXT) FROM PUBLIC"
            )
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            sa.text("DROP FUNCTION IF EXISTS perennote_lookup_membership(TEXT, TEXT)")
        )
        for table_name in reversed(RLS_PROTECTED_TABLES):
            policy_name = _rls_policy_name(table_name)
            op.execute(sa.text(f'DROP POLICY IF EXISTS "{policy_name}" ON "{table_name}"'))
            op.execute(sa.text(f'ALTER TABLE "{table_name}" NO FORCE ROW LEVEL SECURITY'))
            op.execute(sa.text(f'ALTER TABLE "{table_name}" DISABLE ROW LEVEL SECURITY'))

    with op.batch_alter_table("rate_limit_events", schema=None) as batch_op:
        batch_op.drop_index("ix_rate_limit_events_ws_cat_created")
        batch_op.drop_index(batch_op.f("ix_rate_limit_events_workspace_id"))
    op.drop_table("rate_limit_events")

    with op.batch_alter_table("workspace_rate_limits", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_workspace_rate_limits_workspace_id"))
    op.drop_table("workspace_rate_limits")

    with op.batch_alter_table("invites", schema=None) as batch_op:
        batch_op.drop_index("ix_invites_workspace_id")
        batch_op.drop_index("ix_invites_code_hash")
    op.drop_table("invites")
