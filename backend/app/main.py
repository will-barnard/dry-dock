"""FastAPI entrypoint for the dry-dock orchestrator."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from starlette.middleware.sessions import SessionMiddleware

from app.auth import AuthRedirect, get_current_user
from app.config import get_settings
from app.db import Base, engine
from app.orchestrator.dispatcher import dispatcher
from app.orchestrator.image_jobs import image_watchdog_loop
from app.orchestrator.workbench_jobs import workbench_watchdog_loop
from app.routes import (
    auth,
    dashboard,
    darkroom as darkroom_routes,
    generate as generate_routes,
    image as image_routes,
    pilot as pilot_routes,
    projects,
    remote_machines as remote_machines_routes,
    scout as scout_routes,
    settings as settings_routes,
    streams,
    tasks,
    workbench as workbench_routes,
    workers,
    workspace as workspace_routes,
)


# Ad-hoc migrations applied on every boot. Idempotent (uses ADD COLUMN IF NOT
# EXISTS) so it's safe on fresh databases — create_all has already built the
# columns; ALTER becomes a no-op. On a database that predates a field, the
# ALTER adds it. We'll graduate this to Alembic when there are enough of them
# to warrant the ceremony.
# Regular DDL migrations — all run inside a single transaction.
_INLINE_MIGRATIONS: tuple[str, ...] = (
    "ALTER TABLE workers ADD COLUMN IF NOT EXISTS gpu_vram_gb INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE workers ADD COLUMN IF NOT EXISTS gpu_model VARCHAR(128)",
    "ALTER TABLE tasks   ADD COLUMN IF NOT EXISTS min_vram_gb INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE runs    ADD COLUMN IF NOT EXISTS worker_name VARCHAR(255)",
    "ALTER TABLE runs    ADD COLUMN IF NOT EXISTS model_used  VARCHAR(128)",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS direct_push BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS validate_commands JSON DEFAULT '[]'::json",
    # Operator web search (Phase 1)
    "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS web_search_enabled BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE conversation_messages ADD COLUMN IF NOT EXISTS tool_name VARCHAR(64)",
    "ALTER TABLE conversation_messages ADD COLUMN IF NOT EXISTS tool_payload JSON",
    # Operator tool-calling (Phase 2): 3-way web mode, backfilled from the
    # legacy boolean so existing "search on" conversations keep working.
    "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS web_mode VARCHAR(16) NOT NULL DEFAULT 'off'",
    "UPDATE conversations SET web_mode = 'search' WHERE web_search_enabled = TRUE AND web_mode = 'off'",
    "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS search_site VARCHAR(255)",
    # Scout Phase C: opt-in headless rendering for a learning job.
    "ALTER TABLE site_learning_jobs ADD COLUMN IF NOT EXISTS use_browser BOOLEAN NOT NULL DEFAULT FALSE",
    # Scout multi-blueprint: URL-pattern routing + list extraction.
    "ALTER TABLE extraction_recipes ADD COLUMN IF NOT EXISTS url_pattern VARCHAR(255)",
    "ALTER TABLE extraction_recipes ADD COLUMN IF NOT EXISTS page_type VARCHAR(32) NOT NULL DEFAULT 'listing'",
    "ALTER TABLE extraction_recipes ADD COLUMN IF NOT EXISTS result_shape VARCHAR(16) NOT NULL DEFAULT 'single'",
    "ALTER TABLE extraction_recipes ADD COLUMN IF NOT EXISTS list_item_selector VARCHAR(255)",
    "ALTER TABLE site_learning_jobs ADD COLUMN IF NOT EXISTS url_pattern VARCHAR(255)",
    "ALTER TABLE site_learning_jobs ADD COLUMN IF NOT EXISTS page_type VARCHAR(32) NOT NULL DEFAULT 'listing'",
    "ALTER TABLE site_learning_jobs ADD COLUMN IF NOT EXISTS result_shape VARCHAR(16) NOT NULL DEFAULT 'single'",
    # Pilot (was Operator): two-mode late binding. `mode` is the only routing
    # decision stored on a conversation; pool/model are resolved from
    # app_settings per turn. Existing rows land on "deep" — the mode that
    # keeps tools — regardless of the pool they were originally pinned to.
    "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS mode VARCHAR(16) NOT NULL DEFAULT 'deep'",
    # web_mode collapses from a 3-way mechanism to a 2-way intent. The
    # mechanism is now derived per turn from the conversation's mode.
    "UPDATE conversations SET web_mode = 'on' WHERE web_mode IN ('search', 'tools')",
    # Which model actually answered a turn, for diagnosis now that the
    # composer no longer shows one.
    "ALTER TABLE conversation_messages ADD COLUMN IF NOT EXISTS model_used VARCHAR(128)",
    # Temp accounts (12-hour token login)
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_temp BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS temp_token VARCHAR(64)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS token_expires_at TIMESTAMP WITH TIME ZONE",
    # Workspace projects (docs/specs/workspace-projects.md): projects with no
    # GitHub remote, published to brew-bucket instead.
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS source VARCHAR(16) NOT NULL DEFAULT 'github'",
    "ALTER TABLE projects ALTER COLUMN github_owner DROP NOT NULL",
    "ALTER TABLE projects ALTER COLUMN github_repo DROP NOT NULL",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS origin JSON DEFAULT '{}'::json",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS protected_paths JSON DEFAULT '[]'::json",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS releases JSON DEFAULT '[]'::json",
)

# ALTER TYPE … ADD VALUE cannot run inside a transaction block in PostgreSQL.
# Run these separately using an autocommit connection BEFORE create_all so that
# newly-added enum values are available when SQLAlchemy inspects the schema.
# SQLAlchemy stores enum members by NAME (uppercase), so these must match.
_ENUM_MIGRATIONS: tuple[str, ...] = (
    "ALTER TYPE task_kind ADD VALUE IF NOT EXISTS 'VALIDATE'",
    "ALTER TYPE workbench_job_kind ADD VALUE IF NOT EXISTS 'COVER_LETTER'",
    "ALTER TYPE message_role ADD VALUE IF NOT EXISTS 'TOOL'",
    "ALTER TYPE workbench_job_kind ADD VALUE IF NOT EXISTS 'TAG_BULLETS'",
)


def _configure_logging() -> None:
    level = getattr(logging, get_settings().log_level.upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(message)s")
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(level),
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
    )


_configure_logging()
log = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Run ALTER TYPE … ADD VALUE statements with AUTOCOMMIT — PostgreSQL
    #    forbids these inside a transaction block.
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        for stmt in _ENUM_MIGRATIONS:
            try:
                await conn.execute(text(stmt))
            except ProgrammingError as exc:
                # A fresh database has no enum types yet — create_all below
                # makes them with every value, so there's nothing to add.
                if "does not exist" not in str(exc):
                    raise

    # 2. Create tables (idempotent) and run regular column migrations inside a
    #    single transaction.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for stmt in _INLINE_MIGRATIONS:
            await conn.execute(text(stmt))

    # Seed the Scout starter site profiles (idempotent).
    from app.orchestrator.scout import seed_reverb_profile
    await seed_reverb_profile()

    await dispatcher.start()
    # Workbench watchdog — periodic sweep that moves stale RUNNING/PENDING
    # Workbench jobs (mid-job worker death, orchestrator restart, etc.) to
    # ERROR so the UI surfaces them instead of pinning forever.
    workbench_watchdog_stop = asyncio.Event()
    workbench_watchdog_task = asyncio.create_task(
        workbench_watchdog_loop(workbench_watchdog_stop), name="workbench_watchdog"
    )
    # Darkroom watchdog — same job for image renders. Without it, an
    # orchestrator restart mid-render leaves a row spinning forever: the driver
    # task died with the process but the row never found out. It also runs the
    # image retention sweep.
    image_watchdog_stop = asyncio.Event()
    image_watchdog_task = asyncio.create_task(
        image_watchdog_loop(image_watchdog_stop), name="image_watchdog"
    )
    log.info("orchestrator.started")
    try:
        yield
    finally:
        await dispatcher.stop()
        workbench_watchdog_stop.set()
        try:
            await asyncio.wait_for(workbench_watchdog_task, timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            pass
        image_watchdog_stop.set()
        try:
            await asyncio.wait_for(image_watchdog_task, timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            pass
        await engine.dispose()
        log.info("orchestrator.stopped")


settings = get_settings()
app = FastAPI(title="dry-dock orchestrator", version="0.1.0", lifespan=lifespan)

# Session cookie middleware. Must be added before any router that calls
# request.session. `https_only=True` requires the request to arrive over HTTPS
# at the proxy boundary — Beachhead's nginx-proxy terminates TLS so that's the
# common case.
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    session_cookie="drydock_session",
    https_only=settings.session_https_only,
    same_site="lax",
    max_age=60 * 60 * 24 * 30,  # 30 days
)


# Redirect-based auth: routes that depend on get_current_user raise
# AuthRedirect for unauthenticated visitors. Convert to a 303.
@app.exception_handler(AuthRedirect)
async def _auth_redirect_handler(request: Request, exc: AuthRedirect) -> RedirectResponse:
    return RedirectResponse(exc.location, status_code=303)


# ── Public endpoints (no auth required) ─────────────────────────────


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


app.include_router(auth.router)  # /setup, /login, /logout

# Worker WebSocket auths with a shared secret, NOT the user session. Keep it
# outside the session-gated set.
app.include_router(workers.router)  # /ws/worker

# Public generate API authenticates with DRYDOCK_API_KEY (header), NOT the
# operator session cookie. Kept outside the session-gated set so external
# server-to-server callers (seedbook, etc.) can reach it. See DRYDOCK-API.md.
app.include_router(generate_routes.router)  # /api/v1/generate

# Darkroom's public image API — same deal, same key. Submit/poll rather than
# blocking, because a sleeping GPU box has a 60-170s cold path. See IMAGE-API.md.
app.include_router(image_routes.router)  # /api/v1/image

# Workspace-project bundles for workers. Authenticated by WORKER_SHARED_SECRET
# (X-Worker-Secret header) — the fleet's credential, like /ws/worker.
app.include_router(workspace_routes.worker_router)  # /api/worker/projects/{id}/bundle


# ── Authed endpoints ────────────────────────────────────────────────
# `dependencies=[Depends(get_current_user)]` applies the auth gate to every
# route in the included router. FastAPI caches dependency results per request,
# so route handlers can declare the user explicitly without an extra DB hit.

_auth = [Depends(get_current_user)]

# JSON API
app.include_router(projects.router, dependencies=_auth)
app.include_router(tasks.router, dependencies=_auth)
app.include_router(workers.http_router, dependencies=_auth)
app.include_router(streams.router, dependencies=_auth)
app.include_router(settings_routes.api_router, dependencies=_auth)
app.include_router(remote_machines_routes.api_router, dependencies=_auth)

# HTMX server-rendered views. Workspace routes first: /projects/import/* must
# win over dashboard's /projects/{project_id}/* patterns.
app.include_router(workspace_routes.router, dependencies=_auth)
app.include_router(dashboard.router, dependencies=_auth)
app.include_router(settings_routes.router, dependencies=_auth)
app.include_router(remote_machines_routes.router, dependencies=_auth)
app.include_router(pilot_routes.router, dependencies=_auth)
app.include_router(workbench_routes.router, dependencies=_auth)
app.include_router(scout_routes.router, dependencies=_auth)
app.include_router(darkroom_routes.router, dependencies=_auth)
