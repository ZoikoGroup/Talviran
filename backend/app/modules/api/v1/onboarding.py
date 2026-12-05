"""Post-signup onboarding: the profile a new user gives us once.

Every field here maps to something the platform actually uses or is about to
(see migration 0043's docstring). Suitability-style questions (risk
tolerance, investment objectives, net worth) are deliberately absent — the
product never gives advice (policy.pdp / AllowedOutputType), so it has no
purpose for that data and must not collect it.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text

from app.core.errors import ErrorCode, TalvrinAPIError
from app.modules.api.v1.deps import IdentityDep, SessionDep

router = APIRouter(prefix="/onboarding", tags=["onboarding"])

OrganizationType = Literal[
    "asset_manager", "hedge_fund", "bank", "insurance_pension", "wealth_management",
    "corporate_treasury", "research_consultancy", "academic", "media", "public_sector",
    "individual", "other",
]
TeamSize = Literal["1", "2-10", "11-50", "51-200", "201+"]
AssetClass = Literal["uk_gilts", "us_treasuries", "yield_curves", "fx", "macro", "equities", "ipos"]
UseCase = Literal[
    "market_monitoring", "fixed_income_research", "company_research", "macro_research",
    "alerts", "reporting", "academic_research", "learning",
]
ModelTier = Literal["talvrin-go", "talvrin-pro"]


class OnboardingIn(BaseModel):
    #: Stored in principal.display_name (migration 0037).
    full_name: str = Field(min_length=1, max_length=120)
    job_title: str | None = Field(default=None, max_length=120)
    organization_name: str | None = Field(default=None, max_length=200)
    organization_type: OrganizationType
    team_size: TeamSize
    country_code: str = Field(pattern=r"^[A-Za-z]{2}$")
    timezone: str = Field(min_length=1, max_length=64)
    asset_classes: list[AssetClass] = Field(default_factory=list, max_length=10)
    regions: list[str] = Field(default_factory=list, max_length=10)
    use_cases: list[UseCase] = Field(default_factory=list, max_length=10)
    starter_tickers: list[str] = Field(default_factory=list, max_length=20)
    default_model: ModelTier = "talvrin-go"
    alert_email_opt_in: bool = True
    product_updates_opt_in: bool = False
    #: Must be true — the user confirms they understand Talvrin provides
    #: information, not investment advice.
    acknowledged_not_advice: bool

    @field_validator("country_code")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @field_validator("starter_tickers")
    @classmethod
    def _tickers(cls, v: list[str]) -> list[str]:
        return [t.strip().upper()[:24] for t in v if t.strip()]



class OnboardingStatusOut(BaseModel):
    completed: bool
    full_name: str | None
    email: str
    organization_name: str | None


@router.get("")
async def onboarding_status(identity: IdentityDep, db: SessionDep) -> OnboardingStatusOut:
    row = (
        await db.execute(
            text(
                "SELECT p.display_name, p.onboarding_completed_at, a.name AS account_name "
                "FROM identity.principal p JOIN identity.account a ON a.id = p.account_id "
                "WHERE p.id = :pid"
            ),
            {"pid": identity.principal_id},
        )
    ).one()
    # A fresh account is named after its email by _create_local_principal;
    # don't present that as an organization name.
    org = row.account_name if row.account_name and row.account_name != identity.email else None
    return OnboardingStatusOut(
        completed=row.onboarding_completed_at is not None,
        full_name=row.display_name,
        email=identity.email,
        organization_name=org,
    )


@router.put("")
async def complete_onboarding(
    body: OnboardingIn, identity: IdentityDep, db: SessionDep
) -> OnboardingStatusOut:
    # Checked here, not in a field_validator: a ValueError's ctx isn't
    # JSON-serialisable by the app's validation handler (would 500).
    if not body.acknowledged_not_advice:
        raise TalvrinAPIError(
            code=ErrorCode.VALIDATION_ERROR,
            message="Please confirm that Talvrin does not provide investment advice.",
        )
    preferences = {
        "timezone": body.timezone,
        "asset_classes": body.asset_classes,
        "regions": body.regions,
        "use_cases": body.use_cases,
        "starter_tickers": body.starter_tickers,
        "default_model": body.default_model,
        "alert_email_opt_in": body.alert_email_opt_in,
        "product_updates_opt_in": body.product_updates_opt_in,
        "acknowledged_not_advice_at": dt.datetime.now(dt.UTC).isoformat(),
    }
    await db.execute(
        text(
            "UPDATE identity.principal SET display_name = :n, job_title = :j, "
            "preferences = preferences || CAST(:prefs AS jsonb), "
            "onboarding_completed_at = COALESCE(onboarding_completed_at, now()) "
            "WHERE id = :pid"
        ),
        {
            "n": body.full_name.strip()[:120],
            "j": (body.job_title or "").strip() or None,
            "prefs": json.dumps(preferences),
            "pid": identity.principal_id,
        },
    )
    # Only an account admin may change account-wide fields; an invited
    # analyst/viewer joining an existing org just completes their own profile.
    if identity.role == "admin":
        await db.execute(
            text(
                "UPDATE identity.account SET organization_type = :t, country_code = :c, "
                "team_size = :s, name = COALESCE(NULLIF(:name, ''), name) WHERE id = :aid"
            ),
            {
                "t": body.organization_type,
                "c": body.country_code,
                "s": body.team_size,
                "name": (body.organization_name or "").strip(),
                "aid": identity.account_id,
            },
        )
    # Read back BEFORE commit: the RLS GUCs are transaction-local
    # (apply_rls_context is_local=true), so after commit the principal row
    # is no longer visible to this session.
    result = await onboarding_status(identity, db)
    await db.commit()
    return result
