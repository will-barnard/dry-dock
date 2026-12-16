"""Local repos for workspace projects.

A workspace project's git repo lives only in the dry-dock-repos volume, at the
same path GitHub projects use for their cached clone. Git here is plumbing,
never published as-is: workers get the code as a bundle, and what leaves
dry-dock is a `git archive` tarball (no .git) plus, for history, a bundle.

Every operation that touches the working tree takes the same per-project lock
as apply_patch_and_push, so a merge can't interleave with a patch apply.
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

import structlog

from app.config import get_settings
from app.models import Project
from app.orchestrator.git_service import _repo_dir, _repo_lock, _run, ensure_local_repo

log = structlog.get_logger()

_GIT_ID = ["-c", "user.email=bot@dry-dock", "-c", "user.name=dry-dock"]
# Conventions file read into every task's prompt. AGENTS.md is the emerging
# cross-tool name; site-press ships one in every rebuild.
CONVENTIONS_FILE = "AGENTS.md"
_CONVENTIONS_MAX_BYTES = 16_000
_BUNDLES_KEPT = 6


class MergeConflict(RuntimeError):
    def __init__(self, branch: str, files: list[str]) -> None:
        super().__init__(
            f"{branch} no longer merges cleanly into main "
            f"(conflicts in: {', '.join(files) or 'unknown files'}). "
            "Re-run the task so it starts from the current main."
        )
        self.files = files


async def _git(repo: Path, *args: str, check: bool = True) -> str:
    code, out, err = await _run(["git", *args], cwd=repo)
    if check and code != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {err.strip() or out.strip()}")
    return out


def _trash_existing(target: Path) -> None:
    """A leftover directory under this slug (a deleted project's repo) is moved
    aside, not deleted: for a workspace project it may be the only copy."""
    if not target.exists():
        return
    trash = target.parent / ".trash"
    trash.mkdir(parents=True, exist_ok=True)
    dest = trash / f"{target.name}-{int(time.time())}"
    shutil.move(str(target), str(dest))
    log.warning("workspace.moved_aside", slug=target.name, to=str(dest))


async def init_repo_from_dir(project: Project, src: Path, message: str) -> str:
    """Move `src` into place as the project's repo and make the first commit.
    Returns the commit sha."""
    target = _repo_dir(project)
    async with _repo_lock(project):
        target.parent.mkdir(parents=True, exist_ok=True)
        _trash_existing(target)
        shutil.move(str(src), str(target))
        # An imported tree may carry its own .git (a folder someone tarred
        # up with history). Start clean: this repo's history begins here.
        if (target / ".git").exists():
            shutil.rmtree(target / ".git")
        await _git(target, "init", "-q", "-b", project.default_branch)
        await _git(target, "add", "-A")
        await _git(target, *_GIT_ID, "commit", "-q", "--allow-empty", "-m", message)
        return (await _git(target, "rev-parse", "HEAD")).strip()


async def _sha(repo: Path, ref: str) -> str | None:
    code, out, _ = await _run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{ref}"], cwd=repo)
    return out.strip() if code == 0 and out.strip() else None


async def branch_exists(project: Project, branch: str) -> bool:
    return await _sha(ensure_local_repo(project), branch) is not None


async def bundle_for(project: Project, ref: str | None) -> Path:
    """A bundle holding the default branch and `ref`, for a worker to clone.
    Cached by the two SHAs, so ten tasks on one commit build it once."""
    repo = ensure_local_repo(project)
    main = project.default_branch
    ref = ref or main
    async with _repo_lock(project):
        main_sha = await _sha(repo, main)
        ref_sha = await _sha(repo, ref)
        if main_sha is None:
            raise RuntimeError(f"{project.slug} has no {main} branch")
        if ref_sha is None:
            raise FileNotFoundError(f"branch {ref} doesn't exist in {project.slug}")
        cache = Path(get_settings().repo_cache_dir) / ".bundles" / project.slug
        cache.mkdir(parents=True, exist_ok=True)
        dest = cache / f"{main_sha[:12]}-{ref_sha[:12]}.bundle"
        if dest.exists():
            return dest
        tmp = dest.with_suffix(".tmp")
        refs = [main] if ref == main else [main, ref]
        await _git(repo, "bundle", "create", "-q", str(tmp), *refs)
        tmp.rename(dest)
        for old in sorted(cache.glob("*.bundle"), key=lambda p: p.stat().st_mtime, reverse=True)[_BUNDLES_KEPT:]:
            old.unlink(missing_ok=True)
        return dest


async def merge_into_default(project: Project, branch: str, message: str) -> tuple[str, bool]:
    """Merge `branch` into the default branch (approval of a MERGE gate).
    Returns (default-branch sha, merged). merged is False when main already
    contains the branch — e.g. a chained task whose branch was merged with
    its parent's approval — so the caller doesn't cut an identical version."""
    repo = ensure_local_repo(project)
    main = project.default_branch
    async with _repo_lock(project):
        if await _sha(repo, branch) is None:
            raise RuntimeError(f"branch {branch} doesn't exist (was it deleted?)")
        code, _, _ = await _run(["git", "merge-base", "--is-ancestor", f"refs/heads/{branch}", f"refs/heads/{main}"], cwd=repo)
        if code == 0:
            return (await _git(repo, "rev-parse", f"refs/heads/{main}")).strip(), False
        await _git(repo, "reset", "--hard", "-q", check=False)
        await _git(repo, "clean", "-fdq", check=False)
        await _git(repo, "checkout", "-q", main)
        code, _, _ = await _run(["git", *_GIT_ID, "merge", "--no-ff", "-q", "-m", message, branch], cwd=repo)
        if code != 0:
            files = (await _git(repo, "diff", "--name-only", "--diff-filter=U", check=False)).split()
            await _git(repo, "merge", "--abort", check=False)
            raise MergeConflict(branch, files)
        return (await _git(repo, "rev-parse", "HEAD")).strip(), True


async def delete_branch(project: Project, branch: str) -> None:
    repo = ensure_local_repo(project)
    if branch == project.default_branch:
        return
    async with _repo_lock(project):
        await _git(repo, "checkout", "-q", project.default_branch, check=False)
        await _git(repo, "branch", "-q", "-D", branch, check=False)


async def archive(project: Project, ref: str, dest: Path) -> str:
    """`git archive` of ref as <slug>/… in a .tar.gz — no .git, the same shape
    as a site-press tarball. Returns the archived sha."""
    repo = ensure_local_repo(project)
    sha = await _sha(repo, ref)
    if sha is None:
        raise RuntimeError(f"branch {ref} doesn't exist")
    await _git(repo, "archive", "--format=tar.gz", f"--prefix={project.slug}/", "-o", str(dest), sha)
    return sha


async def history_bundle(project: Project, dest: Path) -> None:
    """The default branch with full history: `git clone repo.bundle` restores it."""
    repo = ensure_local_repo(project)
    await _git(repo, "bundle", "create", "-q", str(dest), project.default_branch)


async def read_conventions(project: Project, ref: str | None = None) -> str | None:
    """AGENTS.md at `ref` (default branch when None), capped. For GitHub
    projects this reads the cached clone's last fetch — never a network call on
    the dispatch path."""
    repo = _repo_dir(project)
    if not (repo / ".git").exists():
        return None
    refs = [ref] if ref else []
    refs.append(project.default_branch)
    for r in refs:
        for spec in ((f"refs/heads/{r}",) if project.is_workspace else (f"refs/remotes/origin/{r}", f"refs/heads/{r}")):
            code, out, _ = await _run(["git", "show", f"{spec}:{CONVENTIONS_FILE}"], cwd=repo)
            if code == 0 and out.strip():
                text = out.strip()
                if len(text.encode()) > _CONVENTIONS_MAX_BYTES:
                    text = text.encode()[:_CONVENTIONS_MAX_BYTES].decode(errors="ignore") + "\n…(truncated)"
                return text
    return None
