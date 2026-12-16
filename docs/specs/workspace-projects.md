# Workspace projects — Engineer without GitHub

Status: scoped Oct 2026, nothing built. Spans dry-dock, site-press, proof and
brew-bucket. Sequenced linearly with the open work in `ENGINEER-REBUILD.md`
(its phases 2–4), because the plumbing here and the quality work there have to
land in a particular order to be useful.

---

## 00 · What this is

The Engineer today assumes a GitHub repo: workers clone from GitHub, the
orchestrator pushes `agent/<task-id>` and opens a draft PR, and the merge gate is
a PR review. That's the right shape for code that already lives on GitHub. It's
the wrong shape for getting something to a v1: every experiment becomes a public
repo, and review happens in a GitHub tab instead of a running app.

A **workspace project** is an Engineer project with no remote:

```
site-press ─► brew-bucket  artifacts/site-press/<slug>/<date>-<job>/site.tar.gz + manifest.json
                 │
                 ▼  New project → from site-press build / tarball / starter
dry-dock: local git repo in the dry-dock-repos volume (internal plumbing, no remote)
                 │
  task → worker clones a git bundle served by dry-dock → patch
       → orchestrator applies on agent/<task> → validator
       → candidate ─► brew-bucket  scratch/dry-dock/<slug>/candidates/<task8>.tar.gz
                 │
            proof pulls the candidate, you test the running app
                 │
  approve (MERGE gate) → main advances
       → version   ─► brew-bucket  artifacts/dry-dock/<slug>/v<n>.tar.gz
       → history   ─► brew-bucket  artifacts/dry-dock/<slug>/repo.bundle
                 │
  worth keeping → download v<n>.tar.gz (no .git), init + commit + push yourself
```

Principles:

- **Git stays, GitHub goes.** Patches, branches and `git apply` are how every
  runner already works; keeping git internal means no runner changes beyond
  where the clone comes from.
- **proof replaces the PR.** The MERGE gate is where you test a candidate. dry-dock
  still never "merges" anything you haven't approved.
- **Your first public commit is yours.** Exported tarballs have no `.git`, same as
  site-press output. `repo.bundle` exists if you ever want the history.
- **GitHub projects keep working unchanged.** `source` is per project.

### Decisions recorded

| Decision | Chosen | Not chosen, and why |
|---|---|---|
| Where live work lives | dry-dock's `dry-dock-repos` volume (already fixed-name, already holds clones) | brew-bucket git transport — still 501, needs a git-capable node, and nothing here needs it |
| How workers get code | `git bundle` streamed from the orchestrator, auth by worker secret | git smart-HTTP (`git http-backend`) — more moving parts for no gain at this repo size |
| What proof reads | brew-bucket (one key, one integration for site-press builds *and* dry-dock output) | dry-dock API — a second integration, and unavailable mid-redeploy |
| Candidate storage | new `scratch` bucket, ~30-day retention | `artifacts` — keeps forever, candidates would pile up |
| Who commits to GitHub | you, from an exported tarball | dry-dock creating repos/pushing — the thing being avoided |

---

## 01 · Phases at a glance

| # | Phase | Repos | Size | Unlocks |
|---|---|---|---|---|
| 0 | Fleet audit + baseline | dry-dock (settings, workers) | ½ day | trust in everything after |
| 1 | Contracts | site-press, brew-bucket (config) | ½ day | the files dry-dock and proof read |
| 2 | Workspace projects (orchestrator) | dry-dock backend | ~4 days | import, publish, versions |
| 3 | Worker update (one rollout) | dry-dock worker | ~1 day + walking to machines | workers can work on workspace projects |
| 4 | proof pulls from the bucket | proof | ~1 day | **Milestone A: the loop runs end to end** |
| 5 | Engineer loop (rebuild Phase 2) | dry-dock worker | ~1 week | output worth testing |
| 6 | Verification + gate move (rebuild Phase 3) | dry-dock, renderer | ~3 days | only green work becomes a candidate |
| 7 | The other roles (rebuild Phase 4) | dry-dock worker + backend | ~3 days | planner/tester/retry that pull their weight |
| 8 | site-press follow-up plans | dry-dock backend | ~1½ days | **Milestone B: import a rebuild, get a reviewed plan** |
| 9 | Graduation to GitHub | dry-dock backend | ~1 day | a clean exit when something's worth keeping |

