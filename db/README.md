# db

The database schema and migrations live in the backend, not here:

- **Migrations:** `backend/alembic/versions/` (Alembic). Apply with
  `uv run alembic upgrade head` from `backend/`.
- **Models:** each module's `models.py` under `backend/app/modules/`. Each module
  owns its own Postgres schema: `identity`, `reference`, `market`, `evidence`,
  `calculation`, `monitoring`, `research`, `ai_gateway`, `support` and `audit`.
  Rights profiles and policy tables live in `governance`.
- **Local database:** `infra/docker-compose.yml` (`pgvector/pgvector:pg16`, port
  5433). Roles and the separate `talvrin_test` database are created by
  `infra/init-db/` when the cluster is first initialised.

Principles (per `DATA-001` / `ENG-ARCH-003`):

- One PostgreSQL 16 database for every market, with no country-specific tables.
- External identifiers (ISIN, CUSIP, ticker) are aliases on an internal id.
- **Bitemporal** truth: `valid_range` + `knowledge_range`, with a GiST exclusion
  constraint on `accepted_fact` so two versions never overlap on both.
- **Row-level security** scoped by account and principal.
- Least-privilege roles: the app's runtime role cannot bypass row-level security.
- Migrations must stay compatible with the previous release (expand, then
  contract).

Never apply an `alembic revision --autogenerate` result without reading it: it
proposes dropping columns that exist in the database but not in the models.
