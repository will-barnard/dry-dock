"""Publish workspace-project output to brew-bucket.

Two kinds of object, in two buckets with different lifetimes:

  candidate  scratch/dry-dock/<slug>/candidates/<task8>.tar.gz
             a task's branch once it has validated — what you pull into
             proof and test before approving. Short retention.
  version    artifacts/dry-dock/<slug>/v<n>.tar.gz   (+ repo.bundle, latest.json)
             the default branch after an approved MERGE gate. Kept.

Tarballs are `git archive` output: <slug>/… with no .git, the same shape as a
site-press tarball, so proof imports both the same way.

Publishing runs as a background task after the DB transaction commits. A NAS
that's asleep retries with backoff (put_with_retry) and, if it never wakes,
leaves status=publish_failed with a Republish button — it never fails the task.
With brew-bucket unconfigured, status=local: the candidate is still
downloadable straight from dry-dock.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import structlog

from app.brew_bucket import BrewBucketError, get_bucket, put_with_retry
from app.config import get_settings
from app.db import SessionLocal
from app.models import Project, Task
from app.orchestrator import workspace

log = structlog.get_logger()

# Keep references so background tasks aren't garbage-collected mid-flight.
_background: set[asyncio.Task] = set()


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _background.add(t)
    t.add_done_callback(_background.discard)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def candidate_key(project: Project, task: Task) -> str:
    return f"dry-dock/{project.slug}/candidates/{str(task.id)[:8]}.tar.gz"


def version_key(project: Project, n: int) -> str:
    return f"dry-dock/{project.slug}/v{n}.tar.gz"


async def _set_candidate(task_id: uuid.UUID, **fields: Any) -> None:
    async with SessionLocal() as session:
        async with session.begin():
            task = await session.get(Task, task_id)
            if task is None:
                return
            cand = {**((task.payload or {}).get("candidate") or {}), **fields}
            task.payload = {**(task.payload or {}), "candidate": cand}


async def publish_candidate(task_id: uuid.UUID, *, validated: bool) -> None:
    """Archive the task's branch and upload it to the scratch bucket."""
    async with SessionLocal() as session:
        task = await session.get(Task, task_id)
        project = await session.get(Project, task.project_id) if task else None
    if task is None or project is None or not project.is_workspace or not task.branch_name:
        return
    branch = task.branch_name
    settings = get_settings()
    await _set_candidate(task_id, status="publishing", branch=branch, validated=validated, error=None, at=_now())
    try:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "candidate.tar.gz"
            sha = await workspace.archive(project, branch, dest)
            if get_bucket() is None:
                await _set_candidate(task_id, status="local", sha=sha, key=None)
                return
            key = candidate_key(project, task)
            await put_with_retry(
                settings.brew_bucket_scratch, key, dest, "application/gzip",
                metadata={"project": project.slug, "task": str(task.id), "sha": sha,
                          "validated": "1" if validated else "0"},
            )
        await _set_candidate(task_id, status="published", sha=sha, bucket=settings.brew_bucket_scratch, key=key, at=_now())
        log.info("publish.candidate", project=project.slug, task=str(task_id), key=key)
    except (BrewBucketError, RuntimeError, OSError) as exc:
        log.warning("publish.candidate_failed", project=project.slug, task=str(task_id), error=str(exc))
        await _set_candidate(task_id, status="publish_failed", error=str(exc))


async def _set_release(project_id: uuid.UUID, n: int, **fields: Any) -> None:
    async with SessionLocal() as session:
        async with session.begin():
            project = await session.get(Project, project_id)
            if project is None:
                return
            releases = [dict(r) for r in (project.releases or [])]
            for r in releases:
                if r.get("version") == n:
                    r.update(fields)
                    break
            else:
                releases.append({"version": n, **fields})
            project.releases = releases


async def publish_version(project_id: uuid.UUID, n: int) -> None:
    """Upload v<n> (the default branch at approval time), repo.bundle and
    latest.json to the artifacts bucket."""
    async with SessionLocal() as session:
        project = await session.get(Project, project_id)
    if project is None:
        return
    release = next((r for r in (project.releases or []) if r.get("version") == n), None)
    if release is None:
        return
    sha = release["sha"]
    settings = get_settings()
    await _set_release(project_id, n, status="publishing", error=None)
    if get_bucket() is None:
        await _set_release(project_id, n, status="local")
        return
    bucket = settings.brew_bucket_artifacts
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tarball = Path(tmp) / "version.tar.gz"
            # Archive the recorded sha, not the branch tip: a later approval
            # may already have moved main.
            await workspace._git(workspace.ensure_local_repo(project), "archive", "--format=tar.gz",
                                 f"--prefix={project.slug}/", "-o", str(tarball), sha)
            key = version_key(project, n)
            meta = {"project": project.slug, "version": str(n), "sha": sha}
            await put_with_retry(bucket, key, tarball, "application/gzip", metadata=meta)

            bundle = Path(tmp) / "repo.bundle"
            await workspace.history_bundle(project, bundle)
            bundle_key = f"dry-dock/{project.slug}/repo.bundle"
            await put_with_retry(bucket, bundle_key, bundle, "application/octet-stream", metadata=meta)

            latest = Path(tmp) / "latest.json"
            latest.write_text(json.dumps({
                "project": project.slug, "name": project.name, "version": n, "sha": sha,
                "key": key, "bundle_key": bundle_key, "origin": project.origin or {}, "at": _now(),
            }, indent=2))
            await put_with_retry(bucket, f"dry-dock/{project.slug}/latest.json", latest, "application/json", metadata=meta)
        await _set_release(project_id, n, status="published", bucket=bucket, key=key, bundle_key=bundle_key, at=_now())
        log.info("publish.version", project=project.slug, version=n, key=key)
    except (BrewBucketError, RuntimeError, OSError) as exc:
        log.warning("publish.version_failed", project=project.slug, version=n, error=str(exc))
        await _set_release(project_id, n, status="publish_failed", error=str(exc))


async def approve_workspace_merge(session, project: Project, task: Task) -> int | None:
    """MERGE-gate approval for a workspace project: merge the task's branch
    into main and record a new version (published after commit by the caller
    via spawn(publish_version(...))). Returns the new version number, or None
    when main already had these changes. Raises workspace.MergeConflict."""
    if not task.branch_name:
        return None
    sha, merged = await workspace.merge_into_default(
        project, task.branch_name, f"approve: {task.title}\n\nTask {task.id}"
    )
    if not merged:
        return None
    project.version = (project.version or 0) + 1
    n = project.version
    project.releases = [*(project.releases or []), {
        "version": n, "sha": sha, "task_id": str(task.id), "title": task.title,
        "status": "pending", "at": _now(),
    }]
    return n