Roughly 4–5 weeks of evenings-and-weekends work in total. Milestone A comes
after ~1½ weeks and is usable on its own with today's coder.

---

## Phase 0 — Fleet audit and baseline (½ day)

`ENGINEER-REBUILD.md` marks its Phase 0 shipped. Confirm the parts that are
*state*, not code, are still true — several of them fail silently and would
make Phase 2's validator gate vacuous.

- [ ] `app_settings` rows `role_model.%` — no stale pins filtering out the
      Windows box (F1). The settings page can't show you this; query the table.
- [ ] A `validator` worker is actually online (`GET /api/workers`, `pool=validator`)
      and `validator` is in `KNOWN_ROLES` (F2).
- [ ] `worker_priority.*` set deliberately for reviewer/tester (Windows first,
      MacBook as failover).
- [ ] The five Ollama host vars on the MacBook (`ollama-host-setup.sh`).
- [ ] Run `worker/evals/run_evals.py --runner coder` on current `main` and keep the
      `results.jsonl` line. Phase 5 is measured against it.

Done when: every pool the Engineer uses has a live, capable worker, and there's
a recorded baseline.

---

## Phase 1 — Contracts (½ day)

Small changes outside dry-dock that every later phase reads.

### site-press

- [ ] **`template/AGENTS.md`** — the conventions the coder needs, versioned with
      core: `core/` is vendored (never edit; upgrade by re-copying), site work goes
      in `site/`, a block is `index.vue` + `schema.js`, custom blocks are `x-*` in
      `site/blocks/`, content lives in `site/seed.json` not code, design tokens in
      `site/theme.css`, Vue 3 `<script setup>`. Generic enough that dry-dock reads
      any repo's `AGENTS.md` the same way (Phase 2).
- [ ] **`npm run check`** in the template — `core/server/bin/check.js`: build, boot
      with `SITE_PREVIEW_SEED=1` on a free port, GET every seed page + `/sitemap.xml`,
      fail on non-200, empty block render, or anything the server logged at error.
      No database, no Chromium, so it runs in a worker container as-is (Node 22 is
      already in the image). This is tier-4 smoke for this project type. Lift the
      logic from proof's `server/checks/crawl.js` so the two agree.
- [ ] **`manifest.json`** uploaded next to `site.tar.gz` in `packageJob` — slug,
      source URL, platform, core version, job id, `scores` summary, the `decisions`
      list, and the placeholder sections with page path and block index. All of it
      is already in the job summary; it just never reaches the bucket.
- [ ] Optional: JobDetail gets an "Open in Engineer" link →
      `https://<dry-dock>/engineer/new?bucket_key=<key>`. A plain link, no shared auth.

### brew-bucket (console only — no code changes)

- [ ] Create bucket **`scratch`**, retention ~30 days.
- [ ] Mint keys:
  - `dry-dock` — read + write on `artifacts` and `scratch`
  - `dry-dock-backups` — write only, `backups`
  - `proof` — **read only**, `artifacts` and `scratch`

Done when: a fresh site-press job produces `site.tar.gz`, `report.tar.gz` and
`manifest.json` in the bucket, and the generated repo passes `npm run check`.

---

## Phase 2 — Workspace projects in the orchestrator (~4 days)

All additive. Ship it before Phase 3 — with no capable worker yet, nothing
routes to it (see the warning in Phase 3).

### 2.1 Schema (`models.py`, `_INLINE_MIGRATIONS`)

- `projects.source` — `VARCHAR(16) NOT NULL DEFAULT 'github'` (a string, not a PG
  enum, so no `_ENUM_MIGRATIONS` entry).
- `projects.github_owner`, `github_repo` — `DROP NOT NULL`.
- `projects.origin` — JSON: `{kind: site-press|tarball|starter, bucket_key, job_id, core_version}`.
- `projects.protected_paths` — JSON list, default `[]`; site-press imports get `["core/"]`.
- `projects.version` — int, default 0; bumped on each approval.

### 2.2 Split `git_service.py` along the seam it already has

- `ensure_clone(project)` → for workspace projects, `ensure_local_repo(project)`:
  the repo already lives at `_repo_dir(project)`; never touch a network.
