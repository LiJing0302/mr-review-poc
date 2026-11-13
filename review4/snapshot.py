"""Snapshot: freeze a git worktree at head_sha + preflight checks.

The snapshot is a detached worktree of the origin repo at ``head_sha``.
It is read-only input for the Fact Engine: modules run tools (tsc,
codegraph, ...) against it, never against the origin repo.

Preflight records what is (not) available inside the snapshot:
node_modules presence, codegraph index presence, and whether the tools
(tsc / eslint / codegraph / node) resolve. A missing tool is a limitation,
not a crash: modules that need it return status=skipped with a reason.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .scratch import scratch_root

TOOL_NAMES = ("node", "tsc", "eslint", "codegraph")


class SnapshotError(Exception):
    """Raised when the worktree cannot be created or validated."""


@dataclass
class Snapshot:
    repo_path: str             # origin repo (where the worktree was created from)
    worktree_path: str         # snapshot dir (detached worktree at head_sha)
    head_sha: str
    base_sha: str | None = None
    preflight: dict = field(default_factory=dict)
    limitations: list[str] = field(default_factory=list)
    tool_paths: dict = field(default_factory=dict)  # name -> resolved path or None

    @property
    def snapshot_dir(self) -> str:
        return self.worktree_path


def _git(repo: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True,
                          text=True, timeout=timeout)


def resolve_tool(name: str, snapshot_dir: str | None = None,
                 origin_dir: str | None = None) -> str | None:
    """Resolve an external tool binary.

    Search order:
      1. <snapshot_dir>/node_modules/.bin/<name>
      2. PATH (shutil.which)
      3. <origin_dir>/node_modules/.bin/<name>
    Returns the absolute path, or None when not found anywhere.
    """
    candidates: list[str] = []
    if snapshot_dir:
        candidates.append(str(Path(snapshot_dir) / "node_modules" / ".bin" / name))
    found = shutil.which(name)
    if found:
        candidates.append(found)
    if origin_dir:
        candidates.append(str(Path(origin_dir) / "node_modules" / ".bin" / name))
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return os.path.abspath(c)
    return None


def _node_modules_dirs(snapshot: Snapshot) -> list[str]:
    """node_modules dirs that may hold `typescript` for ts_ast.js (NODE_PATH)."""
    dirs: list[str] = []
    for base in (snapshot.worktree_path, snapshot.repo_path):
        if base:
            p = Path(base) / "node_modules"
            if p.is_dir():
                dirs.append(str(p))
    try:
        out = subprocess.run(["npm", "root", "-g"], capture_output=True,
                             text=True, timeout=30)
        g = out.stdout.strip()
        if g and Path(g).is_dir():
            dirs.append(g)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return dirs


def create_snapshot(repo_path: str, head_sha: str | None = None,
                    base_sha: str | None = None,
                    worktree_parent: str | None = None,
                    timeout: int = 180) -> Snapshot:
    """Create a detached worktree at head_sha and validate it.

    Raises SnapshotError when the repo is not a git repo, the sha does not
    resolve, the worktree cannot be created, HEAD != head_sha, or the
    worktree is not clean.
    """
    repo = os.path.abspath(repo_path)
    if _git(repo, "rev-parse", "--git-dir").returncode != 0:
        raise SnapshotError(f"not a git repo: {repo}")
    if head_sha is None:
        r = _git(repo, "rev-parse", "HEAD")
        if r.returncode != 0:
            raise SnapshotError(f"cannot resolve HEAD in {repo}: {r.stderr.strip()}")
        head_sha = r.stdout.strip()
    else:
        r = _git(repo, "rev-parse", "--verify", f"{head_sha}^{{commit}}")
        if r.returncode != 0:
            raise SnapshotError(f"cannot resolve commit {head_sha!r} in {repo}")
        head_sha = r.stdout.strip()
    if base_sha is not None:
        r = _git(repo, "rev-parse", "--verify", f"{base_sha}^{{commit}}")
        if r.returncode != 0:
            raise SnapshotError(f"cannot resolve base commit {base_sha!r} in {repo}")
        base_sha = r.stdout.strip()

    # No explicit parent: put the worktree under the big-disk scratch
    # root, never /tmp (512 MB tmpfs in this sandbox; a large repo plus
    # its codegraph index fills it mid-run). See review4.scratch.
    parent = worktree_parent or tempfile.mkdtemp(
        prefix="review4-snapshot-", dir=str(scratch_root()))
    worktree = os.path.join(parent, "worktree")
    r = _git(repo, "worktree", "add", "--detach", worktree, head_sha, timeout=timeout)
    if r.returncode != 0:
        raise SnapshotError(f"git worktree add failed: {r.stderr.strip()}")
    snap = Snapshot(repo_path=repo, worktree_path=worktree,
                    head_sha=head_sha, base_sha=base_sha)
    try:
        _validate(snap)
        _preflight(snap)
    except Exception:
        remove_snapshot(snap)
        raise
    return snap


def _validate(snap: Snapshot) -> None:
    r = _git(snap.worktree_path, "rev-parse", "HEAD")
    if r.returncode != 0 or r.stdout.strip() != snap.head_sha:
        raise SnapshotError(
            f"worktree HEAD {r.stdout.strip()!r} != head_sha {snap.head_sha!r}")
    r = _git(snap.worktree_path, "status", "--porcelain")
    if r.returncode != 0:
        raise SnapshotError(f"git status failed in worktree: {r.stderr.strip()}")
    if r.stdout.strip():
        raise SnapshotError(f"worktree is not clean:\n{r.stdout.strip()}")


def _preflight(snap: Snapshot) -> None:
    wt = Path(snap.worktree_path)
    node_modules = (wt / "node_modules").is_dir()
    index = (wt / ".codegraph" / "codegraph.db").is_file()
    tool_paths = {name: resolve_tool(name, snap.worktree_path, snap.repo_path)
                  for name in TOOL_NAMES}
    snap.preflight = {
        "node_modules": node_modules,
        "codegraph_index": index,
        "node": tool_paths["node"] is not None,
        "tsc": tool_paths["tsc"] is not None,
        "eslint": tool_paths["eslint"] is not None,
        "codegraph": tool_paths["codegraph"] is not None,
    }
    snap.tool_paths = tool_paths
    snap.preflight["node_modules_dirs"] = _node_modules_dirs(snap)
    limitations: list[str] = []
    if not node_modules:
        limitations.append("node_modules missing in snapshot (dependencies not installed)")
    if not index:
        limitations.append("codegraph index missing in snapshot (.codegraph/codegraph.db not found)")
    for name in ("node", "tsc", "eslint", "codegraph"):
        if tool_paths[name] is None:
            limitations.append(f"{name} not found (snapshot node_modules/.bin, PATH, origin node_modules/.bin)")
    snap.limitations = limitations


def remove_snapshot(snap: Snapshot) -> None:
    """Remove the worktree (best effort; never raises)."""
    try:
        _git(snap.repo_path, "worktree", "remove", "--force", snap.worktree_path)
    except Exception:
        pass
    try:
        _git(snap.repo_path, "worktree", "prune")
    except Exception:
        pass
    shutil.rmtree(snap.worktree_path, ignore_errors=True)
    parent = os.path.dirname(snap.worktree_path)
    if parent and os.path.basename(parent).startswith("review4-snapshot-"):
        shutil.rmtree(parent, ignore_errors=True)
