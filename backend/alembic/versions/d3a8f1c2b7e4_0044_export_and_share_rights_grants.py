"""0044_export_and_share_rights_grants

Item 1.8 rechecks source rights on every dossier export ("export") and every
share-link open ("redistribute"), fail-closed. Until now no rights profile
had either grant, so every export and share would be blocked.

Product-owner decision, 2026-12-09: grant both to the sources whose terms
allow reuse with attribution - Bank of England and UK DMO (Open Government
Licence v3.0), US Treasury and TreasuryDirect (US government works),
Frankfurter (ECB reference rates), DBnomics, and Talvrin's own calculated
metrics. Twelve Data and Tradeweb are deliberately left out.

A data migration rather than seed_dev alone, so a deploy (which runs
`alembic upgrade head`) applies it with no manual step. Only profiles that
already exist are touched; on a fresh database seed_dev creates the profiles
and their grants (scripts/seed_dev.py `_SHAREABLE_ACTIONS`). An existing
grant for the same action is left as it is - including an explicit DENY.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d3a8f1c2b7e4"
down_revision: str | Sequence[str] | None = "b7e2d41c9a10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROFILE_CODES = (
    "uk-dmo.gilts",
    "uk-dmo.methodology",
    "boe.yield-curve",
    "boe.fx-rates",
    "treasury.yield-curve",
    "treasurydirect.securities",
    "treasurydirect.fedinvest-prices",
    "frankfurter.fx",
    "dbnomics.macro",
    "talvrin.gilt-risk-metrics",
)
_ACTIONS = ("export", "redistribute")


def upgrade() -> None:
    """Grant export and redistribute to the open-licence profiles that exist."""
    op.get_bind().execute(
        sa.text(
            "INSERT INTO governance.rights_grant "
            "(id, rights_profile_id, action, permission_state) "
            "SELECT gen_random_uuid(), p.id, a.action, 'ALLOW' "
            "FROM governance.rights_profile AS p "
            "CROSS JOIN unnest(CAST(:actions AS text[])) AS a(action) "
            "WHERE p.code = ANY(CAST(:codes AS text[])) "
            "ON CONFLICT ON CONSTRAINT uq_rights_grant_profile_action DO NOTHING"
        ),
        {"actions": list(_ACTIONS), "codes": list(_PROFILE_CODES)},
    )


def downgrade() -> None:
    """Withdraw the grants again: exports and shares citing these sources stop."""
    op.get_bind().execute(
        sa.text(
            "DELETE FROM governance.rights_grant AS g "
            "USING governance.rights_profile AS p "
            "WHERE g.rights_profile_id = p.id "
            "AND p.code = ANY(CAST(:codes AS text[])) "
            "AND g.action = ANY(CAST(:actions AS text[])) "
            "AND g.permission_state = 'ALLOW'"
        ),
        {"actions": list(_ACTIONS), "codes": list(_PROFILE_CODES)},
    )