- `apply_patch_and_push` → `apply_patch(project, task, patch)` (unchanged logic:
  branch `agent/<task-id>`, commit) + `publish(project, task, branch)` with two
  strategies: **github** = push + `open_pull_request` (today's behaviour),
  **workspace** = nothing at apply time (publication happens in 2.7).
- `apply_patch` rejects any hunk touching `protected_paths` before committing, and
  fails the task with a message the retry prompt can use ("`core/` is vendored —
  put this change in `site/`").

### 2.3 brew-bucket client — `app/brew_bucket.py`

Port the drop-in Python client to `httpx` (async, already a dependency; the
upstream `requests` client blocks the event loop). Stream both directions — never
read a tarball into memory. Env vars, global in Beachhead: `BREW_BUCKET_URL`,
`BREW_BUCKET_KEY`. Treat 503 as transient (NAS asleep) with backoff; 507 as final.
A publish that can't reach the bucket leaves the candidate in `publish_pending`
and retries — it never fails the task.

### 2.4 Import — `orchestrator/workspace_import.py`

Sources: a bucket key, an uploaded tarball, or a starter.

1. Stream to a temp file; extract into a fresh temp dir with **no symlinks, no
   absolute paths, no `..`**, and a size cap. The tarball is yours but its content
   came from scraped sites.
2. Strip the single top-level directory (`<slug>/`).
3. If `site-press.json` exists: `protected_paths=["core/"]`,
   `validate_commands=["npm install", "npm run check"]`, `origin` from the file +
   manifest.
4. `git init -b main`, commit as `dry-dock <noreply@dry-dock>` with message
   `import: <origin>` — internal history only, never published as-is.
5. Create the `Project` with `source='workspace'`, gates on.

**Starters**: a `starters/vue-express/` directory in this repo — a minimal
Beachhead-ready Vue 3 + Express + Postgres skeleton with an `AGENTS.md` and a
`check` script. Greenfield-from-nothing is where local models and the validator
both fail (rebuild Phase 3's "not yet applicable" problem); a starter sidesteps
that until Phase 6 fixes it properly.

### 2.5 Bundle endpoint for workers

`GET /api/worker/projects/{id}/bundle?ref=<branch>` — mounted outside the session
gate, authenticated by `WORKER_SHARED_SECRET` in a header (same domain as
`/ws/worker`, not the personal API key). Body: `git bundle create - <ref>`,
streamed. Cache by ref SHA on the repos volume — a site with `seed-media/` can
make every clone tens of MB.

### 2.6 Conventions into every task

At claim time, read `AGENTS.md` from the project's local repo (workspace) or the
cached clone (github) and send it as `project["conventions"]` in `claim_grant`.
`project` is a free-form dict, so **no `protocol.py` change**. This is finding 10
fixed for every repo, not just site-press ones. Read it per task, not once at
import, so edits to `AGENTS.md` take effect.

### 2.7 Candidates and versions

- **Auto-chain validation.** For workspace projects with `validate_commands`, a
  successful code/refactor task always enqueues a validate child on its branch
  (today only planner-generated plans include one; a standalone task would skip it).
- **Candidate** = validator passed → `git archive agent/<task>` →
  `scratch/dry-dock/<slug>/candidates/<task8>.tar.gz`, key stored on
  `task.payload.candidate_key`. No validate commands → publish right after apply,
  marked *unvalidated* in the UI.
- **Approve (MERGE gate)** in workspace mode = merge `agent/<task>` into `main`
  locally, `version += 1`, then publish `artifacts/dry-dock/<slug>/v<n>.tar.gz` and
  overwrite `artifacts/dry-dock/<slug>/repo.bundle` (bucket versioning keeps the
  old ones). Reject = delete the branch; the candidate expires on its own.

### 2.8 Backups (the repos volume is now state)

Add a small `backup` service to `docker-compose.yml` (postgres image + curl, no
`container_name`, `networks: [internal]`): nightly `pg_dump | gzip` to
`backups/dry-dock/db-<date>.sql.gz`, plus a bundle of every workspace project's
`main` to `backups/dry-dock/repos/<slug>-<date>.bundle`. The bucket's 90-day
retention handles cleanup; content addressing makes an unchanged bundle free.
Uses `dry-dock-backups` key as a targeted env var on that service only.

### 2.9 UI

- **New project** gains tabs: *From site-press build* (lists `artifacts/site-press/`,
  newest first, shows the manifest's scores and decisions), *From tarball*,
  *From starter*, *GitHub repo* (today's form).
- **Task page** (workspace): candidate status, the `proof pull` line to copy,
  approve/reject. No PR link.
- **Project page**: versions list with download links; "unvalidated" badge where
  it applies.

Done when: a site-press build imports as a project with presets filled, and a
code task's patch lands on `agent/<task>` with no network call to GitHub.

---

## Phase 3 — Worker update, one rollout (~1 day)

Worker changes cost a walk to every machine, so batch everything workers need
from this whole plan into one rollout.

- [ ] **`GitWorkspace`** takes the project dict. `clone_source == "workspace"` →
      download the bundle with the worker secret, `git clone <file> -b <branch>`
      (no `--depth`; it's ignored for bundles). Scrub the secret from errors as the
      token already is.
- [ ] **Capability** `"workspace"` added to `capabilities()`; router's
      `_worker_compatible` requires it for workspace projects. Additive — old
      workers default without it and keep serving GitHub projects.
- [ ] **`BaseRunner`** puts `project["conventions"]` after the project system
      prompt, inside the stable prefix (cache-friendly, per rebuild §04).
- [ ] **Reviewer reviews the real diff** (finding 05): clone the branch, `git diff
      <base>...<branch>` itself, delete the `payload["diff"]` read. It's tiny and
      it's in the same files you're already redeploying — today every review runs
      against an empty string and returns success.

**Rollout warning.** The dispatcher takes one task per pool per tick and gives up
on the pool if that task is unroutable — so one workspace task with no
`workspace`-capable worker parks *every* task in that pool, silently. Either
upgrade every worker in `coder`, `validator`, `reviewer`, `planner` before the
first import, or (better, and worth doing anyway) change `_dispatch_one_for_pool`
to skip an unroutable task, try the next, and log the miss.

Rollout order: MacBook (all five, `workers.sh rebuild`), Mac mini, Windows.

Done when: the first end-to-end task on an imported site produces a candidate in
`scratch`.

---

## Phase 4 — proof pulls from the bucket (~1 day)

- [ ] **Settings**: bucket URL + the read-only `proof` key, stored in
      `~/.proof/config.json`. Never passed to sites — consistent with proof's env
      isolation, which exists precisely so a stray `BREW_BUCKET_*` can't leak in.
- [ ] **Sources panel** in the dashboard: site-press builds (site + report),
      dry-dock candidates, dry-dock versions. Pull streams to a temp file and hands
      it to the existing importer.
- [ ] **CLI**: `proof pull <slug>` (latest version), `proof pull <slug> --candidate
      <task8>`, `proof pull <slug> --v 3`.
- [ ] Each pulled candidate shows a link back to its dry-dock task page, where the
      approve button is.

One slug per project: pulling a candidate replaces the previous one and gives a
clean first boot, which is what you want for testing.

### Milestone A

Import a site-press build → ask for a change → pull the candidate into proof →
approve → download `v2`. Works with today's one-shot coder. Use it on real
client work from here; it tells you which of Phases 5–7 hurts most.

---

## Phase 5 — The engineer loop (rebuild Phase 2, ~1 week)

Unchanged from `ENGINEER-REBUILD.md` §02 and §06, with three additions:

- **site-press fixtures in the eval harness.** A pinned site-press output as a
  second seed repo next to `fixtures/seed-repo`, and tasks shaped like the real
  work: build an `x-*` block for a placeholder section from its HTML excerpt; add a
  layout variant to a library block; add a field to a block schema end to end;
  restyle via `theme.css` tokens. Assert with `npm run check` plus targeted file
  checks. This is the first fixture set with a real smoke test behind it.
- **Worker cancellation that actually aborts** (ROADMAP Phase 1). A loop runs up to
  ~15 minutes; a cancel that only logs is no longer acceptable. Wire the `cancel`
  message to a cancellation event the loop checks each step.
- **`WORKER_POOL` → a list** (rebuild §05 target shape). One process on the
  MacBook holding one warm model for engineer + planner + refactorer, instead of
  five containers sharing one Ollama. Additive on `RegisterMsg` (`pools`, default
  `[pool]`).

Since this is another worker rollout, batch it with Phase 6's worker side if the
timing allows.

Done when: `--runner engineer` beats the Phase 0 baseline on the harness, and
`code` tasks route to it.

---

## Phase 6 — Verification and the gate move (rebuild Phase 3, ~3 days)

As in the rebuild doc: tier-0 parsers in `write_file`, `run_check` backed by
`Project.check_commands` (name → command), **pass / fail / skipped** with a
precondition per check, `renderer` gains `POST /smoke` for projects without their
own check script, and the engineer emits a patch only when green.

What changes for workspace projects: the candidate condition moves from
"validator task passed" (Phase 2) to "result carries a passing validation." The
separate validator task becomes a confirmation on a different machine rather than
the gate — keep it, it's cheap insurance against works-on-my-container. Site-press
projects map `run_check("smoke")` to `npm run check`.

---

## Phase 7 — The other roles (rebuild Phase 4, ~3 days)

- **Reviewer**: `[blocker]` findings fail the task (the diff fix already shipped in
  Phase 3).
- **Planner**: `read_file` + `grep`; `materialize_plan` rejects code tasks naming
  more than 3 paths or paths that don't exist.
- **Tester**: runs the suite it writes, via `run_check`.
- **Retry**: structured `previous_attempt` (diff + failure) instead of appending
  stderr to the prompt string. This supersedes ROADMAP Phase 1's "retry hardening";
  add the `scheduled_at` backoff here if it's still wanted.

---

## Phase 8 — site-press follow-up plans (~1½ days)

Import gets a checkbox: *propose follow-up tasks*. It builds a plan artifact from
`manifest.json` and sends it through the existing PLAN gate, so you approve,
edit or drop items before anything runs, and `materialize_plan` is unchanged.

| Manifest item | Proposed task |
|---|---|
| placeholder section | engineer: build `x-<name>` for page/section N from its HTML excerpt; swap it into `seed.json` |
| broken internal links | engineer: add redirects in `seed.json` |
| hotlinked images | engineer: download into `site/seed-media/`, rewrite refs |
| uncaptured pages | not a task — listed in the plan notes (re-run site-press with a higher `maxPages`) |
| collections / forms decisions | not a task — core features site-press hasn't built |

This waits for Phases 5–7 because these are new-file tasks — exactly what the
one-shot SEARCH/REPLACE coder handles worst (finding 08).

### Milestone B

Rebuild a client site → import it with follow-ups → approve the plan → test each
candidate in proof → approve → hand the client `v<n>`.

---

## Phase 9 — Graduation to GitHub (~1 day)

When a workspace project is worth keeping:

1. Download `v<n>.tar.gz`, `git init`, commit, push to a repo you create. (Or
   `git clone repo.bundle` if you want the internal history.)
2. Optional **"Attach GitHub repo"** on the project page: fill `github_owner/repo`,
   flip `source` to `github`. dry-dock re-clones from GitHub and further Engineer
   work comes back as PRs; the local repo is archived to `backups/` and removed.
3. Beachhead deploys from that repo as usual.

---

## 02 · Gotchas to keep in view

- **The repos volume is now state.** Losing it loses unapproved work; approved work
  survives in `repo.bundle`, and Phase 2.8's nightly bundles cover the rest.
- **MacBook contention.** site-press's AI calls and the Engineer both sit on the
  MacBook's single Ollama. Running a site-press job and an Engineer plan together
  slows both; the loop in Phase 5 makes it worse (10–30 calls per task).
- **Bundle size.** `seed-media/` rides in every bundle. The ref-SHA cache in 2.5
  keeps it to one build per commit; if bundles get large, move seed media to
  `uploads/<slug>/` (the template already supports a brew-bucket media driver).
- **NAS asleep ≠ broken.** Every bucket call from dry-dock and proof treats 503 as
  retry-later. A publish that can't reach the NAS defers, it doesn't fail a task.
- **Binaries never go in Postgres.** Candidates and versions are bucket objects;
  the DB stores keys. Same rule as Darkroom.
- **Scratch retention vs. slow review.** A candidate you haven't tested in 30 days
  is gone; re-running validation on `agent/<task>` republishes it (add a
  "republish" button rather than raising retention).
- **Deploying still needs GitHub.** Beachhead apps deploy from a GitHub webhook.
  Teaching Beachhead to deploy from a bucket tarball would remove that, but it's a
  Beachhead project, not part of this one.

## 03 · Not on this path

Independent ROADMAP items that can slot in anywhere without affecting the
sequence above: password reset, CSRF tokens, multiple users, metrics, token
ledger, MLX/vLLM backends, cloud fallback for the planner (the rebuild doc's open
question — Milestone B is a good moment to decide it, since a bad plan there
wastes a whole site's worth of tasks), and Darkroom's follow-ons. brew-bucket git
transport is not needed by any of this.
