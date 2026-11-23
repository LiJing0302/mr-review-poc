"""Worktree pool + stage semaphores for automated reviews.

Layout under ``<runs_root>/automation-worktrees/<project_id>/slots/``:

- ``resident-0..4`` — long-lived slots. Their ``node_modules`` survives
  between reviews; when the lockfile hash is unchanged the dependencies
  stage is skipped entirely (see snapshot.install_npm_dependencies).
- ``temp-0..4`` — overflow slots, cleaned up after each review.
- ``model-slots/model-0..4.lock`` — the model-stage semaphore: at most
  five reviewers call the model at once. Evidence collection (snapshot
  → dependencies → engine) is bounded by the slot count (10) instead.
- ``install-slots/install-0..1.lock`` — at most two ``npm ci`` runs at
  once; parallel installs only thrash CPU and bandwidth.

Every semaphore is a set of flock'ed files: a dead process releases its
slot automatically, no bookkeeping can leak. Slot assignment itself is
done by automation.dispatch (recorded on the job row); the worker then
holds the slot's lease flock for the whole review, exactly as before.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def resident_count() -> int:
    return _env_int("REVIEW4_POOL_RESIDENT", 5)


def temp_count() -> int:
    return _env_int("REVIEW4_POOL_TEMP", 5)


def model_count() -> int:
    return _env_int("REVIEW4_MODEL_SLOTS", 5)


def install_count() -> int:
    return _env_int("REVIEW4_INSTALL_SLOTS", 2)


def total_slots() -> int:
    return resident_count() + temp_count()


def pool_root(runs_root, project_id) -> Path:
    """Per-project slot directory (created 0o700, symlinks refused)."""
    path = Path(runs_root)
    for part in ("automation-worktrees", str(int(project_id)), "slots"):
        path = path / part
        if path.is_symlink():
            raise ValueError("自动评审 worktree 目录不能是符号链接")
        path.mkdir(mode=0o700, exist_ok=True)
        if not path.is_dir():
            raise ValueError("自动评审 worktree 目录无效")
    return path


def slot_dirs(root) -> list[tuple[str, Path]]:
    """All slots in preference order: residents first, then temps."""
    root = Path(root)
    out = [("resident", root / f"resident-{i}") for i in range(resident_count())]
    out += [("temp", root / f"temp-{i}") for i in range(temp_count())]
    return out


def _open_lock(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    return os.fdopen(fd, "a+")


def slot_is_free(slot_path) -> bool:
    """True when no worker currently holds this slot's lease."""
    fh = _open_lock(Path(slot_path) / ".review4-worktree.lock")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fh, fcntl.LOCK_UN)
        return True
    finally:
        fh.close()


