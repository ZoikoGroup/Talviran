"""0052_source_modified_at

Plan item 2.5 (TAL-GAP-002 §9 INT-03.4): market replay needs to know when
a value was public. Verified live 2026-12-25: no daily price or yield
source Talvrin reads states when a value was first published. The US
Treasury par-yield feed's per-record <updated> and the Bank of England
curve file's Last-Modified are last-change times (224 of the Treasury's
2026 records show a 24 Nov 2026 bulk reload, including 2 January's). So
market.source_artifact.source_modified_at keeps the source's own
Last-Modified: the fetched content was public no later than then, a bound
like Talvrin's own fetch time and sometimes earlier - never treated as the
publication time (published_at keeps that, where a source states one).

Revision ID: f3c8d1a7b5e2
Revises: e2b7c4f9a6d1
Create Date: 2026-12-25 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f3c8d1a7b5e2"
down_revision: str | Sequence[str] | None = "e2b7c4f9a6d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "source_artifact",
        sa.Column("source_modified_at", sa.DateTime(timezone=True), nullable=True),
        schema="market",
    )


def downgrade() -> None:
    op.drop_column("source_artifact", "source_modified_at", schema="market")
