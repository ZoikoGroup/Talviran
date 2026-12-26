"""0054_filing_grids

Plan item 2.7 (TAL-GAP-003 INT-03.2, G11): filing extraction grids. The
deterministic reading lives in app/modules/evidence/grids/; these tables keep
its output so a grid is reproducible and a restatement keeps both readings.

- evidence.grid_definition: one version of a definition, stored whole, keyed
  by its fingerprint. DRAFT until scripts/approve_grid_definition.py approves
  it (naming who); a research run's extract_grid step reads only APPROVED.
- evidence.grid_extraction: one reading of one document version under one
  definition and parser version (unique, so re-reading is idempotent).
- evidence.grid_cell: the cells. The database itself holds the rules a cell
  must keep: only a VERIFIED_EXTRACTION cell has a value (empty is never
  zero), a RIGHTS_BLOCKED cell carries no value or text, and no cell is ever
  updated - a later filing is a new extraction, never an edit.
- evidence.grid_finding: validation findings, with the reviewer when one is
  required.
- evidence.grid_change: compare_grids' output between two extractions of the
  same grid, with both cells and the answers that cited the old one.
- evidence.evidence_member.grid_cell_id: lets an answer cite one cell (kind
  GRID_CELL).

Platform-wide, like the rest of evidence.* (no RLS); schema default
privileges from migration 0001 already grant the app role.

Revision ID: b5e1f7a3c9d2
Revises: a7d3e9c1f4b8
Create Date: 2026-12-26 12:00:00.000000
"""

import datetime as dt
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "b5e1f7a3c9d2"
down_revision: str | Sequence[str] | None = "a7d3e9c1f4b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CELL_STATES = (
    "VERIFIED_EXTRACTION",
    "NEEDS_REVIEW",
    "MISSING",
    "CONFLICTED",
    "NOT_COMPARABLE",
    "RIGHTS_BLOCKED",
)


