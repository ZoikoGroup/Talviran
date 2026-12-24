"""0049_dependency_graph_and_correction_impact

Plan item 2.3 step 1 (TAL-GAP-001 G12, TAL-GAP-002 INT-04.1): the
persistent dependency graph a correction walks, and the impact set it
records.

1. calculation.calculation_dependency - a calculation computed from
   another calculation (a gilt's model risk metrics from its model price;
   a scenario from its baseline). calculation.calculation_input already
   links a result to the accepted facts it read; without this edge a
   corrected Bank of England curve point reached the model price but
   stopped there, never reaching the DV01 or the scenario built on it.
   Backfilled from what each result already stores: gilt model risk
   metrics name their model price (inputs.model_price_calculation_result_id)
   and scenarios their baseline (baseline.calculation_result_id).

2. market.correction_impact - the exact impact set of one material
   correction: every calculation, message, conversation, project and
   alert it reached, written once by market/pipeline/correction_
   propagation.py, so V19's "impact set contains A/B/C and both projects,
   not D" is a query, not a recomputation.

3. research.message_scopes(uuid[]) - read-only, SECURITY DEFINER: the
   conversation, project and account of the given messages, for that
   impact set. research.message and research.conversation are FORCE RLS
   and account-scoped, and a correction spans accounts (migration 0039's
   docstring); it returns ids only, never content. monitoring.
   alert_ids_for_bundles(uuid[]) does the same for alerts.

Revision ID: c9f2a6e4b1d8
Revises: b3e7d2f9c4a1
Create Date: 2026-12-24 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c9f2a6e4b1d8"
down_revision: str | Sequence[str] | None = "b3e7d2f9c4a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "talvrin_app"


def upgrade() -> None:
    op.create_table(
        "calculation_dependency",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("calculation_result_id", sa.UUID(), nullable=False),
        sa.Column("input_calculation_result_id", sa.UUID(), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["calculation_result_id"], ["calculation.calculation_result.id"]
        ),
        sa.ForeignKeyConstraint(
            ["input_calculation_result_id"], ["calculation.calculation_result.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "calculation_result_id", "input_calculation_result_id",
            name="uq_calculation_dependency_edge",
        ),
        sa.CheckConstraint(
            "calculation_result_id <> input_calculation_result_id",
            name="ck_calculation_dependency_not_self",
        ),
        schema="calculation",
    )
    op.create_index(
        op.f("ix_calculation_calculation_dependency_input_calculation_result_id"),
        "calculation_dependency", ["input_calculation_result_id"], unique=False,
        schema="calculation",
    )
    op.execute(
        """
        INSERT INTO calculation.calculation_dependency
            (id, calculation_result_id, input_calculation_result_id, role)
        SELECT gen_random_uuid(), r.id, m.id, 'MODEL_PRICE'
        FROM calculation.calculation_result r
        JOIN calculation.calculation_result m
          ON m.id::text = r.value -> 'inputs' ->> 'model_price_calculation_result_id'
        WHERE r.metric_id = 'GILT_MODEL_RISK_METRICS'
        ON CONFLICT DO NOTHING
        """
    )
    op.execute(
        """
        INSERT INTO calculation.calculation_dependency
            (id, calculation_result_id, input_calculation_result_id, role)
        SELECT gen_random_uuid(), r.id, b.id, 'BASELINE'
        FROM calculation.calculation_result r
        JOIN calculation.calculation_result b
          ON b.id::text = r.value -> 'baseline' ->> 'calculation_result_id'
        WHERE r.basis = 'SCENARIO'
        ON CONFLICT DO NOTHING
        """
    )

    op.create_table(
        "correction_impact",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("correction_event_id", sa.UUID(), nullable=False),
        sa.Column("target_kind", sa.String(length=16), nullable=False),
        sa.Column("target_id", sa.UUID(), nullable=False),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["correction_event_id"], ["market.correction_event.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "correction_event_id", "target_kind", "target_id",
            name="uq_correction_impact_target",
        ),
        sa.CheckConstraint(
            "target_kind IN ('CALCULATION', 'MESSAGE', 'CONVERSATION', 'PROJECT', 'ALERT')",
            name="ck_correction_impact_target_kind",
        ),
        schema="market",
    )
    op.create_index(
        "ix_market_correction_impact_target", "correction_impact",
        ["target_kind", "target_id"], unique=False, schema="market",
    )

    op.execute(
        """
        CREATE FUNCTION research.message_scopes(p_message_ids uuid[])
        RETURNS TABLE (
            message_id uuid, conversation_id uuid, project_id uuid, account_id uuid
        )
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = research, pg_catalog
        AS $$
            SELECT m.id, c.id, c.project_id, c.account_id
            FROM research.message m
            JOIN research.conversation c ON c.id = m.conversation_id
            WHERE m.id = ANY(p_message_ids)
        $$
        """
    )
    op.execute(
        f"GRANT EXECUTE ON FUNCTION research.message_scopes(uuid[]) TO {APP_ROLE}"
    )
    op.execute(
        """
        CREATE FUNCTION monitoring.alert_ids_for_bundles(p_evidence_bundle_ids uuid[])
        RETURNS SETOF uuid
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = monitoring, pg_catalog
        AS $$
            SELECT id FROM monitoring.alert WHERE evidence_bundle_id = ANY(p_evidence_bundle_ids)
        $$
        """
    )
    op.execute(
        f"GRANT EXECUTE ON FUNCTION monitoring.alert_ids_for_bundles(uuid[]) TO {APP_ROLE}"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS monitoring.alert_ids_for_bundles(uuid[])")
    op.execute("DROP FUNCTION IF EXISTS research.message_scopes(uuid[])")
    op.drop_index(
        "ix_market_correction_impact_target", table_name="correction_impact", schema="market"
    )
    op.drop_table("correction_impact", schema="market")
    op.drop_index(
        op.f("ix_calculation_calculation_dependency_input_calculation_result_id"),
        table_name="calculation_dependency", schema="calculation",
    )
    op.drop_table("calculation_dependency", schema="calculation")
