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
import signal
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
    persistent: bool = False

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
                    timeout: int = 180, reuse: bool = False) -> Snapshot:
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
    if reuse:
        Path(parent).mkdir(mode=0o700, parents=True, exist_ok=True)
    path = Path(worktree)
    if not reuse and (path.exists() or path.is_symlink()):
        raise SnapshotError('worktree path already exists')
    marker = Path(parent) / '.review4-worktree-owner'
    marker_value = os.path.realpath(repo) + '\n'
    if reuse:
        if marker.is_symlink():
            raise SnapshotError('自动评审 worktree 标记无效')
        if marker.exists():
            try:
                if marker.read_text(encoding='utf-8') != marker_value:
                    raise SnapshotError('自动评审 worktree 不属于当前仓库')
            except (OSError, UnicodeError) as exc:
                raise SnapshotError('无法读取自动评审 worktree 标记') from exc
        elif path.exists() or path.is_symlink():
            raise SnapshotError('自动评审 worktree 不属于当前仓库')
        else:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                fh.write(marker_value)
    if reuse and (path.exists() or path.is_symlink()):
        if path.is_symlink() or not path.is_dir():
            raise SnapshotError('自动评审 worktree 路径无效')
        # Never reset a directory unless Git confirms it is this repository's
        # registered worktree. Generated files in this dedicated worktree are
        # disposable, but the primary checkout and unrelated directories are not.
        listing = _git(repo, 'worktree', 'list', '--porcelain', '-z', timeout=timeout)
        entries = [item[9:] for item in listing.stdout.split('\0') if item.startswith('worktree ')]
        primary = _git(repo, 'rev-parse', '--show-toplevel')
        if (listing.returncode or primary.returncode or
                os.path.realpath(worktree) == os.path.realpath(primary.stdout.strip())):
            raise SnapshotError('自动评审 worktree 不属于当前仓库')
        registered = os.path.realpath(worktree) in {os.path.realpath(x) for x in entries}
        if registered:
            # -x wipes ignored junk (.codegraph included, rebuilt per
            # head) but node_modules is kept: a resident pool slot
            # reuses it when the lockfile hash is unchanged.
            for args in (('reset', '--hard', 'HEAD'),
                         ('clean', '-ffdx', '-e', 'node_modules'),
                         ('-c', 'core.hooksPath=/dev/null', 'checkout', '--detach', '--force', head_sha)):
                r = _git(worktree, *args, timeout=timeout)
                if r.returncode:
                    # An interrupted worktree add/checkout can leave Git's
                    # index.lock or its initialization lock behind. This is a
                    # marked private workspace and its lease is held, so remove
                    # the broken registration before recreating it at this path.
                    removed = _git(repo, 'worktree', 'remove', '--force', '--force', worktree, timeout=timeout)
                    if removed.returncode:
                        raise SnapshotError(f'无法恢复自动评审 worktree: {removed.stderr.strip()}')
                    break
        else:
            # Interrupted creation can leave an owned directory before Git has
            # registered it. Never do this without the repository-bound marker.
            shutil.rmtree(path)
    if not path.exists():
        r = _git(repo, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", worktree, head_sha, timeout=timeout)
        if r.returncode != 0:
            raise SnapshotError(f"git worktree add failed: {r.stderr.strip()}")
    snap = Snapshot(repo_path=repo, worktree_path=worktree,
                    head_sha=head_sha, base_sha=base_sha, persistent=reuse)
    try:
        _validate(snap)
        _preflight(snap)
    except Exception:
        if not reuse:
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



def _write_install_log(log_path, text: str) -> None:
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as log:
        log.write(text)


def _validate_after_install(snap: Snapshot) -> None:
    head = _git(snap.worktree_path, 'rev-parse', 'HEAD')
    if head.returncode or head.stdout.strip() != snap.head_sha:
        raise SnapshotError('npm ci 后 worktree HEAD 已变化，停止评审')
    for args in (('diff', '--quiet', '--'), ('diff', '--cached', '--quiet', '--')):
        if _git(snap.worktree_path, *args).returncode:
            raise SnapshotError('npm ci 修改了受 Git 跟踪的文件，停止评审；详见 npm-ci.log')


def install_npm_dependencies(snap: Snapshot, output_dir, timeout: int = 1200) -> dict:
    """Install a locked npm project in its fixed worktree and revalidate it.

    Project lifecycle scripts execute as part of npm ci. Failure stops the
    review; the output is retained in a private per-run log for diagnosis.

    Resident pool slots keep node_modules between reviews: when the
    lockfile hash (lockfile + package.json + node version) matches the
    slot marker, installation is skipped (status=cached). When another
    slot in the pool already built the same hash, node_modules is
    cloned copy-on-write instead (status=cloned). Otherwise npm ci
    runs, at most REVIEW4_INSTALL_SLOTS at a time across the pool.
    """
    from . import pool

    wt = Path(snap.worktree_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / 'npm-ci.log'
    if not (wt / 'package-lock.json').is_file() and not (wt / 'npm-shrinkwrap.json').is_file():
        _write_install_log(log_path, '未发现 npm 锁文件，已跳过 npm ci。\n')
        result = {'status': 'skipped', 'reason': '未发现 npm 锁文件', 'log': 'npm-ci.log'}
        snap.preflight['npm_install'] = result
        return result
    if not (wt / 'package.json').is_file():
        raise SnapshotError('存在 npm 锁文件但缺少 package.json，无法安装依赖')
    slot_parent = wt.parent
    digest = pool.deps_hash(wt)
    if (digest and (wt / 'node_modules').is_dir()
            and pool.read_deps_marker(slot_parent) == digest):
        _write_install_log(log_path, '依赖未变化，复用已有 node_modules，已跳过 npm ci。\n')
        _validate_after_install(snap)
        _preflight(snap)
        result = {'status': 'cached', 'log': 'npm-ci.log'}
        snap.preflight['npm_install'] = result
        return result
    npm = shutil.which('npm')
    if not npm:
        raise SnapshotError('找不到 npm，无法安装依赖')
    pool_root = os.environ.get('REVIEW4_POOL_ROOT')
    with pool.deps_lock(slot_parent):
        if digest and pool_root:
            source = pool.find_clone_source(pool_root, slot_parent, digest)
            if source is not None and pool.clone_node_modules(source, wt):
                _write_install_log(log_path, '已从同池槽位克隆相同依赖的 node_modules，已跳过 npm ci。\n')
                _validate_after_install(snap)
                pool.write_deps_marker(slot_parent, digest)
                _preflight(snap)
                result = {'status': 'cloned', 'log': 'npm-ci.log'}
                snap.preflight['npm_install'] = result
                return result
        install_lease = pool.acquire_install_slot(pool_root) if pool_root else None
        try:
            return _run_npm_ci(snap, wt, log_path, npm, timeout,
                               pool, slot_parent, digest)
        finally:
            if install_lease is not None:
                install_lease.close()


def _run_npm_ci(snap: Snapshot, wt: Path, log_path, npm: str, timeout: int,
                pool, slot_parent, digest) -> dict:
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'wb') as log:
            isolated_review = bool(os.environ.get('REVIEW4_AUTOMATION_WORKTREE_PARENT'))
            proc = subprocess.Popen(
                [npm, 'ci', '--prefer-offline', '--no-audit', '--no-fund'],
                cwd=wt, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT,
                start_new_session=not isolated_review)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if isolated_review:
                    # The session leader removes any surviving npm children
                    # after this runner records its timeout failure.
                    log.write(b'npm ci timed out; terminating npm\n')
                    log.flush()
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    raise SnapshotError(f'npm ci 超时（{timeout} 秒），详见 npm-ci.log') from None
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise SnapshotError(f'npm ci 超时（{timeout} 秒），详见 npm-ci.log') from None
    except OSError as exc:
        raise SnapshotError('无法启动 npm ci，详见 npm-ci.log') from exc
    if code:
        raise SnapshotError(f'npm ci 失败（退出码 {code}），详见 npm-ci.log')
    _validate_after_install(snap)
    if digest:
        pool.write_deps_marker(slot_parent, digest)
    _preflight(snap)
    result = {'status': 'completed', 'log': 'npm-ci.log'}
    snap.preflight['npm_install'] = result
    return result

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
