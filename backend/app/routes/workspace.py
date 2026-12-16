"""Workspace projects: worker bundle endpoint + Engineer import/download UI.

See docs/specs/workspace-projects.md. Two routers:

- `worker_router` — GET /api/worker/projects/{id}/bundle. Mounted OUTSIDE the
  session gate; authenticated by WORKER_SHARED_SECRET in X-Worker-Secret, the
  same credential domain as /ws/worker (not the personal API key).
- `router` — the session-gated dashboard pages.
"""
from __future__ import annotations

import asyncio
import hmac
import shutil
import tempfile
import uuid
from pathlib import Path

import structlog
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.brew_bucket import BrewBucketError, get_bucket
from app.config import get_settings
from app.db import get_session
from app.models import Project, Task, User
from app.orchestrator import publish, workspace
from app.orchestrator.workspace_import import (
    ImportError_,
    copy_starter,
    create_from_tree,
    imports_dir,
    list_starters,
    safe_extract,
)
from app.routes.dashboard import templates

log = structlog.get_logger()

worker_router = APIRouter(tags=["workspace"])
router = APIRouter(tags=["workspace"])


# ── worker-facing ─────────────────────────────────────────────────


@worker_router.get("/api/worker/projects/{project_id}/bundle")
async def project_bundle(
    project_id: uuid.UUID,
    ref: str | None = Query(None),
    x_worker_secret: str = Header(""),
    session: AsyncSession = Depends(get_session),
):
    secret = get_settings().worker_shared_secret
    if not secret or not hmac.compare_digest(x_worker_secret.encode(), secret.encode()):
        raise HTTPException(401, "bad worker secret")
    project = await session.get(Project, project_id)
    if project is None or not project.is_workspace:
        raise HTTPException(404, "no such workspace project")
    try:
        path = await workspace.bundle_for(project, ref)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return FileResponse(path, media_type="application/x-git-bundle", filename=f"{project.slug}.bundle")


# ── import ────────────────────────────────────────────────────────


def _builds_from_listing(objects: list[dict]) -> list[dict]:
    """Group artifacts/site-press/<slug>/<date>-<job8>/<file> into builds."""
    builds: dict[str, dict] = {}
    for o in objects:
        key = o.get("key") or ""
        parts = key.split("/")
        if len(parts) != 4 or parts[0] != "site-press":
            continue
        prefix = "/".join(parts[:3])
        b = builds.setdefault(prefix, {"prefix": prefix, "slug": parts[1], "stamp": parts[2], "files": {}})
        b["files"][parts[3]] = o
    out = [b for b in builds.values() if "site.tar.gz" in b["files"]]
    out.sort(key=lambda b: b["stamp"], reverse=True)
    return out


@router.get("/engineer/import", response_class=HTMLResponse)
async def import_page(
    request: Request,
    error: str | None = None,
    user: User = Depends(get_current_user),
):
    settings = get_settings()
    bb = get_bucket()
    builds: list[dict] = []
    bucket_error = None
    if bb is not None:
        try:
            builds = _builds_from_listing(await bb.list(settings.brew_bucket_artifacts, prefix="site-press/"))[:30]

            async def load(b: dict) -> None:
                if "manifest.json" in b["files"]:
                    try:
                        b["manifest"] = await bb.get_json(settings.brew_bucket_artifacts, f"{b['prefix']}/manifest.json")
                    except BrewBucketError:
                        b["manifest"] = None

            await asyncio.gather(*(load(b) for b in builds[:15]))
        except BrewBucketError as exc:
            bucket_error = (
                "brew-bucket is unreachable (the NAS may be asleep) — try again in a minute."
                if exc.transient else f"brew-bucket: {exc}"
            )
    return templates.TemplateResponse(request, "workspace_import.html", {
        "user": user,
        "bucket_configured": bb is not None,
        "bucket_error": bucket_error,
        "builds": builds,
        "starters": list_starters(),
        "error": error,
        "max_mb": settings.workspace_import_max_mb,
        "artifacts_bucket": settings.brew_bucket_artifacts,
    })


