# app

Vue 3 + Express + Postgres in one service, ready for Beachhead. See
`AGENTS.md` for the layout and conventions.

```bash
npm install
npm run check                                   # build + smoke test, no database
DB_HOST=localhost DB_PASSWORD=… npm run build && npm start
```

Deploy: set `DB_PASSWORD` as a global env var in Beachhead and rename the
`app-postgres` volume in `docker-compose.yml` first.
