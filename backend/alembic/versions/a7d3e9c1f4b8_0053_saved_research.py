"""0053_saved_research

Plan item 2.6 (TAL-GAP-002 §11 INT-05.2, G15): "Save research - persist
explicit item/version reference and selected view settings." "Reopen
research - reauthorize; show saved version and any newer revision. Never
silently substitute today's result for the saved one."

research.saved_research - an answer a user chose to keep: a reference to
that exact stored answer (research.message, immutable), never a copy, and
the view settings they saved with it, encrypted with the account's data
key like every other piece of research text. `version` is the optimistic-
concurrency counter a change must quote; `revision_of_id` links a later
answer the user saved as a revision of this one. Account-scoped, FORCE
RLS, like every research.* table.

Revision ID: a7d3e9c1f4b8
Revises: f3c8d1a7b5e2
Create Date: 2026-12-25 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a7d3e9c1f4b8"
down_revision: str | Sequence[str] | None = "f3c8d1a7b5e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "talvrin_app"


def upgrade() -> None:
    op.create_table(
        "saved_research",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("account_id", sa.UUID(), nullable=False),
        sa.Column("principal_id", sa.UUID(), nullable=False),
        sa.Column("conversation_id", sa.UUID(), nullable=False),
        sa.Column("message_id", sa.UUID(), nullable=False),
        sa.Column("revision_of_id", sa.UUID(), nullable=True),
        sa.Column("view_state", sa.LargeBinary(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["account_id"], ["identity.account.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["principal_id"], ["identity.principal.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["research.conversation.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["message_id"], ["research.message.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["revision_of_id"], ["research.saved_research.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account_id", "message_id", name="uq_saved_research_message"),
        # One revision per saved item: a second would fork the line, and
        # `version` already makes the losing writer re-read.
        sa.UniqueConstraint("revision_of_id", name="uq_saved_research_revision_of"),
        sa.CheckConstraint("revision_of_id <> id", name="ck_saved_research_not_own_revision"),
        sa.CheckConstraint("version >= 1", name="ck_saved_research_version"),
        schema="research",
    )
    op.create_index(
        "ix_research_saved_research_account", "saved_research",
        ["account_id", "created_at"], unique=False, schema="research",
    )

    op.execute("ALTER TABLE research.saved_research ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE research.saved_research FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY saved_research_isolation ON research.saved_research
        USING (account_id = NULLIF(current_setting('app.account_id', true), '')::uuid)
        WITH CHECK (account_id = NULLIF(current_setting('app.account_id', true), '')::uuid)
        """
    )
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON research.saved_research TO {APP_ROLE}"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS saved_research_isolation ON research.saved_research")
    op.drop_table("saved_research", schema="research")
