# Talvrin

**A Zoiko Group platform — source-linked evidence and monitoring for public markets.**

> Reach a defensible view faster. Know when it changes.

Talvrin answers questions about public markets with **source-linked facts**,
**reproducible financial calculations**, and **objective monitoring and alerts**. It
never gives a platform-authored investment recommendation: no buy/sell/hold, price
targets, rankings or suitability advice. That limit is enforced in code
(`policy.pdp`), not just in policy.

The market scope is **UK and US**: UK gilts, US Treasuries, the Bank of England and
US Treasury yield curves, GBP/USD, UK and US macro data, and a set of UK/US
equities. The core is built so new markets are added as packs/adapters, not by
forking it.

## Engineering doctrine

> Facts before language. Calculations before interpretation. Evidence before
> assertion. Policy before execution. Monitoring before engagement gimmicks.

- **Three separate truth classes:** `SourceObservation` → `AcceptedFact` → `CalculationResult`, tied together by an immutable `EvidenceBundle`. AI can never write canonical truth.
- **Bitemporal facts:** every fact carries valid-time and knowledge-time.
- **Fail-closed** rights and jurisdiction/policy checks, enforced server-side.
- **Monitoring is the recurring-value engine**, with proven coverage (a silently-dead rule is a product failure).
- **AI only explains** pre-computed evidence, through a single controlled gateway, and can be switched off without breaking facts, calculations or monitoring.

## Status

Live in production:

- Web app: <https://app.talvrin.com>
- API: <https://api.talvrin.com> (versioned under `/api/v1`)

What runs today:

- A research chat that answers from accepted facts, calculations and indexed
  documents, with citations, freshness labels and an evidence panel. AI wording
  goes through the AI Gateway; when the gateway is off, a rule-based answer is
  given instead.
- Live data from the UK DMO (gilt terms), Bank of England (gilt curve, FX),
  TreasuryDirect and FedInvest (Treasury terms and prices), the US Treasury yield
  curve, Frankfurter (FX), DBnomics (World Bank and ONS macro data) and Twelve
  Data (equities). Production refreshes four times a day.
- Approved, golden-tested calculations: gilt and Treasury prices from the curves,
  gilt price/yield, duration and DV01, holding-period return, and the
  gilt–Treasury spread.
- Watchlists, monitoring rules, alerts by email and in the app, with coverage
  tracking and paging when monitoring stops.
- Accounts on Supabase Auth, per-account encryption of research content,
  row-level security, rights checks on every display, export and share.

Work still to do is tracked in the completion plan (`docs/plan/plan.json`, built
into `docs/Talvrin_Completion_Plan.docx`).

## Repository layout

| Path | What it holds |
|------|---------------|
| [`backend/`](backend/) | FastAPI modular monolith, Alembic migrations, workers and ops scripts |
| [`frontend/`](frontend/) | React + Vite web app |
| [`infra/`](infra/) | Local Postgres/Redis (Docker Compose) and the production ingestion timer |
| [`db/`](db/) | Pointer to where the schema and migrations live |
| [`landing/`](landing/) | Placeholder for the public marketing site (only a plan so far) |
| [`docs/`](docs/) | The controlled engineering specifications |
| `.github/workflows/` | Backend CI, the AI evaluation gate, and deploy on merge to `main` |

`CLAUDE.md` is the most detailed and current guide to how the code fits together.

## Documentation

The controlled engineering estate lives in [`docs/`](docs/). Code comments cite
these by section (for example "DATA-002 §7"). Start with:

| Doc | Purpose |
|-----|---------|
| `DOC-001` | Documentation estate / governance index |
| `PRD-001` | Product requirements & functional spec |
| `ENG-ARCH-003 v4.1` | Backend architecture (the technical master) |
| `DATA-001 / DATA-002` | Canonical data model / ingestion & reconciliation |
| `RIGHTS-001` | Data rights & entitlements |
| `FIN-001` | Financial calculation methodology |
| `MON-001` | Monitoring rules & alerting |
| `EVID-001` | Evidence, provenance & document intelligence |
| `AI-001` | AI gateway, retrieval & model safety |
| `API-001` | Application & integration API contract |
| `POL-001` | Jurisdiction & regulatory policy |
| `SEC-001` | Security, privacy & access control |
| `QE-001` | Quality engineering & release standard |
| `OPS-001` | Platform operations, deployment & readiness |

---
_Confidential — Internal._
