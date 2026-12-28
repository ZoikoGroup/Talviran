"""research.research_job.attempts: count claims, so a poison job is
quarantined (V34).

A research job whose worker died mid-way (crash, OOM, deploy) used to stay
RUNNING for good: nothing ever looked at it again. Each worker sweep now
returns such a job to the queue (jobs_service.recover_stale_jobs), and this
count is what stops a job that kills its worker every time from being
retried forever: after its third claim it is marked FAILED as quarantined
and reported by the ingestion run's job health check.

Revision ID: d4b8e2f6a1c3
Revises: b5e1f7a3c9d2
Create Date: 2026-12-27 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d4b8e2f6a1c3"
down_revision: str | Sequence[str] | None = "b5e1f7a3c9d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "research_job",
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        schema="research",
    )
    op.create_check_constraint(
        "ck_research_job_attempts_non_negative",
        "research_job",
        "attempts >= 0",
        schema="research",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_research_job_attempts_non_negative", "research_job", schema="research"
    )
    op.drop_column("research_job", "attempts", schema="research")
