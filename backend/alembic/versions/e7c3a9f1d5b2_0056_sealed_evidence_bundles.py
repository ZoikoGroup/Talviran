"""Seal evidence bundles once READY (AT10, EVID-001).

EvidenceBundle's docstring has always said a READY bundle is immutable,
but nothing enforced it. A late write - a retried step, a slow worker, an
event processed after the answer was stored - could then add a citation to
an answer already shown, or re-point a bundle at a different message,
attaching old citations to a new answer. From here the database refuses:

- inserting, changing or deleting a member of a READY bundle;
- deleting a READY bundle, or moving it out of READY, or changing its
  purpose or knowledge time;
- changing a bundle's research_message_id once set. Setting it the first
  time stays allowed: a research run's step seals its bundle before the
  transcript writes the message that shows it (runs/transcript.py).

TRUNCATE (the integration tests' cleanup) is statement-level and not
affected. A future licensed-source purge (V30) that must remove sealed
evidence has to do so deliberately, in its own migration or session.

Revision ID: e7c3a9f1d5b2
Revises: d4b8e2f6a1c3
Create Date: 2026-12-27 14:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e7c3a9f1d5b2"
down_revision: str | Sequence[str] | None = "d4b8e2f6a1c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION evidence.evidence_bundle_sealed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.research_message_id IS NOT NULL AND (
                TG_OP = 'DELETE'
                OR NEW.research_message_id IS DISTINCT FROM OLD.research_message_id
            ) THEN
                RAISE EXCEPTION 'evidence bundle % already belongs to message %',
                    OLD.id, OLD.research_message_id;
            END IF;
            IF OLD.status = 'READY' THEN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'evidence bundle % is sealed (READY)', OLD.id;
                END IF;
                IF NEW.status IS DISTINCT FROM 'READY'
                   OR NEW.purpose_type IS DISTINCT FROM OLD.purpose_type
                   OR NEW.knowledge_time IS DISTINCT FROM OLD.knowledge_time
                   OR NEW.id IS DISTINCT FROM OLD.id THEN
                    RAISE EXCEPTION 'evidence bundle % is sealed (READY)', OLD.id;
                END IF;
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER trg_evidence_bundle_sealed BEFORE UPDATE OR DELETE "
        "ON evidence.evidence_bundle "
        "FOR EACH ROW EXECUTE FUNCTION evidence.evidence_bundle_sealed()"
    )
    op.execute(
        """
        CREATE FUNCTION evidence.evidence_member_sealed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP IN ('UPDATE', 'DELETE') AND EXISTS (
                SELECT 1 FROM evidence.evidence_bundle
                WHERE id = OLD.evidence_bundle_id AND status = 'READY'
            ) THEN
                RAISE EXCEPTION 'evidence bundle % is sealed (READY)', OLD.evidence_bundle_id;
            END IF;
            IF TG_OP IN ('INSERT', 'UPDATE') AND EXISTS (
                SELECT 1 FROM evidence.evidence_bundle
                WHERE id = NEW.evidence_bundle_id AND status = 'READY'
            ) THEN
                RAISE EXCEPTION 'evidence bundle % is sealed (READY)', NEW.evidence_bundle_id;
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER trg_evidence_member_sealed BEFORE INSERT OR UPDATE OR DELETE "
        "ON evidence.evidence_member "
        "FOR EACH ROW EXECUTE FUNCTION evidence.evidence_member_sealed()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_evidence_member_sealed ON evidence.evidence_member")
    op.execute("DROP FUNCTION evidence.evidence_member_sealed()")
    op.execute("DROP TRIGGER trg_evidence_bundle_sealed ON evidence.evidence_bundle")
    op.execute("DROP FUNCTION evidence.evidence_bundle_sealed()")
