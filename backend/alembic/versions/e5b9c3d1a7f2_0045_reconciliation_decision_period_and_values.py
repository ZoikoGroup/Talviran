"""0045_reconciliation_decision_period_and_values

Records, on every reconciliation decision, the period it was about
(valid_range) and, for a CONFLICT, what each source said
(conflicting_values: [{source_code, observation_id, value}]). Without the
period a conflict on a daily series (GBP/USD on 22 Sep) could not be tied
to the fact for that day, so an open conflict could never be shown next to
the value it disputes (TAL-GAP-001 G07 "show conflict", plan item 1.9).

Both nullable: decisions written before this migration have neither, and
are simply not matched to a period - no backfill, since the period was
never recorded and must not be guessed.

Revision ID: e5b9c3d1a7f2
Revises: d3a8f1c2b7e4
Create Date: 2026-12-10
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "e5b9c3d1a7f2"
down_revision: str | Sequence[str] | None = "d3a8f1c2b7e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "reconciliation_decision",
        sa.Column("valid_range", postgresql.TSTZRANGE(), nullable=True),
        schema="market",
    )
    op.add_column(
        "reconciliation_decision",
        sa.Column("conflicting_values", postgresql.JSONB(), nullable=True),
        schema="market",
    )
    op.create_index(
        "ix_reconciliation_decision_subject_metric_created",
        "reconciliation_decision",
        ["subject_id", "metric_id", "created_at"],
        schema="market",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_reconciliation_decision_subject_metric_created",
        table_name="reconciliation_decision",
        schema="market",
    )
    op.drop_column("reconciliation_decision", "conflicting_values", schema="market")
    op.drop_column("reconciliation_decision", "valid_range", schema="market")
