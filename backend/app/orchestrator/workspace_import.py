"""Create a workspace project from a tarball: a site-press build in
brew-bucket, an uploaded .tar.gz, or one of the bundled starters.

The tarball's contents came from scraped websites (site-press) or from
anywhere (upload), so extraction is strict: no links of any kind, no absolute
paths or `..`, no device files, and a size and file-count cap — on top of
tarfile's own `data` filter.
"""
from __future__ import annotations

import json
import re
import shutil
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Project
from app.orchestrator import workspace

log = structlog.get_logger()

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
STARTERS_DIR = Path(__file__).resolve().parents[2] / "starters"
_MAX_FILES = 50_000


class ImportError_(ValueError):
    """Something the person importing should fix (shown on the page)."""


def imports_dir() -> Path:
    # On the repos volume, so the final move into place is a rename.
    d = Path(get_settings().repo_cache_dir) / ".imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _strict_filter(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    if member.issym() or member.islnk():
        raise ImportError_(f"the tarball contains a link ({member.name}); links aren't allowed")
    if not (member.isfile() or member.isdir()):
        return None  # fifos, devices: skip silently
    return tarfile.data_filter(member, dest)


def safe_extract(tar_path: Path, dest: Path) -> Path:
    """Extract into `dest`; returns the project root (the single top-level
    directory if there is one, as in <slug>/…, else dest itself)."""
    limit = get_settings().workspace_import_max_mb * 1024 * 1024
    try:
        with tarfile.open(tar_path, "r:*") as tf:
            members = tf.getmembers()
            if len(members) > _MAX_FILES:
                raise ImportError_(f"the tarball has {len(members)} entries; the limit is {_MAX_FILES}")
            total = sum(m.size for m in members if m.isfile())
            if total > limit:
                raise ImportError_(f"the tarball unpacks to {total // 1048576} MB; the limit is {limit // 1048576} MB")
            # node_modules / dist / .git never belong in an import; skip them
            # rather than failing on someone's unpruned tarball.
            keep = [m for m in members if not re.search(r"(^|/)(node_modules|dist|\.git)(/|$)", m.name)]
            tf.extractall(dest, members=keep, filter=_strict_filter)
    except tarfile.TarError as exc:
        raise ImportError_(f"that isn't a readable .tar.gz: {exc}") from exc
    entries = [p for p in dest.iterdir() if p.name not in ("__MACOSX", ".DS_Store")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def presets_for(root: Path) -> dict[str, Any]:
    """Project settings implied by what's in the tree."""
    pkg = _read_json(root / "package.json") or {}
    scripts = pkg.get("scripts") or {}
    validate: list[str] = []
    if pkg:
        validate.append("npm install")
        if "check" in scripts:
            validate.append("npm run check")
        elif "build" in scripts:
            validate.append("npm run build")
    sp = _read_json(root / "site-press.json")
    return {
        "site_press": sp,
        "protected_paths": ["core/"] if sp else [],
        "validate_commands": validate,
        "has_conventions": (root / workspace.CONVENTIONS_FILE).exists(),
        "suggested_slug": re.sub(r"[^a-z0-9-]+", "-", root.name.lower()).strip("-")[:63] or None,
        "name": pkg.get("name"),
    }


async def check_slug(session: AsyncSession, slug: str) -> str:
    slug = (slug or "").strip().lower()
    if not SLUG_RE.match(slug):
        raise ImportError_("slug must be lowercase letters, digits and dashes (max 63)")
    exists = await session.execute(select(Project.id).where(Project.slug == slug))
    if exists.first() is not None:
        raise ImportError_(f"a project with slug {slug!r} already exists")
    return slug


async def create_from_tree(
    session: AsyncSession, *, root: Path, slug: str, name: str, origin: dict[str, Any],
    message: str,
) -> Project:
    """Turn an extracted tree into a workspace project + repo. `root` is moved
    into the repos volume. Caller commits the session."""
    slug = await check_slug(session, slug)
    p = presets_for(root)
    sp = p["site_press"] or {}
    origin = {
        **origin,
        "imported_at": datetime.now(timezone.utc).isoformat(),
        **({"site_press": {k: sp.get(k) for k in ("sitePress", "coreVersion", "source", "platform", "jobId")}} if sp else {}),
    }
    project = Project(
        id=uuid.uuid4(),
        slug=slug,
        name=(name or "").strip() or slug,
        source="workspace",
        github_owner=None,
        github_repo=None,
        default_branch="main",
        origin=origin,
        protected_paths=p["protected_paths"],
        validate_commands=p["validate_commands"],
        version=0,
        releases=[],
    )
    session.add(project)
    await session.flush()
    sha = await workspace.init_repo_from_dir(project, root, message)
    project.origin = {**project.origin, "initial_sha": sha}
    log.info("workspace.imported", slug=slug, kind=origin.get("kind"), sha=sha)
    return project


def list_starters() -> list[dict[str, str]]:
    out = []
    if STARTERS_DIR.is_dir():
        for d in sorted(STARTERS_DIR.iterdir()):
            if d.is_dir():
                about = (d / "STARTER.md")
                desc = about.read_text().strip().splitlines()[0].lstrip("# ") if about.exists() else ""
                out.append({"name": d.name, "description": desc})
    return out


def copy_starter(name: str, dest: Path) -> Path:
    src = STARTERS_DIR / name
    if not re.fullmatch(r"[a-z0-9-]+", name or "") or not src.is_dir():
        raise ImportError_(f"no starter called {name!r}")
    root = dest / name
    shutil.copytree(src, root, ignore=shutil.ignore_patterns("node_modules", "dist", "STARTER.md"))
    return root
