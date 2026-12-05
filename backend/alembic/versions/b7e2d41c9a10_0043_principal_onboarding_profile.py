"""0043_principal_onboarding_profile

Adds the server-side profile captured by the post-signup onboarding flow.
The user's name reuses `principal.display_name` (0037) — not duplicated here.

1. identity.principal: job_title, preferences (JSONB: coverage interests,
   use cases, timezone, default model, opt-ins, not-advice acknowledgement
   timestamp) and onboarding_completed_at (NULL = onboarding still owed).
2. identity.account: organization_type, country_code (ISO-3166 alpha-2 —
   the jurisdiction input policy.pdp can key on instead of the hardcoded
   DEV_JURISDICTION), team_size.

Deliberately NO risk tolerance / investment objective / financial-situation
fields: the product never produces suitability output (policy.pdp,
AllowedOutputType), so collecting them would be data with no lawful purpose.

Every principal that exists when this runs is backfilled as already
onboarded, so current production users are never forced through the flow;
only accounts created afterwards see it.

Revision ID: b7e2d41c9a10
Revises: a7d4e1f08b26
Create Date: 2026-12-01 16:30:00
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "b7e2d41c9a10"
down_revision: str | Sequence[str] | None = "a7d4e1f08b26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "principal", sa.Column("job_title", sa.String(120), nullable=True), schema="identity"
    )
    op.add_column(
        "principal",
        sa.Column(
            "preferences",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        schema="identity",
    )
    op.add_column(
        "principal",
        sa.Column("onboarding_completed_at", sa.DateTime(timezone=True), nullable=True),
        schema="identity",
    )
    op.execute("UPDATE identity.principal SET onboarding_completed_at = now()")

    op.add_column(
        "account", sa.Column("organization_type", sa.String(64), nullable=True), schema="identity"
    )
    op.add_column(
        "account", sa.Column("country_code", sa.String(2), nullable=True), schema="identity"
    )
    op.add_column(
        "account", sa.Column("team_size", sa.String(16), nullable=True), schema="identity"
    )


def downgrade() -> None:
    op.drop_column("account", "team_size", schema="identity")
    op.drop_column("account", "country_code", schema="identity")
    op.drop_column("account", "organization_type", schema="identity")
    op.drop_column("principal", "onboarding_completed_at", schema="identity")
    op.drop_column("principal", "preferences", schema="identity")
    op.drop_column("principal", "job_title", schema="identity")
