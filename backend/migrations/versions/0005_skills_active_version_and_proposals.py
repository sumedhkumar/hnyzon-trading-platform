"""skills: active version pointer, strategy pinning, diff proposals

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-24 15:47:45.331986
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
import app.platform.db.types

from app.platform.db import ddl
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "skill_diff_proposal",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("skill_id", sa.Uuid(), nullable=False),
        sa.Column("base_version", sa.String(length=32), nullable=False),
        sa.Column("diff", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column(
            "evidence_trade_ids",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("proposed_by", sa.String(length=100), nullable=False),
        sa.Column("created_at", app.platform.db.types.UtcDateTime(), nullable=False),
        sa.Column("decided_by", sa.String(length=100), nullable=True),
        sa.Column("decided_at", app.platform.db.types.UtcDateTime(), nullable=True),
        sa.Column("resulting_version", sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(
            ["skill_id"], ["skill.id"], name=op.f("fk_skill_diff_proposal_skill_id_skill")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_skill_diff_proposal_tenant_id_tenant")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_skill_diff_proposal")),
    )
    op.create_index(
        op.f("ix_skill_diff_proposal_tenant_id"), "skill_diff_proposal", ["tenant_id"], unique=False
    )
    op.add_column("skill", sa.Column("active_version", sa.String(length=32), nullable=True))
    op.add_column(
        "strategy_skill",
        sa.Column("pinned", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in ddl.pg_rls_up("skill_diff_proposal"):
            op.execute(stmt)
        for stmt in ddl.pg_grants_up(
            select_insert=("skill_diff_proposal",), update_delete=("skill_diff_proposal",)
        ):
            op.execute(stmt)
        # skill history is immutable from now on: a published version is never edited, only superseded
        for stmt in ddl.pg_append_only_up("skill_version"):
            op.execute(stmt)
        for stmt in ddl.pg_revoke_mutation_up(("skill_version",)):
            op.execute(stmt)
    else:
        for stmt in ddl.sqlite_append_only_up("skill_version"):
            op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in ddl.pg_table_down("skill_diff_proposal", append_only=False):
            op.execute(stmt)
        for stmt in (
            'DROP TRIGGER IF EXISTS trg_skill_version_append_only ON "skill_version"',
            'DROP TRIGGER IF EXISTS trg_skill_version_no_truncate ON "skill_version"',
        ):
            op.execute(stmt)
    else:
        for stmt in ddl.sqlite_append_only_down("skill_version"):
            op.execute(stmt)
    op.drop_column("strategy_skill", "pinned")
    op.drop_column("skill", "active_version")
    op.drop_index(op.f("ix_skill_diff_proposal_tenant_id"), table_name="skill_diff_proposal")
    op.drop_table("skill_diff_proposal")
