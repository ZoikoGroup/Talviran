"""0057: a starter watchlist is marked, so it never uses the plan's quota.

Revision ID: f2a8c4d6b9e1
Revises: e7c3a9f1d5b2
Create Date: 2026-12-27

Every account is given two starter watchlists (watchlist_service.
DEFAULT_PRESETS). The free plan allows two watchlists and counted those,
so a free user could not create one of their own (UAT-12, found by
tests/integration/test_watchlists_api.py). Existing starter lists are
recognised by their exact preset name and description.
"""

import sqlalchemy as sa

from alembic import op

revision = "f2a8c4d6b9e1"
down_revision = "e7c3a9f1d5b2"
branch_labels = None
depends_on = None

_PRESETS = (
    ("Global Sovereign 10Y", "Key sovereign benchmark 10-year yields and benchmark debt"),
    ("Major Indices & FX", "Primary equity indices and currency pairs"),
)


def upgrade() -> None:
    op.add_column(
        "watchlist",
        sa.Column("is_starter", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema="research",
    )
    for name, description in _PRESETS:
        op.execute(
            sa.text(
                "UPDATE research.watchlist SET is_starter = true "
                "WHERE name = :name AND description = :description"
            ).bindparams(name=name, description=description)
        )


def downgrade() -> None:
    op.drop_column("watchlist", "is_starter", schema="research")