def _created_at() -> sa.Column[dt.datetime]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "grid_definition",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grid_key", sa.String(200), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("definition", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(16), server_default="DRAFT", nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.String(200), nullable=True),
        _created_at(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("fingerprint", name="uq_grid_definition_fingerprint"),
        sa.UniqueConstraint("grid_key", "version", name="uq_grid_definition_key_version"),
        sa.CheckConstraint("version >= 1", name="ck_grid_definition_version"),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'APPROVED', 'DEPRECATED')", name="ck_grid_definition_status"
        ),
        sa.CheckConstraint(
            "(status = 'DRAFT') = (approved_at IS NULL AND approved_by IS NULL)",
            name="ck_grid_definition_approval_named",
        ),
        schema="evidence",
    )

    op.create_table(
        "grid_extraction",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grid_definition_id", sa.UUID(), nullable=False),
        sa.Column("document_version_id", sa.UUID(), nullable=False),
        sa.Column("parser_version", sa.String(32), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(["grid_definition_id"], ["evidence.grid_definition.id"]),
        sa.ForeignKeyConstraint(["document_version_id"], ["evidence.document_version.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "grid_definition_id",
            "document_version_id",
            "parser_version",
            name="uq_grid_extraction_reading",
        ),
        schema="evidence",
    )
    op.create_index(
        "ix_evidence_grid_extraction_grid_definition_id",
        "grid_extraction",
        ["grid_definition_id"],
        schema="evidence",
    )
    op.create_index(
        "ix_evidence_grid_extraction_document_version_id",
        "grid_extraction",
        ["document_version_id"],
        schema="evidence",
    )

    states = ", ".join(f"'{s}'" for s in CELL_STATES)
    op.create_table(
        "grid_cell",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grid_extraction_id", sa.UUID(), nullable=False),
        sa.Column("row_key", sa.String(200), nullable=False),
        sa.Column("column_key", sa.String(200), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("value", sa.Numeric(), nullable=True),
        sa.Column("original_text", sa.Text(), nullable=True),
        sa.Column("unit", sa.String(32), nullable=True),
        sa.Column("source_scale", sa.String(200), nullable=True),
        sa.Column("multiplier", sa.Numeric(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
        sa.Column("locator", postgresql.JSONB(), nullable=True),
        sa.Column("qualifications", postgresql.JSONB(), server_default="[]", nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["grid_extraction_id"], ["evidence.grid_extraction.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("grid_extraction_id", "row_key", "column_key", name="uq_grid_cell"),
        sa.CheckConstraint(f"state IN ({states})", name="ck_grid_cell_state"),
        sa.CheckConstraint(
            "(state = 'VERIFIED_EXTRACTION') = (value IS NOT NULL)",
            name="ck_grid_cell_value_only_when_verified",
        ),
        sa.CheckConstraint(
            "state <> 'RIGHTS_BLOCKED' OR (original_text IS NULL AND qualifications = '[]'::jsonb)",
            name="ck_grid_cell_rights_blocked_is_empty",
        ),
        schema="evidence",
    )
    op.create_index(
        "ix_evidence_grid_cell_grid_extraction_id",
        "grid_cell",
        ["grid_extraction_id"],
        schema="evidence",
    )
    op.execute(
        """
        CREATE FUNCTION evidence.grid_cell_immutable() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION
                'evidence.grid_cell % is immutable; a later filing is a new extraction',
                OLD.id;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER trg_grid_cell_immutable BEFORE UPDATE ON evidence.grid_cell "
        "FOR EACH ROW EXECUTE FUNCTION evidence.grid_cell_immutable()"
    )

    op.create_table(
        "grid_finding",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("grid_extraction_id", sa.UUID(), nullable=False),
        sa.Column("row_key", sa.String(200), nullable=False),
        sa.Column("column_key", sa.String(200), nullable=False),
        sa.Column("rule", sa.String(64), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("observed", sa.Text(), nullable=True),
        sa.Column("expected", sa.Text(), nullable=True),
        sa.Column("disposition", sa.Text(), nullable=False),
        sa.Column("reviewer_required", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("reviewed_by_principal_id", sa.UUID(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_outcome", sa.Text(), nullable=True),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["grid_extraction_id"], ["evidence.grid_extraction.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["reviewed_by_principal_id"], ["identity.principal.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'ERROR')", name="ck_grid_finding_severity"
        ),
        sa.CheckConstraint(
            "(reviewed_at IS NULL) = (reviewed_by_principal_id IS NULL)",
            name="ck_grid_finding_reviewer_named",
        ),
        schema="evidence",
    )
    op.create_index(
        "ix_evidence_grid_finding_grid_extraction_id",
        "grid_finding",
        ["grid_extraction_id"],
        schema="evidence",
    )

    op.create_table(
        "grid_change",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("old_extraction_id", sa.UUID(), nullable=False),
        sa.Column("new_extraction_id", sa.UUID(), nullable=False),
        sa.Column("old_cell_id", sa.UUID(), nullable=False),
        sa.Column("new_cell_id", sa.UUID(), nullable=False),
        sa.Column("row_key", sa.String(200), nullable=False),
        sa.Column("column_key", sa.String(200), nullable=False),
        sa.Column("kinds", postgresql.JSONB(), nullable=False),
        sa.Column("material", sa.Boolean(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("affected_message_ids", postgresql.JSONB(), server_default="[]", nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(["old_extraction_id"], ["evidence.grid_extraction.id"]),
        sa.ForeignKeyConstraint(["new_extraction_id"], ["evidence.grid_extraction.id"]),
        sa.ForeignKeyConstraint(["old_cell_id"], ["evidence.grid_cell.id"]),
        sa.ForeignKeyConstraint(["new_cell_id"], ["evidence.grid_cell.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "old_extraction_id",
            "new_extraction_id",
            "row_key",
            "column_key",
            name="uq_grid_change_cell",
        ),
        sa.CheckConstraint(
            "old_extraction_id <> new_extraction_id", name="ck_grid_change_two_readings"
        ),
        schema="evidence",
    )
    op.create_index(
        "ix_evidence_grid_change_old_extraction_id",
        "grid_change",
        ["old_extraction_id"],
        schema="evidence",
    )
    op.create_index(
        "ix_evidence_grid_change_new_extraction_id",
        "grid_change",
        ["new_extraction_id"],
        schema="evidence",
    )

    op.add_column(
        "evidence_member", sa.Column("grid_cell_id", sa.UUID(), nullable=True), schema="evidence"
    )
    op.create_foreign_key(
        "fk_evidence_member_grid_cell_id",
        "evidence_member",
        "grid_cell",
        ["grid_cell_id"],
        ["id"],
        source_schema="evidence",
        referent_schema="evidence",
    )
    op.create_index(
        "ix_evidence_evidence_member_grid_cell_id",
        "evidence_member",
        ["grid_cell_id"],
        schema="evidence",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_evidence_evidence_member_grid_cell_id", table_name="evidence_member", schema="evidence"
    )
    op.drop_constraint(
        "fk_evidence_member_grid_cell_id", "evidence_member", schema="evidence", type_="foreignkey"
    )
    op.drop_column("evidence_member", "grid_cell_id", schema="evidence")
    op.drop_table("grid_change", schema="evidence")
    op.drop_table("grid_finding", schema="evidence")
    op.execute("DROP TRIGGER IF EXISTS trg_grid_cell_immutable ON evidence.grid_cell")
    op.drop_table("grid_cell", schema="evidence")
    op.execute("DROP FUNCTION IF EXISTS evidence.grid_cell_immutable()")
    op.drop_table("grid_extraction", schema="evidence")
    op.drop_table("grid_definition", schema="evidence")
