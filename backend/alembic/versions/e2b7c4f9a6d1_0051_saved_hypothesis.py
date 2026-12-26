"""0051_saved_hypothesis

Plan item 2.4 (TAL-GAP-002 §6 INT-03.1): "Save the tested proposition and
evidence dependencies only on user request; factual monitors can later
flag evidence changes."

1. research.saved_hypothesis - a hypothesis a user chose to keep: the
   proposition as they were shown it, the result it was saved with, and
   the result it stands at now (the same one until its evidence changes),
   each with the evidence bundle that carries its rights. Account-scoped,
   FORCE RLS, like every research.* table.

2. research.saved_hypotheses_to_check() and
   research.record_hypothesis_check(...) - SECURITY DEFINER, for the
   ingestion worker, which re-tests every saved hypothesis across accounts
   (the reason migration 0049's research.message_scopes exists). The first
   returns ids only; the second writes only the check columns (a NULL
   bundle keeps the current one), and sets evidence_changed_at the first
   time the result moves.

Revision ID: e2b7c4f9a6d1
Revises: d4a8b2c6e0f3
Create Date: 2026-12-25 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "e2b7c4f9a6d1"
down_revision: str | Sequence[str] | None = "d4a8b2c6e0f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "talvrin_app"


def upgrade() -> None:
    op.create_table(
        "saved_hypothesis",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("account_id", sa.UUID(), nullable=False),
        sa.Column("principal_id", sa.UUID(), nullable=False),
        sa.Column("message_id", sa.UUID(), nullable=True),
        sa.Column("proposition", sa.Text(), nullable=False),
        sa.Column("request", postgresql.JSONB(), nullable=False),
        sa.Column("saved_calculation_result_id", sa.UUID(), nullable=False),
        sa.Column("saved_evidence_bundle_id", sa.UUID(), nullable=False),
        sa.Column("current_calculation_result_id", sa.UUID(), nullable=False),
        sa.Column("current_evidence_bundle_id", sa.UUID(), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evidence_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["account_id"], ["identity.account.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["principal_id"], ["identity.principal.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["saved_calculation_result_id"], ["calculation.calculation_result.id"]
        ),
        sa.ForeignKeyConstraint(
            ["current_calculation_result_id"], ["calculation.calculation_result.id"]
        ),
        sa.ForeignKeyConstraint(["saved_evidence_bundle_id"], ["evidence.evidence_bundle.id"]),
        sa.ForeignKeyConstraint(
            ["current_evidence_bundle_id"], ["evidence.evidence_bundle.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "saved_calculation_result_id", name="uq_saved_hypothesis_result"
        ),
        schema="research",
    )
    op.create_index(
        "ix_research_saved_hypothesis_account", "saved_hypothesis",
        ["account_id", "created_at"], unique=False, schema="research",
    )

    op.execute("ALTER TABLE research.saved_hypothesis ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE research.saved_hypothesis FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY saved_hypothesis_isolation ON research.saved_hypothesis
        USING (account_id = NULLIF(current_setting('app.account_id', true), '')::uuid)
        WITH CHECK (account_id = NULLIF(current_setting('app.account_id', true), '')::uuid)
        """
    )
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON research.saved_hypothesis TO {APP_ROLE}"
    )

    op.execute(
        """
        CREATE FUNCTION research.saved_hypotheses_to_check()
        RETURNS TABLE (saved_hypothesis_id uuid, current_calculation_result_id uuid)
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = research, pg_catalog
        AS $$
            SELECT id, current_calculation_result_id FROM research.saved_hypothesis
            ORDER BY created_at
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION research.record_hypothesis_check(
            p_id uuid, p_result_id uuid, p_bundle_id uuid, p_checked_at timestamptz
        )
        RETURNS void
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = research, pg_catalog
        AS $$
            UPDATE research.saved_hypothesis SET
                evidence_changed_at = CASE
                    WHEN current_calculation_result_id <> p_result_id
                        THEN COALESCE(evidence_changed_at, p_checked_at)
                    ELSE evidence_changed_at
                END,
                current_calculation_result_id = p_result_id,
                current_evidence_bundle_id = COALESCE(p_bundle_id, current_evidence_bundle_id),
                last_checked_at = p_checked_at
            WHERE id = p_id
        $$
        """
    )
    for signature in (
        "research.saved_hypotheses_to_check()",
        "research.record_hypothesis_check(uuid, uuid, uuid, timestamptz)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {APP_ROLE}")


def downgrade() -> None:
    op.execute(
        "DROP FUNCTION IF EXISTS research.record_hypothesis_check(uuid, uuid, uuid, timestamptz)"
    )
    op.execute("DROP FUNCTION IF EXISTS research.saved_hypotheses_to_check()")
    op.execute("DROP POLICY IF EXISTS saved_hypothesis_isolation ON research.saved_hypothesis")
    op.drop_table("saved_hypothesis", schema="research")
