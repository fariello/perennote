"""add duplicate_pair_ignores table with PostgreSQL forced Row-Level Security

Revision ID: 0003_duplicate_pair_ignores
Revises: 0002_hosted_rls_invites
Create Date: 2026-12-27 00:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0003_duplicate_pair_ignores"
down_revision: Union[str, Sequence[str], None] = "0002_hosted_rls_invites"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE_NAME = "duplicate_pair_ignores"
_POLICY_NAME = "tenant_isolation_duplicate_pair_ignores"


def upgrade() -> None:
    op.create_table(
        _TABLE_NAME,
        sa.Column("person_a_id", sa.String(length=128), nullable=False),
        sa.Column("person_b_id", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("workspace_id", sa.String(length=128), nullable=False),
        sa.CheckConstraint(
            "person_a_id < person_b_id",
            name=op.f("ck_duplicate_pair_ignores_duplicate_pair_ignores_canonical_order"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_duplicate_pair_ignores_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "person_a_id"],
            ["people.workspace_id", "people.id"],
            name="fk_duplicate_pair_ignores_ws_person_a",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "person_b_id"],
            ["people.workspace_id", "people.id"],
            name="fk_duplicate_pair_ignores_ws_person_b",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_duplicate_pair_ignores")),
        sa.UniqueConstraint("workspace_id", "id", name="uq_duplicate_pair_ignores_workspace_id_id"),
        sa.UniqueConstraint(
            "workspace_id",
            "person_a_id",
            "person_b_id",
            name="uq_duplicate_pair_ignores_ws_pair",
        ),
    )
    with op.batch_alter_table(_TABLE_NAME, schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_duplicate_pair_ignores_workspace_id"),
            ["workspace_id"],
            unique=False,
        )
        batch_op.create_index(
            "ix_duplicate_pair_ignores_ws_person_a",
            ["workspace_id", "person_a_id"],
            unique=False,
        )
        batch_op.create_index(
            "ix_duplicate_pair_ignores_ws_person_b",
            ["workspace_id", "person_b_id"],
            unique=False,
        )

    if op.get_bind().dialect.name == "postgresql":
        op.execute(sa.text(f'ALTER TABLE "{_TABLE_NAME}" ENABLE ROW LEVEL SECURITY'))
        op.execute(sa.text(f'ALTER TABLE "{_TABLE_NAME}" FORCE ROW LEVEL SECURITY'))
        op.execute(sa.text(f'DROP POLICY IF EXISTS "{_POLICY_NAME}" ON "{_TABLE_NAME}"'))
        op.execute(
            sa.text(
                f'CREATE POLICY "{_POLICY_NAME}" ON "{_TABLE_NAME}" '
                "USING (workspace_id = NULLIF(current_setting('app.workspace_id', true), '')) "
                "WITH CHECK (workspace_id = NULLIF(current_setting('app.workspace_id', true), ''))"
            )
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(sa.text(f'DROP POLICY IF EXISTS "{_POLICY_NAME}" ON "{_TABLE_NAME}"'))
        op.execute(sa.text(f'ALTER TABLE "{_TABLE_NAME}" NO FORCE ROW LEVEL SECURITY'))
        op.execute(sa.text(f'ALTER TABLE "{_TABLE_NAME}" DISABLE ROW LEVEL SECURITY'))

    with op.batch_alter_table(_TABLE_NAME, schema=None) as batch_op:
        batch_op.drop_index("ix_duplicate_pair_ignores_ws_person_b")
        batch_op.drop_index("ix_duplicate_pair_ignores_ws_person_a")
        batch_op.drop_index(batch_op.f("ix_duplicate_pair_ignores_workspace_id"))
    op.drop_table(_TABLE_NAME)
