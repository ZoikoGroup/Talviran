# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Talvrin (Zoiko Group) — a global, source-linked research and monitoring platform for public markets. It answers questions with **source-linked facts, reproducible calculations, and evidence-backed AI prose** — it never produces buy/sell/hold recommendations, price targets, or suitability advice; that perimeter is enforced in code (`policy.pdp`), not just policy. Engineering doctrine, restated because it explains otherwise-surprising code shapes throughout the backend:

- Three separate truth classes, never merged: `SourceObservation` (raw, as received) → `AcceptedFact` (reconciled canonical truth) → `CalculationResult` (deterministic, versioned, golden-tested). An immutable `EvidenceBundle` ties the ones behind any answer together. **AI can never write to any of these — it only reads and explains.**
- Bitemporal facts: every `accepted_fact` row carries both `valid_range` (when the fact was true in the world) and `knowledge_range` (when the platform believed it) — a GiST exclusion constraint enforces no two versions overlap on both.
- Identity resolution is deterministic-only, never fuzzy (an ISIN/ticker either matches an existing alias exactly or the observation is skipped and logged — never auto-created, never guessed).
- Fail-closed policy/rights checks, enforced server-side, never trusted from the client.
- Monitoring is treated as a first-class product surface, not an afterthought — a rule that silently stops evaluating is considered a product failure (hence the coverage-tracking + dead-man-watcher machinery).

The controlled engineering spec estate lives in `docs/` as numbered docs (`DATA-001`, `DATA-002`, `EVID-001`, `AI-001`, `RIGHTS-001`, `POL-001`, `FIN-001`, `MON-001`, `SEC-001`, etc. — see root `README.md` for the full index). Code comments cite these by section (e.g. "DATA-002 §7") — when a comment references one, that doc is the actual source of truth for *why*, not just decoration.

Two independent contributors have been building this concurrently (module-owned schemas make that tractable) — expect to see two distinct-but-consistent code voices across modules, and expect that a module you haven't touched yet may already solve a problem you're about to reach for a new pattern to solve.

## Commands

### Backend (`backend/`, run from that directory)

```
uv sync                                    # install/sync deps
uv run alembic upgrade head                # migrate the dev DB
uv run python -m scripts.seed_dev          # seed governance/reference/pilot data (idempotent)
uv run python -m scripts.seed_ai_gateway   # seed the AI provider/model registry (idempotent)
uv run python -m scripts.ingest_dev_data   # run real connectors against live sources into accepted_fact
uv run python -m scripts.run_ingestion_worker   # one production-style refresh (exit 1 + PAGE: lines on a problem)
uv run python -m scripts.run_ingestion_worker --test-alert   # send one test alert email (SMTP from .env) and exit
uv run uvicorn app.main:app --port 8000 --reload   # GET /healthz -> {"status": "ok"}

# Both of these are separate, manually-started background processes - uvicorn alone does not
# run either. Forgetting them is silent: no error anywhere, just a chat that spins forever
# (no research_job worker) or a monitoring rule that never evaluates (no monitoring worker) -
# confirmed as a real incident 2026-12-03, not a hypothetical.
uv run python -m scripts.run_research_worker --loop --poll-seconds 5     # processes research.research_job and research runs
uv run python -m scripts.run_monitoring_worker --loop --poll-seconds 30  # evaluates ARMED monitoring rules
uv run python -m scripts.run_deadman_watcher --loop --poll-seconds 60    # pages if the monitoring worker above goes stale

uv run pytest tests/unit -q                # no external services required
uv run pytest tests/integration -q         # needs Postgres+Redis up, both DBs migrated to head
uv run pytest tests/golden -q              # calculation golden-corpus / dual-implementation gate
uv run pytest tests/integration/test_foo.py::test_specific_case -q   # single test

uv run ruff check .                        # lint
uv run mypy app/ scripts/                  # typecheck
```

Local Postgres/Redis: `docker compose -f infra/docker-compose.yml up -d` (Postgres image is `pgvector/pgvector:pg16` — a plain `postgres:16` will fail the moment a migration hits `CREATE EXTENSION vector`). **Integration tests run against a genuinely separate `talvrin_test` database** (`TEST_DATABASE_URL`/`TEST_ADMIN_DATABASE_URL` in `.env`, created by `infra/init-db/02-test-database.sql` on first cluster init) — it needs its own `alembic upgrade head` too:
```
ADMIN_DATABASE_URL=postgresql+asyncpg://talvrin:talvrin@localhost:5433/talvrin_test uv run alembic upgrade head
```
Forgetting this is the single most common cause of a wall of integration-test errors that look schema-related but aren't a real regression.

