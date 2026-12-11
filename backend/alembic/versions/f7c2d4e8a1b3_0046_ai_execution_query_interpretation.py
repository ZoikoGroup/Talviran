"""0046 ai_model_execution: allow an ungrounded row only for query interpretation

A model may now read a user's question and restate it as one standalone
question (app/modules/ai_gateway/query_interpretation.py). That call has no
EvidenceBundle: it produces a routing string, never an answer, and the
restated question is answered by the same deterministic code as a typed one.
Its forensic row must still be written, so evidence_bundle_id becomes
nullable - but only for that task type. The CHECK keeps every other call
(i.e. every answer a user reads) grounded at the database level.

Revision ID: f7c2d4e8a1b3
Revises: e5b9c3d1a7f2
Create Date: 2026-12-10
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f7c2d4e8a1b3"
down_revision: str | Sequence[str] | None = "e5b9c3d1a7f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "ai_model_execution", "evidence_bundle_id", nullable=True, schema="ai_gateway"
    )
    op.create_check_constraint(
        "ck_ai_model_execution_grounded",
        "ai_model_execution",
        "evidence_bundle_id IS NOT NULL OR task_type = 'query_interpretation'",
        schema="ai_gateway",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_ai_model_execution_grounded", "ai_model_execution", schema="ai_gateway"
    )
    op.execute(
        "DELETE FROM ai_gateway.ai_model_execution WHERE evidence_bundle_id IS NULL"
    )
    op.alter_column(
        "ai_model_execution", "evidence_bundle_id", nullable=False, schema="ai_gateway"
    )
