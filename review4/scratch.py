"""Scratch space for review-4 runs (big-disk temp dirs).

Problem this solves: ``tempfile`` defaults to ``/tmp``, which in this
sandbox is a 512 MB tmpfs. A review-4 run puts the snapshot worktree
there (the worktree itself plus the codegraph index built inside it,
``.codegraph/codegraph.db``), so a large repo fills /tmp mid-run and
codegraph fails with "database or disk is full" (Qodo pilot, cal-2,
2026-11-13). The fix is one central decision point: every temp dir a
run creates lives under :func:`scratch_root`, which defaults to a
directory on the big disk (``~/.cache/review4/scratch``, /home/hatch
has ~135 GB free here) and can be overridden with
``REVIEW4_SCRATCH_DIR``.

Callers: ``review4.snapshot.create_snapshot`` (worktree parent),
``review4.runner.Runner.run`` (snapshot tempdir + ``TMPDIR`` for child
processes, so tools like codegraph/tsc/node spill there too),
``review4.modules.ast_changes`` (base-version file copies).
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

#: Env var overriding the scratch root (absolute or ~-expanded path).
SCRATCH_ENV_VAR = "REVIEW4_SCRATCH_DIR"

#: Minimum free space a run wants on the scratch filesystem (1 GiB).
#: A large-repo snapshot plus a codegraph index needs several hundred MB;
#: failing fast with a clear message beats a mid-run "disk is full".
MIN_FREE_BYTES = 1 * 1024 * 1024 * 1024


def scratch_root() -> Path:
    """Return the scratch root, creating it. Env override wins."""
    override = os.environ.get(SCRATCH_ENV_VAR)
    root = Path(override).expanduser() if override else (
        Path.home() / ".cache" / "review4" / "scratch")
    root.mkdir(parents=True, exist_ok=True)
    return root


def scratch_free_bytes(root: Path | str | None = None) -> int:
    """Free bytes on the filesystem holding the scratch root."""
    return shutil.disk_usage(str(root or scratch_root())).free


def require_scratch_space(min_free_bytes: int = MIN_FREE_BYTES,
                          root: Path | str | None = None) -> Path:
    """Return the scratch root, or raise a clear error when it is too full.

    Raises RuntimeError naming the directory and the free space, so a
    failure here reads as "point REVIEW4_SCRATCH_DIR at a bigger disk",
    not as a cryptic tool error halfway through a run.
    """
    root_path = Path(root) if root is not None else scratch_root()
    free = shutil.disk_usage(str(root_path)).free
    if free < min_free_bytes:
        raise RuntimeError(
            f"scratch dir {root_path} has only {free / 1024 / 1024:.0f} MB free, "
            f"need at least {min_free_bytes / 1024 / 1024:.0f} MB; "
            f"set {SCRATCH_ENV_VAR} to a directory on a bigger disk")
    return root_path