Only run one `uvicorn --reload` instance at a time (two racing for the same port on Windows silently leaves one serving stale routes, 404ing unpredictably with no error in either terminal). Docker Desktop on Windows dev machines occasionally drops its VM, killing every container silently — `ConnectionError: unexpected connection_lost()` or `role "root" does not exist` in the Postgres logs means check `docker ps -a` and restart the containers, not investigate the app.

### Frontend (`frontend/`, run from that directory)

```
npm install
npm run dev         # http://localhost:5173
npm run build        # tsc --noEmit && vite build - the real CI gate
npm run typecheck    # tsc --noEmit alone
npm test             # vitest unit tests (*.test.ts beside the code)
npm run test:e2e     # Playwright tests in tests/, against the running dev server
```

`VITE_USE_MOCK=true` in `.env` gives an offline dev fallback (canned replies from `src/data/mockReply.ts`) — never true in a production build regardless of the env var, since `import.meta.env.PROD` is compile-time baked. There is no lint config in the frontend; `npm run build`'s `tsc --noEmit` is the gate the deploy runs, and the Vitest/Playwright suites are run by hand.

## Architecture

### Backend: modular monolith, one schema per module

Modules under `app/modules/`, each owning its own Postgres schema and writable only through its own service layer (cross-module direct writes are prohibited — this is the intended future service-extraction seam):

