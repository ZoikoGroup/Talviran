"""0047_research_runs

Plan item 2.1 / gap G09 (TAL-GAP-002 §3-4): a research run turns one
question into a plan of approved steps and executes it within fixed limits.

research.research_run       one run: state, limits, budget, encrypted question and result
research.research_run_task  one plan step: operator, dependencies, lease, attempts, encrypted I/O
research.research_run_event numbered per run, so a client can resume from its last sequence

User content (the question, each step's input and output, the published
result) is envelope-encrypted under the account's DEK with the conversation
as AAD, the same as research.research_job (migration 0040). Plan structure
(operator ids, dependencies, states, reason codes) and event details are
plaintext: they carry no question text.

lease_token is the fencing token from TAL-GAP-002 INT-01.2: every lease
increments it, and a step's result is committed only while the token still
matches, so a worker whose lease expired cannot publish late.

Revision ID: a8d3f5c1e9b7
Revises: f7c2d4e8a1b3
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "a8d3f5c1e9b7"
down_revision: str | Sequence[str] | None = "f7c2d4e8a1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RUN_STATES = (
    "RECEIVED", "VALIDATING_CONTEXT", "NEEDS_INPUT", "PLANNED", "QUEUED", "RUNNING",
    "VALIDATING_OUTPUT", "CANCEL_REQUESTED", "PUBLISHED", "PARTIAL", "FAILED", "CANCELED",
)
_TASK_STATES = ("PENDING", "READY", "LEASED", "SUCCEEDED", "FAILED", "BLOCKED", "CANCELED")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _isolate(table: str) -> None:
    op.execute(f"ALTER TABLE research.{table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE research.{table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY {table}_isolation ON research.{table}
        USING (account_id = NULLIF(current_setting('app.account_id', true), '')::uuid)
        WITH CHECK (account_id = NULLIF(current_setting('app.account_id', true), '')::uuid)
        """
    )


def upgrade() -> None:
    op.create_table(
        "research_run",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("account_id", sa.UUID(), nullable=False),
        sa.Column("principal_id", sa.UUID(), nullable=False),
        sa.Column("conversation_id", sa.UUID(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("encrypted_question", sa.LargeBinary(), nullable=False),
        sa.Column("state", sa.String(length=24), nullable=False),
        sa.Column("limits_profile", sa.String(length=32), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("max_concurrency", sa.Integer(), nullable=False),
        sa.Column("deadline_seconds", sa.Integer(), nullable=False),
        sa.Column("budget_units", sa.Integer(), nullable=False),
        sa.Column("budget_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reason_code", sa.String(length=40), nullable=True),
        sa.Column("encrypted_result", sa.LargeBinary(), nullable=True),
        sa.Column("last_event_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(f"state IN ({_in(_RUN_STATES)})", name="ck_research_run_state"),
        sa.CheckConstraint("budget_used >= 0 AND budget_used <= budget_units",
                           name="ck_research_run_budget"),
        sa.ForeignKeyConstraint(["account_id"], ["identity.account.id"]),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["research.conversation.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        schema="research",
    )
    op.create_index(
        "ix_research_run_idempotency", "research_run", ["account_id", "idempotency_key"],
        unique=True, schema="research",
    )
    op.create_index(
        "ix_research_run_state_created", "research_run", ["state", "created_at"],
        unique=False, schema="research",
    )

    op.create_table(
        "research_run_task",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("account_id", sa.UUID(), nullable=False),
        sa.Column("task_key", sa.String(length=64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("operator_id", sa.String(length=64), nullable=False),
        sa.Column("operator_version", sa.Integer(), nullable=False),
        sa.Column(
            "depends_on", postgresql.ARRAY(sa.String(length=64)), nullable=False,
            server_default="{}",
        ),
        sa.Column("dependencies_optional", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column("cost_units", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("lease_token", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason_code", sa.String(length=40), nullable=True),
        sa.Column("encrypted_input", sa.LargeBinary(), nullable=False),
        sa.Column("encrypted_output", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(f"state IN ({_in(_TASK_STATES)})", name="ck_research_run_task_state"),
        sa.CheckConstraint("attempts >= 0 AND attempts <= max_attempts",
                           name="ck_research_run_task_attempts"),
        sa.ForeignKeyConstraint(["run_id"], ["research.research_run.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["account_id"], ["identity.account.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "task_key", name="uq_research_run_task_key"),
        schema="research",
    )
    op.create_index(
        "ix_research_run_task_run_state", "research_run_task", ["run_id", "state"],
        unique=False, schema="research",
    )

    op.create_table(
        "research_run_event",
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=40), nullable=False),
        sa.Column("detail", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["run_id"], ["research.research_run.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["account_id"], ["identity.account.id"]),
        sa.PrimaryKeyConstraint("run_id", "seq"),
        schema="research",
    )

    for table in ("research_run", "research_run_task", "research_run_event"):
        _isolate(table)


def downgrade() -> None:
    for table in ("research_run_event", "research_run_task", "research_run"):
        op.execute(f"DROP POLICY IF EXISTS {table}_isolation ON research.{table}")
    op.drop_table("research_run_event", schema="research")
    op.drop_index("ix_research_run_task_run_state", table_name="research_run_task",
                  schema="research")
    op.drop_table("research_run_task", schema="research")
    op.drop_index("ix_research_run_state_created", table_name="research_run", schema="research")
    op.drop_index("ix_research_run_idempotency", table_name="research_run", schema="research")
    op.drop_table("research_run", schema="research")
