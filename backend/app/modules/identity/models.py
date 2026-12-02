"""identity schema — owned exclusively by this module (no other module writes
identity.*). Minimal P0 shape: full SEC-001 hardening (MFA, passkeys, SCIM,
step-up) is deferred to P2 — this is enough to have a real account_id/
principal_id for RLS to scope against everywhere else.
"""

import datetime as dt
import uuid

from sqlalchemy import ForeignKey, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, CreatedAtMixin, UUIDPrimaryKeyMixin


class Account(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "account"
    __table_args__ = {"schema": "identity"}

    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    # Every new account starts on the free Explorer tier. Paid tiers are only
    # granted by a verified Stripe checkout / explicit downgrade-resistant
    # plan change — never by the schema default (bug: signups became paid).
    plan_tier: Mapped[str] = mapped_column(
        String(32), default="explorer", server_default="explorer"
    )
    billing_cadence: Mapped[str] = mapped_column(
        String(32), default="monthly", server_default="monthly"
    )
    seat_count: Mapped[int] = mapped_column(default=1, server_default="1")
    current_period_end: Mapped[dt.datetime | None] = mapped_column(default=None, nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(
        default=False, server_default=text("false"), nullable=False
    )
    stripe_customer_id: Mapped[str | None] = mapped_column(
        String(255), default=None, nullable=True
    )
    # Onboarding (migration 0043).
    organization_type: Mapped[str | None] = mapped_column(String(64), default=None, nullable=True)
    country_code: Mapped[str | None] = mapped_column(String(2), default=None, nullable=True)
    team_size: Mapped[str | None] = mapped_column(String(16), default=None, nullable=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(
        String(255), default=None, nullable=True
    )


class Principal(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "principal"
    __table_args__ = {"schema": "identity"}

    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.account.id"), index=True
    )
    email: Mapped[str] = mapped_column(String(320), unique=True)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    # The join key to whichever Supabase Auth (GoTrue) user this principal
    # corresponds to — see migration 0012 and identity/supabase_auth.py.
    # Not a secret like a password or session-token hash would be, so unlike
    # those (see migration 0009's docstring) it is mapped here rather than
    # only ever touched via raw SQL.
    supabase_user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), unique=True)
    role: Mapped[str] = mapped_column(String(32), default="admin", server_default="admin")
    totp_secret: Mapped[str | None] = mapped_column(String(128), default=None, nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    # Settings -> Account -> Display name (bug T10). Null means "not
    # customised yet" - service.default_display_name derives one from the
    # email in that case, rather than every existing principal needing a
    # backfilled value.
    display_name: Mapped[str | None] = mapped_column(String(120), default=None, nullable=True)
    # Onboarding profile (migration 0043).
    job_title: Mapped[str | None] = mapped_column(String(120), default=None, nullable=True)
    preferences: Mapped[dict[str, object]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    onboarding_completed_at: Mapped[dt.datetime | None] = mapped_column(
        default=None, nullable=True
    )


class OrganizationInvitation(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "organization_invitation"
    __table_args__ = {"schema": "identity"}

    account_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.account.id", ondelete="CASCADE"), index=True
    )
    invited_by_principal_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("identity.principal.id", ondelete="SET NULL"),
        nullable=True,
    )
    email: Mapped[str] = mapped_column(String(320))
    role: Mapped[str] = mapped_column(String(32), default="analyst", server_default="analyst")
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(String(32), default="PENDING", server_default="PENDING")
    expires_at: Mapped[dt.datetime]
    accepted_at: Mapped[dt.datetime | None] = mapped_column(default=None, nullable=True)


class Session(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "session"
    __table_args__ = {"schema": "identity"}

    principal_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("identity.principal.id"), index=True
    )
    expires_at: Mapped[dt.datetime]
    revoked_at: Mapped[dt.datetime | None] = mapped_column(default=None)
