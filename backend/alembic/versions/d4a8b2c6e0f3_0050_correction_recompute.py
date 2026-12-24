"""0050_correction_recompute

Plan item 2.3 step 2 (TAL-GAP-002 INT-04.1: "recompute eligible
descendants in dependency order. Stop on conflicts or unapproved
methods"). calculation.correction_recompute records, for one material
correction, what happened to each calculation in its impact set
(market.correction_impact, migration 0049):

- RECOMPUTED: its own approved pipeline produced a new result, which
  superseded it (the old row is kept, SUPERSEDED, as always);
- UNCHANGED: recomputed from the corrected inputs to the same value;
- ALREADY_SUPERSEDED: a newer result had replaced it before the recompute;
- STOPPED: not recomputed - its method is not approved, its inputs are
  gone, or it has no recompute path (the reason says which);
- BLOCKED: not attempted, because a calculation it depends on stopped;
- REVIEWED: was STOPPED or BLOCKED, and a person reviewed it and kept the
  original (scripts/review_correction_recompute.py; review_note says why).

One row per (correction, calculation). A RECOMPUTED, UNCHANGED or
ALREADY_SUPERSEDED row is final. A STOPPED or BLOCKED row is retried by
each ingestion run, in place (attempts, updated_at), so approving a
method clears what it stopped; a REVIEWED row is never retried.

Revision ID: d4a8b2c6e0f3
Revises: c9f2a6e4b1d8
Create Date: 2026-12-24 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d4a8b2c6e0f3"
down_revision: str | Sequence[str] | None = "c9f2a6e4b1d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "correction_recompute",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("correction_event_id", sa.UUID(), nullable=False),
        sa.Column("calculation_result_id", sa.UUID(), nullable=False),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("new_calculation_result_id", sa.UUID(), nullable=True),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="1", nullable=False),
        sa.Column("review_note", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["correction_event_id"], ["market.correction_event.id"]),
        sa.ForeignKeyConstraint(
            ["calculation_result_id"], ["calculation.calculation_result.id"]
        ),
        sa.ForeignKeyConstraint(
            ["new_calculation_result_id"], ["calculation.calculation_result.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "correction_event_id", "calculation_result_id",
            name="uq_correction_recompute_result",
        ),
        sa.CheckConstraint(
            "outcome IN ('RECOMPUTED', 'UNCHANGED', 'ALREADY_SUPERSEDED', 'STOPPED', "
            "'BLOCKED', 'REVIEWED')",
            name="ck_correction_recompute_outcome",
        ),
        sa.CheckConstraint(
            "(outcome = 'REVIEWED') = (review_note IS NOT NULL)",
            name="ck_correction_recompute_review_note",
        ),
        schema="calculation",
    )


def downgrade() -> None:
    op.drop_table("correction_recompute", schema="calculation")