- `identity` — Supabase Auth (GoTrue) is the credential/session engine (see `identity/supabase_auth.py`); this app's own `identity.principal`/`account` tables mirror it locally, keyed on `supabase_user_id`, for RLS and everything else to join against.
- `reference` — instruments/issuers/aliases. `instrument_type` is a plain string (not an enum) discriminating which 1:1 "asset-adapter" table holds type-specific terms — today only `FiSovereignTerms` (bond terms) exists; equities/FX/macro deliberately don't get an adapter table since only price data is needed for them so far.
- `market` — connectors + the ingestion pipeline (`DATA-002`). See "The connector pipeline" below.
- `evidence` — evidence bundles/members (the FACT/CALCULATION/DOCUMENT_SPAN discriminated union behind every answer), plus the newer document-intelligence pipeline (acquire → parse → embed, `EVID-001`) backing semantic + lexical retrieval over documents (pgvector + Postgres FTS).
- `calculation` — versioned `calculation_specification`s that must pass a golden-corpus + dual-independent-implementation gate (`scripts/approve_calculation_spec.py`) before moving DRAFT → APPROVED; nothing computes under an unapproved spec. Job-queue handoff (`pipeline/job_queue.py`, `FOR UPDATE SKIP LOCKED`) rather than synchronous compute-in-request. Yield scenarios (plan item 2.2) reprice a bond under a typed shock (add bp/pp, set a yield, multiply): a gilt (`gilt_yield_shock_v1`, `pipeline/gilt_yield_shock_scenario.py`) from its newest model risk-metrics result, a US Treasury Note or Bond (`treasury_yield_shock_v1`, `pipeline/treasury_yield_shock_scenario.py`) from its newest FedInvest-price risk result. The baseline is rebuilt exactly from its stored price and refused if it no longer matches; each scenario is stored once by `pipeline/yield_shock_scenario.py` as a `*_YIELD_SHOCK_SCENARIO` result with basis SCENARIO, never an accepted fact, and the chat (`evidence/service.py::scenario_answer`) and the run operator `run_scenario` label it conditional. A shock with no unit or outside its range, or a bond whose starting price may not be shown, is refused, and nothing is stored. Corrections (plan item 2.3): `calculation_input` (result ← fact) plus `calculation_dependency` (result ← result: model risk metrics ← model price, scenario ← baseline; a new pipeline that reads another result must record this edge via `lineage.record_dependency`) form the dependency graph. A material correction records its exact impact set - calculations at any depth, messages, conversations, projects, alerts - in `market.correction_impact` (`correction_propagation.py`), and the ingestion worker then recomputes those calculations through their own approved pipelines in dependency order (`calculation/correction_recompute.py`), stopping, never guessing, on an unapproved method, with one `calculation.correction_recompute` row per calculation. A STOPPED or BLOCKED calculation is retried on every run (approving its method clears it) and warned about until it goes through or a person keeps the original with `scripts/review_correction_recompute.py` (audited, never retried). A reopened answer the correction reached is never rewritten: `GET /chats/{id}` adds a notice beside it (`evidence/correction_notice.py`) naming the corrected figure, its old and new values (only while every source behind both facts allows display), and each cited calculation's recompute status, and the chat offers to ask the question again. `GET /chats` counts each chat's corrected answers, and the sidebar marks those chats and totals them per project. Hypotheses (plan item 2.4): `hypothesis_test_v1` tests a user's proposition about one series (a UK gilt spot rate, a US Treasury par yield, a GBP/USD/EUR pair, a share's closing price named by its exact exchange ticker, or ONS's monthly UK CPI rate, tested month by month; rose or fell every day, net rise or fall, always above or below a threshold) over an explicit date range, returning SUPPORTED, CONTRADICTED or INCONCLUSIVE with the evidence on each side - never a rating. A weekday with no value (holiday or gap) is named as missing, never filled in; association and causal questions are always inconclusive. `calculation/pipeline/hypothesis_test.py` stores the result (basis HYPOTHESIS_OUTCOME) with every fact it read as an input, so a correction re-tests it. A hypothesis is saved only when the user asks (Save and monitor in the chat; `research/saved_hypotheses.py`, migration 0051, `/api/v1/hypotheses`): each ingestion run re-tests every saved one, a late or corrected value supersedes its result, and Monitoring > Saved Hypotheses flags when its evidence changed. The chat recognises a complete hypothesis with `evidence/hypothesis_question.py` (deterministic; anything incomplete falls through), and the run planner turns such a part into a typed `evaluate_hypothesis` step.
- Saved research (plan item 2.6, migration 0053, `research/saved_research.py`, `/api/v1/research/saved`): a user saves a chat answer with its view (panel, sort, filter, units, comparison period, a scenario the answer cites - a closed set, encrypted with the account's key). A saved item references the stored answer, never a copy, so reopening shows exactly that answer, rechecked for display rights, with any correction notice and any later answer saved as its revision named beside it, never substituted. Changing the view or adding a revision quotes the version seen in If-Match; a stale one gets 412.
- `monitoring` — rules → evaluations → alerts → delivery, plus **two independent liveness concepts** that are easy to conflate: coverage tracking (is this specific rule being evaluated on schedule) vs. the dead-man watcher (is the evaluator process itself alive at all) — deliberately run as separate processes so one can't be trusted to report the other's death.
- `ai_gateway` — the **single controlled path** to any model provider (`AI-001`). See "The AI Gateway" below.
- `research` — conversations/projects/messages/shares, envelope-encrypted at rest per account. `research/runs/` (plan item 2.1, TAL-GAP-002 §3-4) turns a question into a compiled plan of approved operators (24 steps, depth 6, 3 concurrent, 2 retries, 180 s, a cost budget), executed by the research worker with fenced leases; `/api/v1/research/runs` creates, reads, cancels and lists a run's numbered events. Operators call deterministic services only: a new one must be registered in `operators.py` or the compiler rejects any plan using it. The chat sends a question with more than one part (`frontend/src/lib/questionParts.ts`, which mirrors `runs/planner.py`) as a run and shows its steps live; a finished run writes its question and one assistant message per part into the conversation (`runs/transcript.py`), and the chat reads its answers back from that transcript. Run parts get no AI rewrite. With `RESEARCH_RUN_MODEL_PLANNING=true` (off by default) a run is created RECEIVED and the research worker plans it (`runs/planning.py`): a model proposes the plan (`gateway.propose_plan`, the second ungrounded task type migration 0048 allows), which must answer exactly the question's own parts in order, name no identifier the user did not write, and pass the same compiler; one repair if rejected, then the deterministic plan. Planning calls count against the run budget, and the RUN_PLANNED event records the plan's source. Once every step has finished, a run gets one repair pass (`executor._repair`): steps that failed for a reason a retry could cure get one more attempt, and their dependants and the validation step rerun, only if the remaining budget covers it.
- `rights` / `policy` — `rights.evaluate_action` gates data-usage actions (retrieve/store/embed/display/export/redistribute are independently evaluated — a rights profile might permit indexing a document's text but not sending it to a third-party embedding API); `policy.pdp` is the fail-closed Policy Decision Point every user-facing response is gated through against a closed `AllowedOutputType` enum, which structurally excludes anything recommendation-shaped.
- `commercial` — plans, entitlements, usage quotas and checkout. `support` — support tickets and their email outbox.
- `audit` — cross-cutting event log.
- `api/v1` — the versioned REST contract.

### The connector pipeline (`market/connectors/*`, `market/pipeline/*`)

Every data source (UK DMO gilts, Bank of England yield curve and FX, TreasuryDirect securities, FedInvest Treasury prices, the US Treasury par yield curve, Frankfurter FX, DBnomics macro — World Bank yearly series plus ONS's monthly UK CPI rate — and Twelve Data equities) follows the same shape, defined structurally by `connectors/base.py`'s `Connector` Protocol: `discover → acquire → verify_transport → identify_schema → parse → checkpoint → health`. A connector is *forbidden* from resolving identity, reconciling, or writing `accepted_fact` — it only acquires and normalises. Callers must go through `validate_and_parse()`, never call `.parse()` directly, or the transport/schema checks are dead code.

Downstream, `pipeline/ingest_tail.py`'s `ingest_and_reconcile()` is the shared tail every metric-specific `ingest_*_candidate` function calls: get-or-create a `SourceObservation` (idempotent on a semantic key hash), then `reconcile.py::reconcile_and_publish()` — **the only code path allowed to write `accepted_fact`**. Reconciliation groups candidates by exact value; a `ReconciliationPolicy` (per-metric, not global) decides `FLAG_CONFLICT` vs `PREFER_ORDER` when more than one source disagrees (GBP/USD is the one metric with two live sources, Frankfurter and the BoE, so `FX_SPOT_RATE_POLICY` is where this fires in production; every other metric has one source today).

Identity resolution (`pipeline/identity_resolution.py`) is deterministic-only: exact alias match (ISIN, or `TICKER` as `"{EXCHANGE}:{SYMBOL}"`) or the observation is skipped and logged — never fuzzy-matched, never auto-creates a new `reference.instrument`. Subjects with no natural "instrument" identity (an FX pair, a yield-curve tenor point, a macro series) skip `reference.instrument` entirely and use a fixed `uuid.uuid5()` derived from a descriptive string instead — see `curve_ingest.py`, `fx_ingest.py`, `macro_ingest.py` for the pattern.

Replay (plan item 2.5, `market/replay.py`) keeps a fact's three times apart: effective period (`valid_range`), source-publication time and Talvrin's recorded time (`knowledge_range`). System replay ("what did Talvrin know on <date>") cuts on recorded time; market replay ("what was public by <date>") cuts on publication time. No daily price or yield source states a first-publication time (checked live 2026-12-25), so a value counts as public only by the source's HTTP Last-Modified (`source_artifact.source_modified_at`, migration 0052) or Talvrin's fetch, whichever is earlier - a "no later than" bound; anything without that proof is named as an unknown vintage, never assumed in. The chat answers both for the US Treasury par and UK gilt spot curves (`evidence/service.py::_replay_curve_reply`), saying which time it cut on and naming each value left out with the reason. A past-dated question about a document topic searches only document versions in the replay (`evidence/queries.py::_cut`: public by the cutoff under the same rule, or fetched by Talvrin by then), so a later-published document never enters the evidence or the text. Every answer from the historical branch carries `historical_cutoff`, and `api/v1/research.py` then neither lets a model reword it nor restate the question - a model's knowledge of later events must not reach a past replay (TAL-GAP-003 V18).

Freshness (`market/freshness.py`) is computed per-call from a `FreshnessProfile` keyed by `metric_id`; an unregistered `metric_id` **raises `KeyError`** rather than silently defaulting to "current" — every new metric's `FreshnessProfile` must ship in the same change as the metric itself.

Production refresh is `scripts/run_ingestion_worker.py`, started four times a day by the systemd timer in `infra/systemd/`. The timer is installed once, by hand, on the server (see that folder's README); deploys neither install nor update it. Until 2026-12-05 there was no scheduler at all, and prod data had silently gone five weeks stale. One run fetches every live UK/US source (each isolated, so one failure never stops the rest), re-reading each one's newest few days and back-filling every day of the last 92 (two years for monthly/yearly macro) that Talvrin holds no value for (`market/backfill.py`): the BoE gilt curve's regular file holds only the current month, so a missed earlier England business day is read from the BoE's 39 MB archive, fetched only then, and missed FedInvest days (at most 10 a run) are the US curve days with no price. Until 2026-12-25 only the newest 5 curve dates were taken, and longer outages stayed holes. The run also re-prices already-priced, unmatured bonds whose model price is older than their curve's newest date, then exits 1 with `PAGE:` lines on stderr if a source failed or a watched daily series is past its metric's `stale_after` (DBnomics macro data only logs `WARN:`). The same run also checks monitoring from outside the evaluator (`scripts/_monitoring_health.py`): it pages if the monitoring worker's heartbeat is over 5 minutes old, if any ARMED rule's coverage has lapsed, or if an alert email was dead-lettered. Production runs no separate dead-man watcher service, so this job is what notices a dead evaluator. The same problems are emailed by `scripts/_ops_alert.py` through `monitoring.delivery.send_transactional_email`, to `OPS_ALERT_EMAIL`, falling back to the SMTP mailbox. A failed send is printed, never raised. `scripts/ingest_dev_data.py` (BoE curve with a captured-fixture fallback, plus the seed gilt's pricing job) remains the manual dev path; both share `scripts/_connector_registry.py`.

### The AI Gateway (`ai_gateway/`)

`gateway.invoke_model()` is the only sanctioned entry point — no other module may import `ai_gateway/providers/*` directly. Per call: kill-switch check → PDP evaluation (same gate every other capability uses) → render a grounded prompt from a caller-supplied `evidence_bundle_id` (refuses to generate anything if the bundle has no renderable items — no bare-string prompts are accepted, so an ungrounded call is structurally impossible) → resolve the PRODUCTION model for the task_type → call the provider → validate the response (citation indices must reference real evidence items, no recommendation-shaped language) → on validation failure, exactly one bounded regeneration attempt, then give up. Every attempt is written to `ai_model_execution` (forensic/audit row) regardless of outcome.

**Product invariant, stated in the module's own docstring: "AI is fully removable" — the platform must keep answering correctly with the Gateway turned off.** Concretely, `InvokeRejected` (no PRODUCTION model, PDP deny, validation failed twice, provider unreachable) must always be handled by falling back to the rule-based answer in `evidence/service.py`, never surfaced as a request failure. `research.py::_try_ai_composed_text` is where that fallback boundary lives today.

Currently in production: `talvrin-go` → Groq (`openai/gpt-oss-20b`), `talvrin-pro` → Gemini (`gemini-flash-lite-latest`) — both proven live before promotion to `PRODUCTION` status, the same governance discipline `approve_calculation_spec.py` applies to calc specs. `scripts/seed_ai_gateway.py` seeds this registry and documents *why* each model was chosen (including a dead-end: `llama-3.3-70b-versatile` doesn't exist on the configured Groq key at all, found via a real API call, not assumed from docs).

### Frontend: sourced live from the backend, not cached locally

`App.tsx` loads the signed-in account's chats/projects from the real API on mount (`listChats`/`listProjects`) — there is deliberately **no local cache of chat content** (a prior version cached everything in one shared `localStorage` key with no account-scoping, which leaked one account's conversations into another's browser session; do not reintroduce a local content cache without account-scoping it). A chat's full transcript is fetched lazily (`getChat`) only once it's actually opened, guarded against duplicate concurrent fetches via a `pendingChatLoads` ref. The app always opens on a fresh compose screen on load rather than resuming the last-open chat.

Rename/move/delete for chats and projects are optimistic-with-rollback: the local state updates immediately, and a failed backend call reverts it and surfaces a dismissible error banner (`syncError`) rather than silently drifting from the server.

A stored assistant message keeps its facts table, citations and (when there is one) its note in a trailing `<!--METADATA ... -->` comment appended to `research.message.content` (`api/v1/research.py::_stored_message_content`); `Message.tsx` strips and renders it, so a reopened chat shows the same table and sources as the live answer. An answer with no facts or citations is stored as exactly its text.

## Known sharp edges worth re-checking before assuming "it just works"

- A new external connector's actual response shape must be verified live (curl it) before writing a parser against assumed/documented shape — this codebase has caught real, wrong assumptions this way more than once (an API's "v1" being quietly deprecated in favour of "v2" with a different shape; a symbol format assumption that turned out wrong).
- Twelve Data's free tier does not cover every symbol (many return "available starting with the Grow/Venture plan") — a `RecordIssue`/quarantine on a specific symbol is not necessarily a bug.
- Windows + `core.autocrlf` can silently corrupt checksum-pinned fixture files (golden corpora) on checkout — `.gitattributes` pins the affected paths to `-text`; if a golden test fails only on a fresh Windows checkout, check bytes against the committed blob before assuming the math is wrong.
- DBnomics' World Bank series lag by years (in December 2026 the newest UK/US CPI and GDP year was 2023), and its copy of BLS CPI stopped in January 2025. Prefer a provider's own monthly series where DBnomics carries one (ONS D7G7.M for UK CPI); check the newest period live before trusting a series' freshness, because the freshness pill measures when Talvrin fetched a value, not how old its period is.
- Chat spinning forever with no error, or a monitoring rule never firing despite ARMED status, is almost always a missing background worker, not a logic bug — `uvicorn` alone does not run `run_research_worker.py` or `run_monitoring_worker.py` (see Commands above). Check `tasklist`/`ps` for them before debugging the request path itself.