class FileSlotLease:
    """One held flock slot; closing (or process death) releases it."""

    def __init__(self, fh, path, index):
        self._fh = fh
        self.path = path
        self.index = index

    def close(self):
        if self._fh is not None:
            try:
                self._fh.close()
            finally:
                self._fh = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _acquire_file_slot(directory: Path, prefix: str, count: int, *,
                       poll: float = 1.0, on_wait=None):
    """Block until one of ``count`` lock files in directory is ours.

    Polling (instead of a blocking flock on one file) keeps the wait
    observable: on_wait fires once when the first pass finds no slot.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    waited = False
    while True:
        for i in range(count):
            fh = _open_lock(directory / f"{prefix}-{i}.lock")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                continue
            return FileSlotLease(fh, directory / f"{prefix}-{i}.lock", i)
        if not waited and on_wait is not None:
            on_wait()
        waited = True
        time.sleep(poll)


def acquire_model_slot(root, *, on_wait=None) -> FileSlotLease:
    """Wait for a model-stage slot (max REVIEW4_MODEL_SLOTS reviewers)."""
    return _acquire_file_slot(Path(root) / "model-slots", "model",
                              model_count(), on_wait=on_wait)


def acquire_install_slot(root, *, on_wait=None) -> FileSlotLease:
    """Wait for an npm-ci slot (max REVIEW4_INSTALL_SLOTS installs)."""
    return _acquire_file_slot(Path(root) / "install-slots", "install",
                              install_count(), on_wait=on_wait)


def cleanup_temp_slot(repo, slot_path) -> None:
    """Drop a temp slot's worktree and deps marker (best effort).

    The slot directory and its lease lock stay: they are cheap, and
    removing a directory another process may be about to lock is racy.
    """
    slot = Path(slot_path)
    worktree = slot / "worktree"
    try:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove",
                        "--force", "--force", str(worktree)],
                       capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        pass
    shutil.rmtree(worktree, ignore_errors=True)
    try:
        (slot / ".review4-deps.json").unlink()
    except OSError:
        pass
    try:
        subprocess.run(["git", "-C", str(repo), "worktree", "prune"],
                       capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        pass


# ------------------------------------------------------- dependency cache

def _node_version() -> str:
    node = shutil.which("node")
    if not node:
        return ""
    try:
        out = subprocess.run([node, "--version"], capture_output=True,
                             text=True, timeout=30)
        return out.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def deps_hash(worktree) -> str | None:
    """Hash of everything that determines node_modules contents.

    lockfile bytes + package.json bytes + node version. None when the
    project has no npm lockfile (nothing to cache).
    """
    wt = Path(worktree)
    lock = None
    for name in ("package-lock.json", "npm-shrinkwrap.json"):
        if (wt / name).is_file():
            lock = wt / name
            break
    if lock is None or not (wt / "package.json").is_file():
        return None
    h = hashlib.sha256()
    h.update(lock.read_bytes())
    h.update(b"\0")
    h.update((wt / "package.json").read_bytes())
    h.update(b"\0")
    h.update(_node_version().encode("utf-8"))
    return h.hexdigest()


def read_deps_marker(slot_parent) -> str | None:
    try:
        data = json.loads((Path(slot_parent) / ".review4-deps.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("deps_hash") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def write_deps_marker(slot_parent, digest: str) -> None:
    path = Path(slot_parent) / ".review4-deps.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"deps_hash": digest}, fh)


def deps_lock(slot_parent):
    """Exclusive lock held while a slot's node_modules is being built.

    Cloners take a shared non-blocking lock on a candidate source: if
    the source is mid-install they skip it and run npm ci themselves.
    """
    fh = _open_lock(Path(slot_parent) / ".review4-deps.lock")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return FileSlotLease(fh, Path(slot_parent) / ".review4-deps.lock", 0)


def _source_readable(slot_parent) -> bool:
    fh = _open_lock(Path(slot_parent) / ".review4-deps.lock")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fh, fcntl.LOCK_UN)
        return True
    finally:
        fh.close()


def find_clone_source(root, own_slot_parent, digest: str):
    """Another slot in this pool whose node_modules matches digest."""
    own = os.path.realpath(own_slot_parent)
    for _kind, slot in slot_dirs(root):
        if os.path.realpath(slot) == own:
            continue
        if read_deps_marker(slot) != digest:
            continue
        if not (slot / "worktree" / "node_modules").is_dir():
            continue
        if not _source_readable(slot):
            continue
        return slot / "worktree"
    return None


def clone_node_modules(src_worktree, dst_worktree) -> bool:
    """Copy node_modules between slots, copy-on-write where possible.

    macOS APFS clone (cp -c) is near-instant; Linux reflink likewise.
    Falls back to a plain copy. Returns False when the copy failed.
    """
    src = Path(src_worktree) / "node_modules"
    dst = Path(dst_worktree) / "node_modules"
    if not src.is_dir():
        return False
    shutil.rmtree(dst, ignore_errors=True)
    if sys.platform == "darwin":
        cmd = ["cp", "-Rc", str(src), str(dst)]
    else:
        cmd = ["cp", "-R", "--reflink=auto", str(src), str(dst)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=1200)
        if proc.returncode == 0 and dst.is_dir():
            return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    shutil.rmtree(dst, ignore_errors=True)
    try:
        shutil.copytree(src, dst, symlinks=True)
    except (OSError, shutil.Error):
        shutil.rmtree(dst, ignore_errors=True)
        return False
    return dst.is_dir()
