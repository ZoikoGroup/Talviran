from functools import lru_cache

from pydantic import SecretStr, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"

    # Runtime app connection: the unprivileged `talvrin_app` role (created by
    # infra/init-db/01-roles.sql) — this is the role RLS policies actually
    # apply to. Never point this at the superuser.
    database_url: str = "postgresql+asyncpg://talvrin_app:talvrin_app@localhost:5433/talvrin"

    # Migrations only (Alembic reads this, not database_url): the superuser
    # role, since DDL (CREATE TABLE/SCHEMA/POLICY) needs privileges the app
    # role deliberately doesn't have.
    admin_database_url: str = "postgresql+asyncpg://talvrin:talvrin@localhost:5433/talvrin"

    # A genuinely separate database for tests/integration (infra/init-db/
    # 02-test-database.sql creates it) - conftest.py's db_session/
    # _truncate_test_tables point here, never at database_url/
    # admin_database_url. Before this existed, running the integration
    # suite while also testing through the browser silently wiped the
    # signed-in account/conversation and all seeded governance/reference
    # data mid-session - a real incident, not a hypothetical one.
    test_database_url: str = (
        "postgresql+asyncpg://talvrin_app:talvrin_app@localhost:5433/talvrin_test"
    )
    test_admin_database_url: str = "postgresql+asyncpg://talvrin:talvrin@localhost:5433/talvrin_test"

    redis_url: str = "redis://localhost:6380/0"
    dmo_base_url: str = "https://www.dmo.gov.uk"

    # Local-filesystem backend for market.SourceArtifact.storage_ref
    # (ENG-ARCH-003 names S3-compatible object storage as the eventual
    # target - not wired up yet, same gap SourceArtifact's own docstring
    # flags). Content-addressed by sha256, so this default is safe to
    # share across dev/test runs on one machine.
    artifact_storage_root: str = "var/artifacts"
    secret_key: SecretStr = SecretStr("dev-only-change-me")
    cors_allow_origins: list[str] = [
        "http://localhost:5173",
        "https://app.talvrin.com",
        "https://talvrin.com",
        "https://talvrin.vercel.app",
    ]

    # Where a Supabase password-reset email should send the user back to —
    # the frontend's own origin, not one of (possibly several)
    # cors_allow_origins, which answers a different question (who may call
    # this API from a browser) and shouldn't be overloaded to answer this one.
    frontend_url: str = "http://localhost:5173"

    # Wraps the per-account data keys that encrypt research content
    # (SEC-001 §15.1). Base64 of 32 bytes. The default is a fixed development
    # value and is useless as a secret — `CookiePolicy.for_environment` style
    # fail-closed behaviour lives in research.keys.build_key_wrapper, which
    # refuses to start outside development unless this is overridden or a KMS
    # key is configured instead.
    content_master_key: SecretStr = SecretStr("ZGV2LW9ubHktbWFzdGVyLWtleS0zMi1ieXRlcyEhISE=")

    # The User-Agent sent to SEC EDGAR. SEC's fair-access policy asks
    # automated clients to name a company and a contact: the requester is
    # Zoiko Markets Inc. and the contact the shared regulatory-data mailbox
    # (TAL-DATA-REG-003; Corporate IT confirmed control 2026-12-27). With it,
    # www.sec.gov's filing archive answers too (403 without a contact).
    sec_user_agent: str = "Zoiko Markets Inc. data@zoikogroup.com"

    # Set in production to wrap DEKs with Cloud KMS rather than a local key:
    # "projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>".
    kms_key_name: str | None = None

    # Supabase Auth (GoTrue) is the credential and session engine — see
    # identity/supabase_auth.py. Required, not defaulted: an app that started
    # with no way to reach its own auth provider should fail at boot, not on
    # the first user's sign-in attempt.
    supabase_url: str
    #: The public anon key. Safe to ship to a browser by Supabase's own
    #: design; used here from the backend only, which is a strictly smaller
    #: exposure than that.
    supabase_anon_key: str
    #: Not used by anything yet — reserved for a future admin operation
    #: (e.g. force-deleting a Supabase user on account deletion) that would
    #: need it. Optional so its absence doesn't block everything else.
    supabase_service_role_key: SecretStr | None = None

    #: Twelve Data equities connector (free tier, ~8 requests/minute).
    #: Optional, not required at boot: only the equity connector itself
    #: needs it, and only when it actually runs.
    twelve_data_api_key: SecretStr | None = None

    #: Gemini embeddings (P4 EVID-001 E3 semantic retrieval) and generation
    #: (P4b ai_gateway - talvrin-pro's registered provider, though the
    #: "pro" model line has zero free-tier quota on this key as of
    #: 2026-09-22; see ai_gateway/providers/gemini_client.py). Optional,
    #: not required at boot: only the pipelines that use it need it.
    gemini_api_key: SecretStr | None = None

    #: Groq (P4b ai_gateway - talvrin-go's registered provider, PRODUCTION
    #: since live-verified 2026-09-22; see ai_gateway/providers/
    #: groq_client.py). Optional, not required at boot: only the ai_gateway
    #: pipelines that use it need it.
    groq_api_key: SecretStr | None = None

    #: Research runs (plan item 2.1): let a model propose a run's plan
    #: (ai_gateway/plan_proposal.py, research/runs/planning.py). Off by
    #: default: until it is switched on, every run uses the deterministic
    #: planner, exactly as before. When on, a run is planned by the research
    #: worker, and still falls back to the deterministic plan whenever the
    #: model is unavailable or its plan is rejected.
    research_run_model_planning: bool = False

    #: Tradeweb Market InSite (market/connectors/tradeweb_gilts/client.py) -
    #: real gilt closing prices (clean/dirty price, yield), not a
    #: model-implied estimate. A real registered account, live-verified
    #: 2026-09-23 (real login, real 972-row CSV export). Licensed for
    #: "non-professional and non-commercial use" only (the export flow's
    #: own terms-of-use dialog says so) - fine for development, not a
    #: substitute for a real commercial data agreement before any paid
    #: product launch. Optional, not required at boot: only the connector
    #: itself needs it, and only when it actually runs.
    tradeweb_username: str | None = None
    tradeweb_password: SecretStr | None = None

    #: Resend email provider configuration for objective price & market alerts
    resend_api_key: SecretStr | None = None
    alerts_from_email: str = "alerts@talvrin.com"
    support_inbox_email: str = "talvrin@zoikogroup.com"
    support_from_email: str = "support@app.talvrin.com"

    #: Direct SMTP transport (e.g. a real hosted mailbox) for transactional
    #: email - checked before Resend in send_transactional_email() so a
    #: configured mailbox is used in preference to a third-party API key.
    #: Optional: only required when that mailbox is actually the transport.
    smtp_host: str | None = None
    smtp_port: int = 465
    smtp_user: SecretStr | None = None
    smtp_pass: SecretStr | None = None
    smtp_from: str | None = None

    #: Who gets the operations alert email when a scheduled job finds a
    #: problem (scripts/_ops_alert.py). Unset means the SMTP mailbox itself
    #: (SMTP_FROM, else SMTP_USER), so an alert still goes somewhere a person
    #: reads without any extra setting.
    ops_alert_email: str | None = None

    #: Stripe billing configuration
    stripe_secret_key: SecretStr | None = None
    stripe_publishable_key: str | None = None
    stripe_webhook_secret: SecretStr | None = None

    @model_validator(mode="after")
    def _frontend_url_not_localhost_in_production(self) -> "Settings":
        """Password-reset links, organization-invite links and Stripe
        checkout return URLs are all built from frontend_url
        (identity/service.py, organization.py, commercial/service.py). A
        production deploy that forgot to set FRONTEND_URL would otherwise
        silently keep the localhost default and mail real users a link to
        their own machine - confirmed as bug T9's "reset link opens
        localhost" symptom. Mirrors CookiePolicy.for_environment's same
        fail-closed rule: anything not explicitly development/test must not
        get the development-only default.
        """
        if self.environment.lower() not in {"development", "test"}:
            host = self.frontend_url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
            if host in {"localhost", "127.0.0.1", "0.0.0.0"}:
                raise ValueError(
                    "frontend_url is still a localhost default "
                    f"({self.frontend_url!r}) outside development/test "
                    f"(environment={self.environment!r}). Set FRONTEND_URL to "
                    "this deployment's real origin (e.g. https://app.talvrin.com)."
                )
        return self


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        # pydantic-settings validates the raw dict of env-var strings it
        # assembled, not the already-typed Settings instance - so a
        # mode="after" validator failure (e.g.
        # _frontend_url_not_localhost_in_production) reports that raw input
        # dict verbatim as `input_value`, every secret included in
        # plaintext, regardless of SecretStr field types (confirmed via a
        # real production deploy log: SecretStr alone did not stop this).
        # Re-raise using only each error's own message text - never
        # exc.errors()'s `input`/`input_value`/`str(exc)` - and suppress
        # chaining so the original ValidationError (and the dict it holds)
        # is never printed by a default traceback either.
        messages = "; ".join(err["msg"] for err in exc.errors())
        raise RuntimeError(f"Invalid configuration: {messages}") from None
