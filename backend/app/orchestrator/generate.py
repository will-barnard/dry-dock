"""Synchronous one-shot generation for external API callers.

This is the request/response cousin of Pilot chat. Where chat streams
deltas back to a browser over SSE, `generate` is a blocking call: an external
app (e.g. seedbook) POSTs a prompt, we dispatch a single non-streaming
inference to a live worker, wait for the worker's reply, and hand the finished
text straight back in the HTTP response.

Mechanics reuse the existing Workbench message pair (`workbench_request` /
`workbench_result`) with a dedicated `kind="generate"`. The worker's
`run_workbench_job` is kind-agnostic — it just runs `provider.chat(model,
messages)` and returns the content — so **no worker change is required**. The
only new machinery here is correlation: we key an asyncio.Future by the job id
and resolve it when the matching `workbench_result` lands on the WS handler.

Two ways to wait for the answer:

  run_generate()     blocking -- the HTTP request holds the connection until
                     the worker answers. Fine for quick calls, but every proxy
                     between the caller and here has its own read timeout
                     (nginx's default is 60s), and a cold big model -- a
                     20 GB load, then a reasoning model thinking -- blows past
                     it. The caller then gives up while the worker keeps going.
  submit_generate()  submit / poll, the same shape as the Darkroom image API:
                     returns a job id at once, a background task waits on the
                     worker, and get_generate_job() reports it. Nothing holds
                     a connection open, so no proxy timeout applies.

Async jobs live in memory only, kept for ASYNC_RETENTION_SECONDS after they
finish. A restart forgets them (the poll then 404s and the caller resubmits),
which is the right trade for one-off inference: there's nothing to resume.

Single-replica assumption (same as chat): the worker's WS connection and the
code awaiting the Future live in the same process. If we ever run multiple
orchestrator replicas we'll need a shared result bus; until then this is
correct and simple.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass

import structlog

from app.orchestrator.protocol import WorkbenchRequestMsg
from app.orchestrator.registry import LiveWorker, registry

log = structlog.get_logger()

# The Workbench `kind` we tag generate jobs with. Kept distinct from the
# resume/workbench kinds so the WS result dispatcher can route it here instead
# of into the Workbench DB handlers.
GENERATE_KIND = "generate"

# Pools tried in order when a caller doesn't pin one. `researcher` is the
# natural home for free-form text generation; the rest are fallbacks so a
# single-pool fleet still answers.
DEFAULT_POOLS: tuple[str, ...] = ("researcher", "planner", "docs", "coder", "reviewer")


@dataclass
class _Pending:
    future: asyncio.Future[str]
    worker_name: str


# job_id -> pending future. Resolved by resolve_generate() from the WS handler,
# or rejected on worker disconnect / timeout.
_pending: dict[uuid.UUID, _Pending] = {}


class GenerateError(Exception):
    """Raised for any failure the route should translate into an HTTP error.

    `status` is the HTTP status code the route should return.
    """

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


async def _pick_worker(pool: str | None) -> LiveWorker:
    """Choose a live worker. If `pool` is given, only that pool is considered;
    otherwise walk DEFAULT_POOLS. Prefer a fully idle worker but fall back to a
    busy one (Ollama serializes inference, so a busy worker still answers)."""
    pools = (pool,) if pool else DEFAULT_POOLS
    for p in pools:
        workers = await registry.by_pool(p)
        if not workers:
            continue
        idle = [w for w in workers if w.current_task_id is None]
        return (idle or workers)[0]
    where = f"pool '{pool}'" if pool else "any pool"
    raise GenerateError(f"No worker is online in {where}.", status=503)


async def _dispatch(
    messages: list[dict[str, str]], pool: str | None, model: str | None
) -> tuple[uuid.UUID, LiveWorker, asyncio.Future[str], float]:
    """Pick a worker and send it the job. Returns (job_id, worker, future,
    started). Raises GenerateError (503 no worker, 502 send failed)."""
    worker = await _pick_worker(pool)
    job_id = uuid.uuid4()
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()
    _pending[job_id] = _Pending(future=future, worker_name=worker.name)
    worker.current_workbench_jobs.add(job_id)

    msg = WorkbenchRequestMsg(
        job_id=job_id, kind=GENERATE_KIND, model=model, messages=messages
    )
    started = time.monotonic()
    try:
        await worker.send(msg.model_dump(mode="json"))
    except Exception as exc:  # send failed — socket likely dead
        _pending.pop(job_id, None)
        worker.current_workbench_jobs.discard(job_id)
        raise GenerateError(f"Failed to reach worker {worker.name}: {exc}") from exc

    log.info("generate.dispatched", job=str(job_id), worker=worker.name, pool=worker.pool)
    return job_id, worker, future, started


def _release(job_id: uuid.UUID, worker: LiveWorker) -> None:
    _pending.pop(job_id, None)
    worker.current_workbench_jobs.discard(job_id)


async def run_generate(
    messages: list[dict[str, str]],
    *,
    pool: str | None = None,
    model: str | None = None,
    timeout: float = 120.0,
) -> dict:
    """Dispatch one blocking inference to a worker and return its output.

    Returns a dict: {content, model, worker, pool, elapsed_ms}. Raises
    GenerateError on any failure (no worker, send failure, worker error,
    timeout) with an appropriate HTTP status attached.
    """
    job_id, worker, future, started = await _dispatch(messages, pool, model)
    try:
        content = await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise GenerateError(
            f"Generation timed out after {timeout:.0f}s on worker {worker.name}.",
            status=504,
        ) from exc
    finally:
        _release(job_id, worker)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.info("generate.done", job=str(job_id), worker=worker.name, elapsed_ms=elapsed_ms)
    return {
        "content": content,
        "model": model,
        "worker": worker.name,
        "pool": worker.pool,
        "elapsed_ms": elapsed_ms,
    }


# ── async jobs: submit / poll ──────────────────────────────────────

ASYNC_RETENTION_SECONDS = 30 * 60

RUNNING = "running"
DONE = "done"
ERROR = "error"


@dataclass
class GenerateJob:
    id: uuid.UUID
    worker: str
    pool: str
    model: str | None
    mode: str | None
    started: float                    # monotonic
    status: str = RUNNING
    content: str | None = None
    error: str | None = None
    # The HTTP status the blocking API would have returned for this failure
    # (504 timed out, 503 worker went away, 502 worker error), so a caller
    # can branch the same way on both shapes.
    error_status: int | None = None
    elapsed_ms: int | None = None
    finished: float | None = None     # monotonic

    def to_dict(self) -> dict:
        running_ms = int((time.monotonic() - self.started) * 1000)
        return {
            "job_id": str(self.id),
            "status": self.status,
            "content": self.content,
            "error": self.error,
            "error_status": self.error_status,
            "model": self.model,
            "mode": self.mode,
            "worker": self.worker,
            "pool": self.pool,
            "elapsed_ms": self.elapsed_ms if self.elapsed_ms is not None else running_ms,
        }


_jobs: dict[uuid.UUID, GenerateJob] = {}
# Strong refs: asyncio only keeps weak references to tasks.
_watchers: set[asyncio.Task] = set()


def _prune() -> None:
    cutoff = time.monotonic() - ASYNC_RETENTION_SECONDS
    for job_id in [j.id for j in _jobs.values() if j.finished is not None and j.finished < cutoff]:
        _jobs.pop(job_id, None)


async def _watch(job: GenerateJob, worker: LiveWorker, future: asyncio.Future[str], timeout: float) -> None:
    try:
        job.content = await asyncio.wait_for(future, timeout=timeout)
        job.status = DONE
    except asyncio.TimeoutError:
        job.status, job.error_status = ERROR, 504
        job.error = f"Generation timed out after {timeout:.0f}s on worker {worker.name}."
    except GenerateError as exc:
        job.status, job.error_status, job.error = ERROR, exc.status, str(exc)
    except Exception as exc:  # never leave a job "running" forever
        log.exception("generate.async_watch_failed", job=str(job.id))
        job.status, job.error_status, job.error = ERROR, 502, str(exc) or "Generation failed."
    finally:
        _release(job.id, worker)
        job.finished = time.monotonic()
        job.elapsed_ms = int((job.finished - job.started) * 1000)
        log.info("generate.async_finished", job=str(job.id), worker=worker.name,
                 status=job.status, elapsed_ms=job.elapsed_ms)


async def submit_generate(
    messages: list[dict[str, str]],
    *,
    pool: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    timeout: float = 900.0,
) -> GenerateJob:
    """Dispatch one inference and return at once; poll get_generate_job().

    Fails immediately (GenerateError) only when the job can't be dispatched
    at all -- no worker in the pool (503), or the send failed (502).
    Everything after that is reported on the job.
    """
    _prune()
    job_id, worker, future, started = await _dispatch(messages, pool, model)
    job = GenerateJob(id=job_id, worker=worker.name, pool=worker.pool, model=model, mode=mode, started=started)
    _jobs[job_id] = job
    task = asyncio.create_task(_watch(job, worker, future, timeout))
    _watchers.add(task)
    task.add_done_callback(_watchers.discard)
    return job


def get_generate_job(job_id: uuid.UUID) -> GenerateJob | None:
    _prune()
    return _jobs.get(job_id)


def resolve_generate(
    job_id: uuid.UUID, success: bool, content: str, error: str | None
) -> bool:
    """Resolve a pending generate future from the WS result handler.

    Returns True if this job_id belonged to a generate call (so the caller
    knows it handled the message and shouldn't fall through to the Workbench
    handlers). No-op returning True if the future is already resolved
    (timed out then a late result arrived)."""
    pending = _pending.get(job_id)
    if pending is None:
        return False
    fut = pending.future
    if not fut.done():
        if success:
            fut.set_result(content or "")
        else:
            fut.set_exception(GenerateError(error or "Worker reported an error."))
    return True


def fail_generate_jobs(job_ids: set[uuid.UUID], worker_name: str) -> None:
    """Reject any in-flight generate futures whose worker disconnected."""
    for job_id in job_ids:
        pending = _pending.get(job_id)
        if pending and not pending.future.done():
            pending.future.set_exception(
                GenerateError(
                    f"Worker {worker_name} disconnected before finishing generation.",
                    status=503,
                )
            )
