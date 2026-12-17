# infra

## Local development

`docker-compose.yml` runs:

- **Postgres** — `pgvector/pgvector:pg16` on port 5433. A plain `postgres:16`
  image fails at the first migration that runs `CREATE EXTENSION vector`.
- **Redis 7** on port 6380.

```
docker compose -f infra/docker-compose.yml up -d
```

`init-db/` runs once, when the Postgres data volume is first created: it makes the
database roles (`01-roles.sql`) and the separate `talvrin_test` database used by
integration tests (`02-test-database.sql`). An existing volume does not re-run it.

## Production

- **Deploy:** a merge to `main` runs `.github/workflows/deploy.yml`. It updates
  the server, runs `alembic upgrade head`, restarts the API and the research,
  calculation and monitoring workers, then builds and swaps in the frontend.
- **Scheduled data refresh:** `systemd/` holds the timer that runs
  `backend/scripts/run_ingestion_worker.py` at 00:15, 06:15, 12:15 and 18:15 UTC.
  It is installed once, by hand, on the server; deploys neither install nor update
  it. See [`systemd/README.md`](systemd/README.md).
