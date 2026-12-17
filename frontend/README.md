# frontend

The Talvrin web app, live at <https://app.talvrin.com>.

It calls the backend REST/JSON API (`API-001`) for everything. It holds **no**
business logic, never talks to data vendors or model providers directly, and
treats the server's policy and rights decisions as final.

## Stack

- **React 18** + **Vite 6** + **React Router 7**
- **TypeScript** (strict)
- **Tailwind CSS 3** with CSS-variable design tokens, **shadcn/ui** structure
- **lightweight-charts** and **recharts** for charts, **lucide-react** icons
- **Vitest** (unit tests) and **Playwright** (browser tests)

## Running it

```bash
cd frontend
npm install
cp .env.example .env   # VITE_API_BASE_URL points at the backend (default http://localhost:8000)
npm run dev            # http://localhost:5173
```

The backend must be running, with its research worker, or chat questions will
wait forever (see `backend/README.md`).

`VITE_USE_MOCK=true` swaps the backend for canned replies from
`src/data/mockReply.ts`, for offline work. A production build ignores it.

## Checks

```bash
npm run build       # tsc --noEmit, then vite build - the CI gate
npm run typecheck   # tsc --noEmit alone
npm test            # vitest unit tests (*.test.ts next to the code)
npm run test:e2e    # Playwright tests in tests/, against the running dev server
```

## What's in the app

Routes are defined in `src/main.tsx`. Everything except the public and legal pages
requires sign-in and finished onboarding.

- **Research chat** (`/`, `/research`) — answers with fact tables, citations,
  freshness labels, an evidence panel, a dossier export and share links. Chats and
  projects are loaded from the API. Nothing about a chat's content is cached in
  the browser.
- **Markets** (`/markets`), **Compare** (`/compare`), **Watchlists**
  (`/watchlists`), **Monitoring** (`/monitoring`: rules, alerts, coverage
  warnings), **Settings** (`/settings`: profile, password, two-factor sign-in,
  account deletion).
- **Sign-in**: email and password or Google, through the backend (Supabase Auth),
  then a one-time onboarding.
- **Public pages**: shared chats (`/shared/:token`), help, guides, contact and the
  legal pages.

## Structure

```
src/
├── main.tsx          routes, auth and onboarding guards
├── App.tsx           signed-in shell: chats, projects, pages
├── lib/api.ts        every backend call, and the API types
├── auth/             session and auth context
├── context/          plan entitlements
├── components/       pages (Markets, Monitoring, Watchlists...) and chat parts
│   └── ui/           shadcn primitives
├── pages/            sign-in, onboarding, public and legal pages
├── hooks/            live quotes, alert polling and small UI hooks
└── data/             static content: help, guides, plans, pricing
```

Rename, move and delete for chats and projects update the screen straight away
and roll back, with an error banner, if the server call fails.

Anything kept in `localStorage` is namespaced by the signed-in account
(`src/lib/accountStorage.ts`). An unscoped key once leaked one account's data into
the next account's session on the same browser.

## Design tokens

Theme is driven by CSS variables in `src/index.css`; the `.light` class on
`<html>` overrides them. Three Talvrin-specific colours are used by the freshness
pills:

| Token | Meaning |
|---|---|
| `fresh` | within its freshness target (`CURRENT`) |
| `delayed` | late but within tolerance (`DELAYED`) |
| `stale` | beyond tolerance (`STALE`) |

These map to the freshness vocabulary in `PRD-001` Appendix A.

## Deployment

A merge to `main` runs `.github/workflows/deploy.yml`, which builds the app with
`npm run build` and replaces the served `dist/`.
