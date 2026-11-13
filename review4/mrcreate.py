"""Resolve base/head SHAs for a dashboard-created MR review.

Two creation modes (see review4.serve ``POST /api/runs``):

* merge mode: the user pastes a merge commit SHA (or the whole
  "merge xxx into xxxx ..." line — the first 40-hex string is
  extracted). head = ``<merge>^2``, base = ``merge-base <merge>^1
  <merge>^2`` — the agreed derivation for an already-merged MR.
* base_head mode: the user supplies base and head SHAs directly.

All git calls go through argv (never shell=True). SHAs are validated
(40 hex chars) before any git call, and every failure raises an
error whose message is already in Chinese, so the dashboard can show
it verbatim. No network, no model calls, no secrets here.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

_SHA_RE = re.compile(r"\b[0-9a-fA-F]{40}\b")
_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

GIT_TIMEOUT = 60


class NotMergeCommitError(ValueError):
    """The given commit has no second parent (not a merge commit)."""


def extract_sha(text: str | None) -> str | None:
    """First 40-hex string in the pasted text, lowercased, or None."""
    if not isinstance(text, str):
        return None
    match = _SHA_RE.search(text)
    return match.group(0).lower() if match else None


def validate_sha(value, name: str = "SHA") -> str:
    """A 40-hex commit SHA (lowercased), or ValueError with a Chinese message."""
    text = value.strip() if isinstance(value, str) else ""
    if not _FULL_SHA_RE.match(text):
        shown = text[:60] + ("…" if len(text) > 60 else "")
        raise ValueError(f"{name}不是 40 位十六进制提交 SHA：{shown!r}")
    return text.lower()


def run_git(repo, args: list[str], timeout: int = GIT_TIMEOUT) -> str:
    """Run ``git -C <repo> <args>`` (argv only). Returns stripped stdout.

    Raises RuntimeError with a Chinese message on missing git, timeout,
    or a non-zero exit (stderr snippet included).
    """
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("找不到 git 命令，请先安装 git")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {' '.join(args)} 超时（{timeout} 秒）")
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:300]
        raise RuntimeError(f"git {' '.join(args)} 失败：{detail or '未知错误'}")
    return proc.stdout.strip()


def ensure_git_repo(repo) -> Path:
    """The repo path exists and is a git repo; returns it as a Path."""
    path = Path(repo).expanduser() if isinstance(repo, (str, Path)) else Path("")
    if not path.is_dir():
        raise RuntimeError(f"仓库路径不存在：{path}")
    try:
        run_git(path, ["rev-parse", "--git-dir"])
    except RuntimeError as exc:
        raise RuntimeError(f"{path} 不是 git 仓库（{exc})")
    return path


def ensure_commit(repo, sha: str) -> None:
    """The SHA names a commit in the repo, or ValueError."""
    try:
        run_git(repo, ["cat-file", "-e", f"{sha}^{{commit}}"])
    except RuntimeError:
        raise ValueError(f"提交 {sha} 在仓库里不存在")


def resolve_merge(repo, merge_sha: str) -> tuple[str, str]:
    """(base, head) for a merged MR's merge commit.

    head = ``<merge>^2`` (the merged branch tip), base =
    ``merge-base <merge>^1 <merge>^2`` (the fork point). Raises
    NotMergeCommitError when the commit has no second parent.
    """
    sha = validate_sha(merge_sha, "merge SHA")
    path = ensure_git_repo(repo)
    ensure_commit(path, sha)
    try:
        head = run_git(path, ["rev-parse", f"{sha}^2"])
    except RuntimeError:
        raise NotMergeCommitError(
            "该提交不是合并提交（没有第二父提交），请用 base+head 模式创建")
    base = run_git(path, ["merge-base", f"{sha}^1", f"{sha}^2"])
    return validate_sha(base, "base SHA"), validate_sha(head, "head SHA")


def resolve_base_head(repo, base: str, head: str) -> tuple[str, str]:
    """(base, head) from two user-supplied SHAs, validated to exist."""
    base_sha = validate_sha(base, "base SHA")
    head_sha = validate_sha(head, "head SHA")
    path = ensure_git_repo(repo)
    ensure_commit(path, base_sha)
    ensure_commit(path, head_sha)
    return base_sha, head_sha
