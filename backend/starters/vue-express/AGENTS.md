# Working in this repo

Conventions for anyone changing this app, human or model.

## Stack

One Node service: Express serves a JSON API under `/api` and the built Vue 3
app for everything else. Postgres for data. Plain JavaScript (ES modules, no
TypeScript), Vue 3 `<script setup>`, vue-router in history mode, no state
library until one is needed. Beachhead-ready (`docker-compose.yml`,
`beachhead.json`).

## Layout

| Path | What |
|---|---|
| `client/` | the Vue app (Vite root). `views/` one file per route, `router.js`, `api.js` (all fetches go through it), `styles.css` (CSS custom properties) |
| `server/index.js` | Express app: `/healthz`, `/api`, static `dist/`, history fallback |
| `server/api.js` | API routes. Add a router per feature as it grows (`server/routes/<feature>.js`) and mount it here |
| `server/db.js` | Postgres pool + migrations |
| `server/migrations/NNN_name.sql` | schema changes — **add a new numbered file; never edit an applied one** |
| `scripts/check.js` | `npm run check` |

## Rules

- Schema changes are a new `server/migrations/00N_*.sql`. They run on boot,
  tracked in `schema_migrations`.
- SQL is always parameterised (`$1`), never string-built.
- Validate request bodies in the route; answer 422 with `{ error }` for bad
  input. Pass unexpected errors to `next(err)`.
- `/healthz` never touches the database.
- Cross-service calls use Compose service names, never `localhost`.
- No `ports:` in `docker-compose.yml`, no `container_name:`, every named volume
  has a fixed `name:` — Beachhead's rules.
- Add auth when the app needs it the usual way: a signed HttpOnly session
  cookie, the first account created becomes admin, invite-only after that.

## Checking your work

```bash
npm install
npm run check      # build, boot without a database, request the app — must pass
npm run dev        # Vite on :5173, proxies /api to :3000
npm run dev:server # API on :3000 (needs Postgres: DB_HOST, DB_PASSWORD, …)
```
