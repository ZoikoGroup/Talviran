# backend

Talvrin's core engine — a **modular monolith** (per `ENG-ARCH-003`). Each module
owns its own Postgres schema and exposes writes only through its own service
layer; cross-module direct writes are prohibited (this is the future
service-extraction seam).

Stack: **FastAPI + SQLAlchemy 2.x (async) + Alembic + Postgres 16 (pgvector) +
Redis**, Python 3.12+, dependencies managed with `uv`.

## Modules (`app/modules/`)

- `identity` — accounts and principals, mirrored from Supabase Auth (SEC-001)
- `reference` — instruments, issuers, aliases (ISIN, CUSIP, ticker) (DATA-001)
- `market` — connectors, source observations, reconciliation, accepted facts, freshness (DATA-002)
- `evidence` — evidence bundles, research-answer assembly, document acquire/parse/embed and search (EVID-001)
- `calculation` — versioned calculation specs, golden-tested implementations, results, job queue (FIN-001)
- `monitoring` — rules, evaluation, alerts, email delivery and retries, coverage, dead-man watcher (MON-001)
- `ai_gateway` — the only path to any AI model provider (AI-001)
- `research` — chats, projects, messages, shares, research jobs and research runs (plans of
  approved steps with limits, `research/runs/`), encrypted at rest per account
- `rights` — data-rights decisions per action: retrieve, store, embed, display, export (RIGHTS-001)
- `policy` — the fail-closed Policy Decision Point and the `AllowedOutputType` gate (POL-001)
- `commercial` — plans, entitlements, usage quotas, checkout
- `support` — support tickets and their email outbox
- `audit` — cross-cutting event log
- `api` — the versioned REST contract (`/api/v1/...`, API-001)

Every user-facing response is gated through `policy.pdp.evaluate()` against a
closed `AllowedOutputType` enum before it reaches a caller. Talvrin never produces
buy/sell/hold recommendations, by design.

## Local setup

1. Bring up Postgres and Redis:
   ```
   docker compose -f ../infra/docker-compose.yml up -d
   ```
   The Postgres image must be `pgvector/pgvector:pg16`; a plain `postgres:16`
   fails at the first migration that runs `CREATE EXTENSION vector`.
2. Copy `.env.example` to `.env` and fill it in.
3. Install, migrate and seed:
   ```
   uv sync
   uv run alembic upgrade head
   uv run python -m scripts.seed_dev          # governance, reference and pilot data
   uv run python -m scripts.seed_ai_gateway   # AI provider/model registry
   uv run python -m scripts.ingest_dev_data   # real connectors against live sources
   ```
4. Run the API:
   ```
   uv run uvicorn app.main:app --port 8000 --reload
   ```
   `GET /healthz` returns `{"status": "ok"}`.
5. Start the workers you need. **uvicorn does not run them**, and nothing tells
   you they are missing: without the research worker the chat spins forever, and
   without the monitoring worker rules never evaluate.
   ```
   uv run python -m scripts.run_research_worker --loop --poll-seconds 5
   uv run python -m scripts.run_monitoring_worker --loop --poll-seconds 30
   uv run python -m scripts.run_calculation_worker --loop --poll-seconds 5
   uv run python -m scripts.run_deadman_watcher --loop --poll-seconds 60
   ```

**Only run one `uvicorn --reload` instance at a time.** Two processes on the same
port on Windows can leave one serving stale routes, with no error in either
terminal.

## Testing

```
uv run pytest tests/unit -q          # no external services
uv run pytest tests/integration -q   # needs Postgres + Redis, test DB migrated
uv run pytest tests/golden -q        # calculation golden corpus / dual implementation
uv run ruff check .
uv run mypy app alembic tests        # what CI runs
```

Integration tests use their own database, `talvrin_test` (`TEST_DATABASE_URL` and
`TEST_ADMIN_DATABASE_URL` in `.env`). It is created when the Postgres cluster is
first initialised (`infra/init-db/02-test-database.sql`) and needs its own
migration:

```
ADMIN_DATABASE_URL=postgresql+asyncpg://talvrin:talvrin@localhost:5433/talvrin_test uv run alembic upgrade head
```

A wall of schema-looking errors in integration tests usually means this step was
missed, not a real regression. Don't run two integration test runs at the same
time; they share that database.

CI (`.github/workflows/backend-ci.yml`) runs ruff, mypy, both migrations and the
whole pytest suite. `ai-eval-gate.yml` runs the AI evaluation suite for each
production model.

## Scripts (`scripts/`)

Production and workers:
- `run_ingestion_worker.py` — one production refresh of every live UK/US source,
  run four times a day by the systemd timer in `infra/systemd/`. Exits 1 with
  `PAGE:` lines and emails ops when a source fails, data goes stale or
  monitoring stops. `--test-alert` sends one test email.
- `run_research_worker.py`, `run_monitoring_worker.py`,
  `run_calculation_worker.py`, `run_deadman_watcher.py` — the background workers.

Data loading:
- `ingest_dev_data.py` — dev ingest from live sources (BoE curve with a captured
  fallback).
- `onboard_all_gilts.py`, `onboard_all_treasury_securities.py`,
  `price_all_treasury_notes_bonds.py` — load and price the full gilt and Treasury
  lists.
- `load_documents.py` and the `ingest_*/parse_*/embed_*` scripts — the document
  corpus used for search.

Governance:
- `approve_calculation_spec.py`, `rerun_calculation_spec_version.py`,
  `propose_golden_corpus_version.py` — calculation spec approval tooling.
- `seed_ai_gateway.py`, `ai_gateway_ops.py`, `run_ai_eval_suite.py` — AI model
  registry, kill switch and evaluation.
- `export_openapi.py` — regenerates the committed `openapi.json`. Run it whenever
  an API schema changes.

## Known infra flakiness

Docker Desktop on Windows dev machines occasionally restarts its VM, stopping
every container with no error in the app. Symptoms are
`ConnectionError: unexpected connection_lost()`, or `role "root" does not exist`
in the Postgres logs. Check `docker ps -a` and restart the containers; right after
a restart, Postgres refuses connections for a short while ("the database system
is starting up").