def _fail(message: str) -> RedirectResponse:
    from urllib.parse import quote
    return RedirectResponse(f"/engineer/import?error={quote(message)}", status_code=303)


async def _import_tarball(session: AsyncSession, tar_path: Path, slug: str, name: str, origin: dict, message: str) -> Project:
    work = Path(tempfile.mkdtemp(dir=imports_dir()))
    try:
        root = safe_extract(tar_path, work)
        project = await create_from_tree(session, root=root, slug=slug or root.name, name=name, origin=origin, message=message)
        await session.commit()
        return project
    finally:
        shutil.rmtree(work, ignore_errors=True)


@router.post("/projects/import/bucket")
async def import_from_bucket(
    prefix: str = Form(...),
    slug: str = Form(""),
    name: str = Form(""),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    bb = get_bucket()
    if bb is None:
        return _fail("brew-bucket isn't configured (BREW_BUCKET_URL / BREW_BUCKET_KEY).")
    prefix = prefix.strip().strip("/")
    if not prefix.startswith("site-press/") or ".." in prefix:
        return _fail("That isn't a site-press build path.")
    bucket = settings.brew_bucket_artifacts
    manifest = None
    try:
        manifest = await bb.get_json(bucket, f"{prefix}/manifest.json")
    except BrewBucketError as exc:
        if exc.status not in (404, None):
            log.warning("workspace.manifest_unreadable", prefix=prefix, error=str(exc))
    tmp = Path(tempfile.mkdtemp(dir=imports_dir()))
    try:
        tar_path = tmp / "site.tar.gz"
        try:
            await bb.download(bucket, f"{prefix}/site.tar.gz", tar_path, max_bytes=settings.workspace_import_max_mb * 1048576)
        except BrewBucketError as exc:
            return _fail("brew-bucket is unreachable (the NAS may be asleep) — try again in a minute."
                         if exc.transient else f"Couldn't download the build: {exc}")
        origin = {
            "kind": "site-press", "bucket": bucket, "bucket_key": f"{prefix}/site.tar.gz",
            "manifest_key": f"{prefix}/manifest.json" if manifest else None,
            "job_id": (manifest or {}).get("jobId"), "source_url": (manifest or {}).get("source"),
            "scores": (manifest or {}).get("scores"),
        }
        source = (manifest or {}).get("source") or prefix
        msg = f"import: site-press build of {source}\n\nFrom {bucket}/{prefix}/site.tar.gz"
        project = await _import_tarball(session, tar_path, slug or (manifest or {}).get("slug") or prefix.split("/")[1], name, origin, msg)
    except ImportError_ as exc:
        await session.rollback()
        return _fail(str(exc))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return RedirectResponse(f"/projects/{project.id}", status_code=303)


@router.post("/projects/import/upload")
async def import_upload(
    file: UploadFile = File(...),
    slug: str = Form(""),
    name: str = Form(""),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    limit = get_settings().workspace_import_max_mb * 1048576
    tmp = Path(tempfile.mkdtemp(dir=imports_dir()))
    try:
        tar_path = tmp / "upload.tar.gz"
        written = 0
        with tar_path.open("wb") as fh:
            while chunk := await file.read(1 << 20):
                written += len(chunk)
                if written > limit:
                    return _fail(f"That file is over the {limit // 1048576} MB import limit.")
                fh.write(chunk)
        origin = {"kind": "tarball", "filename": file.filename}
        project = await _import_tarball(session, tar_path, slug, name, origin, f"import: {file.filename}")
    except ImportError_ as exc:
        await session.rollback()
        return _fail(str(exc))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return RedirectResponse(f"/projects/{project.id}", status_code=303)


@router.post("/projects/import/starter")
async def import_starter(
    starter: str = Form(...),
    slug: str = Form(...),
    name: str = Form(""),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    tmp = Path(tempfile.mkdtemp(dir=imports_dir()))
    try:
        root = copy_starter(starter, tmp)
        project = await create_from_tree(
            session, root=root, slug=slug, name=name,
            origin={"kind": "starter", "starter": starter}, message=f"import: starter {starter}",
        )
        await session.commit()
    except ImportError_ as exc:
        await session.rollback()
        return _fail(str(exc))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return RedirectResponse(f"/projects/{project.id}", status_code=303)


# ── downloads + republish ─────────────────────────────────────────


async def _local_archive_response(project: Project, ref: str, filename: str) -> StreamingResponse:
    tmp = Path(tempfile.mkdtemp(dir=imports_dir()))
    dest = tmp / "out.tar.gz"
    try:
        await workspace._git(workspace.ensure_local_repo(project), "archive", "--format=tar.gz",
                             f"--prefix={project.slug}/", "-o", str(dest), ref)
    except RuntimeError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(404, str(exc))

    def body():
        try:
            with dest.open("rb") as fh:
                while chunk := fh.read(1 << 20):
                    yield chunk
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    return StreamingResponse(body(), media_type="application/gzip", headers={
        "content-disposition": f'attachment; filename="{filename}"',
        "content-length": str(dest.stat().st_size),
    })


async def _workspace_task(session: AsyncSession, task_id: uuid.UUID) -> tuple[Task, Project]:
    task = await session.get(Task, task_id)
    project = await session.get(Project, task.project_id) if task else None
    if task is None or project is None or not project.is_workspace:
        raise HTTPException(404, "not a workspace task")
    return task, project


@router.get("/tasks/{task_id}/candidate.tar.gz")
async def download_candidate(
    task_id: uuid.UUID, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
):
    task, project = await _workspace_task(session, task_id)
    if not task.branch_name:
        raise HTTPException(404, "this task has no branch yet")
    # Straight from the repo — works with brew-bucket down or unconfigured.
    return await _local_archive_response(project, f"refs/heads/{task.branch_name}",
                                         f"{project.slug}-{str(task.id)[:8]}.tar.gz")


@router.post("/tasks/{task_id}/republish")
async def republish_candidate(
    task_id: uuid.UUID, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
):
    task, project = await _workspace_task(session, task_id)
    validated = bool(((task.payload or {}).get("candidate") or {}).get("validated"))
    publish.spawn(publish.publish_candidate(task.id, validated=validated))
    return RedirectResponse(f"/tasks/{task.id}", status_code=303)


async def _workspace_project(session: AsyncSession, project_id: uuid.UUID) -> Project:
    project = await session.get(Project, project_id)
    if project is None or not project.is_workspace:
        raise HTTPException(404, "not a workspace project")
    return project


@router.get("/projects/{project_id}/v{n}.tar.gz")
async def download_version(
    project_id: uuid.UUID, n: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
):
    project = await _workspace_project(session, project_id)
    release = next((r for r in (project.releases or []) if r.get("version") == n), None)
    if release is None:
        raise HTTPException(404, f"no v{n}")
    return await _local_archive_response(project, release["sha"], f"{project.slug}-v{n}.tar.gz")


@router.get("/projects/{project_id}/repo.bundle")
async def download_history(
    project_id: uuid.UUID, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
):
    project = await _workspace_project(session, project_id)
    tmp = Path(tempfile.mkdtemp(dir=imports_dir()))
    dest = tmp / "repo.bundle"
    await workspace.history_bundle(project, dest)

    def body():
        try:
            with dest.open("rb") as fh:
                while chunk := fh.read(1 << 20):
                    yield chunk
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    return StreamingResponse(body(), media_type="application/x-git-bundle", headers={
        "content-disposition": f'attachment; filename="{project.slug}.bundle"',
    })


@router.post("/projects/{project_id}/releases/{n}/republish")
async def republish_version(
    project_id: uuid.UUID, n: int, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
):
    project = await _workspace_project(session, project_id)
    publish.spawn(publish.publish_version(project.id, n))
    return RedirectResponse(f"/projects/{project.id}", status_code=303)


@router.post("/projects/{project_id}/protected-paths")
async def update_protected_paths(
    project_id: uuid.UUID, protected_paths: str = Form(""),
    user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
):
    project = await session.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    project.protected_paths = [p.strip() for p in protected_paths.splitlines() if p.strip()]
    await session.commit()
    return RedirectResponse(f"/projects/{project.id}", status_code=303)
