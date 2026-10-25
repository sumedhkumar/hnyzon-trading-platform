"""equity snapshots (high-water mark and equity curve)

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-24 15:59:16.929944
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
import app.platform.db.types

from app.platform.db import ddl

revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "equity_snapshot",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("account_ref", sa.String(length=64), nullable=False),
        sa.Column("venue", sa.String(length=16), nullable=False),
        sa.Column("environment", sa.String(length=8), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("equity", app.platform.db.types.DecimalType(), nullable=False),
        sa.Column("balance", app.platform.db.types.DecimalType(), nullable=False),
        sa.Column("floating_pnl", app.platform.db.types.DecimalType(), nullable=False),
        sa.Column("realized_today", app.platform.db.types.DecimalType(), nullable=False),
        sa.Column("ts", app.platform.db.types.UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_equity_snapshot_tenant_id_tenant")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_equity_snapshot")),
    )
    op.create_index(
        op.f("ix_equity_snapshot_account_ref"), "equity_snapshot", ["account_ref"], unique=False
    )
    op.create_index(
        op.f("ix_equity_snapshot_tenant_id"), "equity_snapshot", ["tenant_id"], unique=False
    )
    op.create_index(op.f("ix_equity_snapshot_ts"), "equity_snapshot", ["ts"], unique=False)
    # risk_decision gains what is needed to execute it later (manual confirmation) without re-running the engine
    op.add_column(
        "risk_decision",
        sa.Column("entry_price", app.platform.db.types.DecimalType(), nullable=True),
    )
    op.add_column(
        "risk_decision",
        sa.Column("risk_amount", app.platform.db.types.DecimalType(), nullable=True),
    )
    op.add_column(
        "risk_decision",
        sa.Column("risk_pct_used", app.platform.db.types.DecimalType(), nullable=True),
    )
    op.add_column(
        "risk_decision", sa.Column("calibration_status", sa.String(length=20), nullable=True)
    )
    op.add_column(
        "risk_decision",
        sa.Column("pause_strategy", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in ddl.pg_rls_up("equity_snapshot"):
            op.execute(stmt)
        for stmt in ddl.pg_grants_up(select_insert=("equity_snapshot",)):
            op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for stmt in ddl.pg_table_down("equity_snapshot", append_only=False):
            op.execute(stmt)
    for column in (
        "pause_strategy",
        "calibration_status",
        "risk_pct_used",
        "risk_amount",
        "entry_price",
    ):
        op.drop_column("risk_decision", column)
    op.drop_index(op.f("ix_equity_snapshot_ts"), table_name="equity_snapshot")
    op.drop_index(op.f("ix_equity_snapshot_tenant_id"), table_name="equity_snapshot")
    op.drop_index(op.f("ix_equity_snapshot_account_ref"), table_name="equity_snapshot")
    op.drop_table("equity_snapshot")
