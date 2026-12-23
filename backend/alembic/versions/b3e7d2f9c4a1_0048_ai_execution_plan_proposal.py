"""0048 ai_model_execution: a research-run plan proposal may also be ungrounded

A model may now propose the plan of a research run (plan item 2.1,
app/modules/ai_gateway/plan_proposal.py). Like query interpretation, that
call has no EvidenceBundle: it decides what to look up, and produces a plan
that the run's compiler checks, never an answer. Its forensic row must
still be written, so the grounding CHECK from 0046 now allows exactly these
two task types without a bundle. Every answer a user reads stays grounded
at the database level.

Revision ID: b3e7d2f9c4a1
Revises: a8d3f5c1e9b7
Create Date: 2026-12-23
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b3e7d2f9c4a1"
down_revision: str | Sequence[str] | None = "a8d3f5c1e9b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        "ck_ai_model_execution_grounded", "ai_model_execution", schema="ai_gateway"
    )
    op.create_check_constraint(
        "ck_ai_model_execution_grounded",
        "ai_model_execution",
        "evidence_bundle_id IS NOT NULL "
        "OR task_type IN ('query_interpretation', 'research_plan_proposal')",
        schema="ai_gateway",
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM ai_gateway.ai_model_execution "
        "WHERE evidence_bundle_id IS NULL AND task_type = 'research_plan_proposal'"
    )
    op.drop_constraint(
        "ck_ai_model_execution_grounded", "ai_model_execution", schema="ai_gateway"
    )
    op.create_check_constraint(
        "ck_ai_model_execution_grounded",
        "ai_model_execution",
        "evidence_bundle_id IS NOT NULL OR task_type = 'query_interpretation'",
        schema="ai_gateway",
    )
