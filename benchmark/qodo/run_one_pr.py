#!/usr/bin/env python3
"""Qodo pilot driver: run review-4 end-to-end on ONE cal.com PR.

Usage (from ~/workspace/mr-review-poc-impl, key loaded in env):
    set -a; . ./.env.review4-test; set +a
    python3 benchmark/qodo/run_one_pr.py <N>
        [--provider suoxie --model gpt-6.1-terra]
        [--models-config models.test.json]
        [--retry-reviewer]

--retry-reviewer re-runs only the Reviewer (+ Assembler) against the
existing runs/cal-<N>/report.json: the fact engine (~6 min on cal.com)
is skipped. A fresh snapshot is still built (spot checks read the
worktree), so the repo is still rebuilt when missing. Without the flag
(or without an existing report.json) the full pipeline runs.
--runs-dir <dir> puts this PR's work under <dir>/cal-<N>/ instead of
runs/cal-<N>/; the dashboard passes one dir per model
(runs/<model-key>/), the CLI default keeps the historical layout.
Defaults preserve the original behaviour (amd-test / DeepSeek-V4-Flash).

Steps: fetch PR meta (gh_api) -> download .diff -> build a local temp
git repo from the base tarball (codeload) + git apply diff -> install
tool-level node_modules (typescript/eslint/codegraph) -> run review4
via trigger.run_review -> write runs/cal-<N>/meta.json.

Idempotent: every step is cached on disk and skipped on re-run.
Never prints or logs the API key (it only travels via env var).
"""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

IMPL = Path(__file__).resolve().parents[2]
QODO = IMPL / "benchmark" / "qodo"
TOOLS = QODO / "tools"
GH_API = "/home/hatch/workspace/custom-connectors/custom.github/bin/gh_api.py"
# Shared bare repo (blobless clone) of cal.com: every PR's worktree is
# built from it, so a new PR only fetches the blobs that differ from
# the trees already seeded, instead of a fresh 257MB tarball per PR.
CAL_REPO_URL = "https://github.com/agentic-review-benchmarks/cal.com.git"


def _shared_paths():
    """(dir, repo) for the shared bare clone, derived from QODO so
    tests can redirect it by patching the module's QODO."""
    shared_dir = QODO / "shared"
    return shared_dir, shared_dir / "cal.com.git"


def _default_models():
    """默认 provider/model/配置：沙箱用 models.test.json + amd-test；
    Mac 上只有 examples/models.json，默认走 suoxie / gpt-6.1-terra。
    显式 --provider/--model/--models-config 永远优先。"""
    if (IMPL / "models.test.json").exists():
        return "amd-test", "DeepSeek-V4-Flash", str(IMPL / "models.test.json")
    return "suoxie", "gpt-6.1-terra", str(IMPL / "examples" / "models.json")


def _pr_meta_cmd(n):
    """取 PR meta：沙箱走原来的 gh_api.py；没有它时（Mac）用 gh CLI。"""
    if os.path.exists(GH_API):
        return [GH_API, "GET", f"/repos/agentic-review-benchmarks/cal.com/pulls/{n}"]
    return ["gh", "api", f"repos/agentic-review-benchmarks/cal.com/pulls/{n}"]


def _sleep(delay_s: float) -> None:
    """Retry delay (module attribute so tests can replace it)."""
    time.sleep(delay_s)


_PR_META_ATTEMPTS = 3
_PR_META_RETRY_DELAY_S = 5
# Tokens that mark a PR-meta failure as retryable (network-class) vs
# permanent (no such PR / bad credentials: retrying cannot help).
_RETRYABLE_PR_META_TOKENS = ("eof", "timeout", "timed out", "connection",
                             "reset by peer", "temporary failure",
                             "502", "503", "504", "500")
_NON_RETRYABLE_PR_META_TOKENS = ("404", "401", "403")


def _is_retryable_pr_meta_error(exc: Exception) -> bool:
    """True only for network-class failures of the PR-meta fetch.

    The 2026-11-14 cal-2 failure was ``gh api ... failed rc=1: Get
    "https://api.github.com/...": EOF`` -- a transient network cut, not
    an account problem. A 404 (no such PR) or 401/403 (auth) fails the
    same way every time, so retrying only burns minutes.
    """
    if isinstance(exc, subprocess.TimeoutExpired):
        return True
    msg = str(exc).lower()
    if any(t in msg for t in _NON_RETRYABLE_PR_META_TOKENS):
        return False
    return any(t in msg for t in _RETRYABLE_PR_META_TOKENS)


def _fetch_pr_meta(n: int) -> dict:
    """Fetch one PR's meta (base/head SHA, file stats), retrying network
    failures up to ``_PR_META_ATTEMPTS`` times with a delay between
    attempts. Permanent failures raise immediately."""
    last_exc: Exception | None = None
    for attempt in range(1, _PR_META_ATTEMPTS + 1):
        try:
            out = run(_pr_meta_cmd(n), timeout=120).stdout
            return json.loads(out)
        except Exception as e:  # noqa: BLE001 - classified below
            last_exc = e
            if not _is_retryable_pr_meta_error(e) or attempt == _PR_META_ATTEMPTS:
                raise
            log(f"pr-meta attempt {attempt}/{_PR_META_ATTEMPTS} failed "
                f"({str(e)[:120]}), retrying in {_PR_META_RETRY_DELAY_S}s…")
            _sleep(_PR_META_RETRY_DELAY_S)
    raise last_exc  # pragma: no cover - loop always raises or returns


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def ensure_tools():
    """Tool-level node_modules live OUTSIDE any repo (cal.com uses pnpm
    workspace: protocol, so npm install inside it fails). Pinned versions:
    typescript 5.9.x (ts_ast.js needs ts.ScriptTarget.Latest, gone in TS 7),
    eslint 9.x, codegraph 1.6.2. Returns {name: version}."""
    marker = TOOLS / ".installed"
    if not marker.exists():
        TOOLS.mkdir(parents=True, exist_ok=True)
        run(["npm", "init", "-y"], cwd=TOOLS, timeout=120, check=False)
        proc = run(["npm", "install", "typescript@5.9.3", "eslint@9.39.5",
                    "@colbymchenry/codegraph@1.6.2"],
                   cwd=TOOLS, timeout=900, check=False)
        if proc.returncode != 0:
            raise RuntimeError("tools npm install failed: "
                               + (proc.stdout + proc.stderr)[-1000:])
        marker.write_text("ok")
    versions = {}
    for name, pkg in (("typescript", "typescript"), ("eslint", "eslint"),
                      ("codegraph", "@colbymchenry/codegraph")):
        p = TOOLS / "node_modules" / pkg / "package.json"
        versions[name] = json.loads(p.read_text())["version"] if p.exists() else None
    os.environ["PATH"] = str(TOOLS / "node_modules" / ".bin") + ":" + os.environ["PATH"]
    return versions


def cleanup_temp(work):
    """Delete only the throwaway build dirs; keep repo + tarball for reuse.

    Re-running a PR used to re-download the 257MB base tarball because the
    old cleanup deleted repo + tarball after every run (2026-11-14 user
    decision: keep both). The tarball is validated before reuse
    (``_tarball_ok``) and the repo is validated before reuse
    (``_repo_fully_built``), so a stale partial can never slip through.
    """
    import shutil
    for name in ("base.tar.gz.part", "extract"):
        p = work / name
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=True)


def _repo_fully_built(repo, base_sha, head_sha):
    """True only if repo is a complete build for this PR and clean.

    Two shapes are accepted: the legacy tarball build (exactly two
    synthetic commits, "base <base>" then "head <head>") and the shared
    worktree build (HEAD is "head <head>" on top of the REAL base
    commit). A run killed between ``git apply`` and the head commit
    fails both shapes, so the reuse branch never reads the wrong SHAs.
    Untracked files are ignored (the node_modules symlink lives here).
    """
    if not (repo / ".git").exists():
        return False
    try:
        msgs = subprocess.run(
            ["git", "-C", str(repo), "log", "--format=%s", "-2"],
            capture_output=True, text=True, timeout=60)
        if msgs.returncode != 0:
            return False
        lines = msgs.stdout.splitlines()
        if lines == [f"head {head_sha}", f"base {base_sha}"]:
            pass  # legacy tarball build
        elif lines and lines[0] == f"head {head_sha}":
            parent = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD~1"],
                capture_output=True, text=True, timeout=60)
            if parent.returncode != 0 or parent.stdout.strip() != base_sha:
                return False
        else:
            return False
        st = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain",
             "--untracked-files=no"],
            capture_output=True, text=True, timeout=60)
        return st.returncode == 0 and st.stdout.strip() == ""
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Shared repo (one bare blobless clone for all PRs)
# ---------------------------------------------------------------------------

def _git_origin_candidates():
    """Remote URLs for the shared clone: through the configured mirror
    (gh-proxy style prefix) when one is set, direct to GitHub otherwise.
    The mirror is tried first; a failure falls through to the next."""
    mirror = os.environ.get("REVIEW4_TARBALL_MIRROR",
                            "https://mirror.ghproxy.com").strip()
    urls = []
    if mirror:
        urls.append(mirror.rstrip("/") + "/" + CAL_REPO_URL)
    urls.append(CAL_REPO_URL)
    return urls


def _pack_bytes(shared):
    """Bytes of in-flight pack files in a repo (git writes tmp_pack_*
    while receiving). 0 when nothing is being received."""
    total = 0
    try:
        for p in (Path(shared) / "objects" / "pack").glob("tmp_pack_*"):
            try:
                total += p.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def _watch_pack_growth(shared, stop, label, interval=15):
    """Every `interval` seconds log how much the shared repo's in-flight
    pack has grown (same shape as the tarball heartbeat): MB received
    + average KB/s. Silent until the first bytes arrive."""
    t0 = time.monotonic()
    while not stop.wait(interval):
        mb = _pack_bytes(shared) / 1e6
        if mb <= 0:
            continue
        el = time.monotonic() - t0
        log(f"{label}… {mb:.1f} MB in {el:.0f}s "
            f"({mb / max(el, 1) * 1000:.0f} KB/s)")


def _shared_has_commit(shared, sha):
    try:
        p = subprocess.run(
            ["git", "-C", str(shared), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True, timeout=60)
        return p.returncode == 0
    except Exception:
        return False


def _find_seed_tarball(runs_dir=None):
    """A complete base tarball from any earlier PR run, newest first,
    with that PR's base SHA (from its pr.json). The tarball is a git
    archive of its base commit, so its tree IS that commit's tree.

    Looks in runs_dir first (this model's runs), then in the sibling
    model directories and the legacy runs/cal-*/ (any model may already
    have downloaded the tarball; the seed only needs the blobs).
    """
    runs_dir = Path(runs_dir) if runs_dir else QODO / "runs"
    seen = set()
    cands = []
    for pat in (runs_dir.glob("cal-*/base.tar.gz"),
                (QODO / "runs").glob("cal-*/base.tar.gz"),
                runs_dir.parent.glob("*/cal-*/base.tar.gz")):
        for p in pat:
            if p not in seen:
                seen.add(p)
                cands.append(p)
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in cands:
        if not _tarball_ok(p):
            continue
        base_sha = None
        try:
            base_sha = json.loads((p.parent / "pr.json").read_text())["base_sha"]
        except Exception:
            pass
        return p, base_sha
    return None, None


def _seed_shared_from_tarball(shared, tarball, base_sha):
    """Push one downloaded tarball's blobs into the shared repo.

    Extract, commit the tree, push it to the shared bare repo: after
    this, every blob of that base tree is available locally, so the
    next worktree checkout only fetches the blobs that differ.
    Best effort: any failure just logs; correctness never depends on
    the seed (the checkout fetches what it needs from the origin).
    Returns True when the seeded tree equals the real base tree.
    """
    tmp = Path(tempfile.mkdtemp(prefix="seed-"))
    try:
        with tarfile.open(tarball) as tf:
            tf.extractall(tmp, filter="data")
        # Codeload tarballs wrap everything in one top dir
        # (cal.com-<sha>/); a plain git archive does not.
        entries = list(tmp.iterdir())
        inner = entries[0] if len(entries) == 1 and entries[0].is_dir() else tmp
        run(["git", "init", "-q"], cwd=inner)
        run(["git", "add", "-A"], cwd=inner, timeout=900)
        run(["git", "-c", "user.email=pilot@example.com",
             "-c", "user.name=pilot", "commit", "-qm",
             f"seed {base_sha or tarball.parent.name}"], cwd=inner)
        branch = f"seed-{(base_sha or 'unknown')[:12]}"
        run(["git", "push", "-q", str(shared), f"HEAD:refs/heads/{branch}"],
            cwd=inner, timeout=900)
        if not base_sha:
            return False
        tree_seed = run(["git", "rev-parse", "HEAD^{tree}"],
                        cwd=inner).stdout.strip()
        tree_real = run(["git", "-C", str(shared), "rev-parse",
                         f"{base_sha}^{{tree}}"]).stdout.strip()
        return tree_seed == tree_real
    except Exception as e:  # noqa: BLE001 - seed is best effort
        log(f"seed shared repo from tarball failed: {str(e)[:200]}")
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _seed_shared(shared, runs_dir=None):
    """Seed the shared repo from any already-downloaded tarball."""
    tarball, base_sha = _find_seed_tarball(runs_dir)
    if tarball is None:
        return False
    log(f"seeding shared repo from {tarball.parent.name}/base.tar.gz…")
    ok = _seed_shared_from_tarball(shared, tarball, base_sha)
    log(f"shared repo seed {'matches base tree' if ok else 'done (tree differs, still useful)'}")
    return ok


def _ensure_shared_repo(runs_dir=None):
    """Create (once) the shared bare blobless clone of cal.com.

    Returns the path, or None when cloning failed (caller falls back
    to the tarball path). A bare blobless clone holds every commit +
    tree (~33MB) but no file blobs; blobs arrive on demand when a
    worktree checks out a base. Right after cloning, seed it from any
    already-downloaded tarball so the first new PR only fetches the
    delta instead of a whole tree.
    """
    shared_dir, shared_repo = _shared_paths()
    if (shared_repo / "HEAD").exists():
        try:
            p = subprocess.run(["git", "-C", str(shared_repo), "rev-parse",
                                "--git-dir"], capture_output=True, timeout=60)
            if p.returncode == 0:
                return shared_repo
        except Exception:
            pass
        log("shared repo looks corrupt, rebuilding it")
        shutil.rmtree(shared_repo, ignore_errors=True)
    shared_dir.mkdir(parents=True, exist_ok=True)
    for url in _git_origin_candidates():
        stop = threading.Event()
        watcher = threading.Thread(target=_watch_pack_growth,
                                   args=(shared_repo, stop, "cloning shared repo"),
                                   daemon=True)
        watcher.start()
        try:
            run(["git", "clone", "--bare", "--filter=blob:none",
                 url, str(shared_repo)], timeout=900)
            log(f"shared repo cloned from {url.split('/')[2]}")
            _seed_shared(shared_repo, runs_dir)
            return shared_repo
        except Exception as e:  # noqa: BLE001 - try the next candidate
            log(f"shared repo clone failed from {url.split('/')[2]}: {str(e)[:200]}")
            shutil.rmtree(shared_repo, ignore_errors=True)
        finally:
            stop.set()
    return None


def _remove_worktree(shared, repo):
    """Remove a linked worktree (or a plain dir) without leaving stale
    metadata in the shared repo."""
    if (repo / ".git").is_file() and shared is not None:
        run(["git", "-C", str(shared), "worktree", "remove", "--force",
             str(repo)], timeout=120, check=False)
    shutil.rmtree(repo, ignore_errors=True)


def _build_repo_from_shared(shared, repo, base_sha, head_sha, diff_path):
    """Check out the real base commit as a linked worktree, apply the
    diff, commit as head. Returns (local_base, local_head). Raises on
    failure (caller falls back to the tarball path). The checkout
    lazily fetches blobs that differ from the seeded tree; the watcher
    logs its speed the same way the clone and tarball downloads do."""
    stop = threading.Event()
    watcher = threading.Thread(target=_watch_pack_growth,
                               args=(shared, stop,
                                     "checking out base (fetching blobs)"),
                               daemon=True)
    watcher.start()
    try:
        run(["git", "-C", str(shared), "worktree", "add", "--detach",
             str(repo), base_sha], timeout=900)
    finally:
        stop.set()
    applied = run(["git", "apply", str(diff_path)], cwd=repo, check=False)
    if applied.returncode != 0:
        raise RuntimeError("git apply failed: "
                           + (applied.stdout + applied.stderr)[-2000:])
    run(["git", "add", "-A"], cwd=repo, timeout=900)
    run(["git", "-c", "user.email=pilot@example.com",
         "-c", "user.name=pilot", "commit", "-qm", f"head {head_sha}"],
        cwd=repo)
    local_base = run(["git", "rev-parse", "HEAD~1"], cwd=repo).stdout.strip()
    local_head = run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
    if local_base != base_sha:
        raise RuntimeError(f"worktree HEAD~1 {local_base[:12]} != base {base_sha[:12]}")
    return local_base, local_head


def _try_shared_build(shared, repo, base_sha, head_sha, diff_path):
    """Build the PR repo as a linked worktree of the shared clone.
    Returns (local_base, local_head), or None when the shared path
    can't do it (caller falls back to the tarball build). Never raises."""
    if shared is None:
        return None
    if not _shared_has_commit(shared, base_sha):
        try:
            run(["git", "-C", str(shared), "fetch", "--filter=blob:none",
                 "origin"], timeout=600)
        except Exception as e:  # noqa: BLE001 - fall back below
            log(f"shared repo fetch failed: {str(e)[:200]}")
        if not _shared_has_commit(shared, base_sha):
            log(f"base {base_sha[:12]} not in shared repo; falling back to tarball")
            return None
    try:
        return _build_repo_from_shared(shared, repo, base_sha, head_sha, diff_path)
    except Exception as e:  # noqa: BLE001 - fall back to tarball
        log(f"shared worktree build failed: {str(e)[:300]}; falling back to tarball")
        _remove_worktree(shared, repo)
        return None


def _push_built_to_shared(shared, repo, base_sha):
    """Best-effort: after a tarball build, push its objects into the
    shared repo so the next PR's checkout only fetches the delta."""
    if shared is None:
        return
    try:
        run(["git", "-C", str(repo), "push", "-q", str(shared),
             f"HEAD:refs/heads/seed-{base_sha[:12]}"], timeout=900)
    except Exception as e:  # noqa: BLE001 - seed is best effort
        log(f"seed shared repo from built repo failed: {str(e)[:200]}")


def run(cmd, cwd=None, timeout=600, check=True):
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, cmd))} failed rc={proc.returncode}: "
                           f"{proc.stdout[-500:]} {proc.stderr[-500:]}")
    return proc


def _tarball_ok(path):
    """True only if the whole gzip stream decompresses (catches truncation).

    A truncated tarball still opens fine; only a full member read reaches
    the missing end-of-stream marker, so getmembers() is the check.
    """
    try:
        with tarfile.open(path, "r:gz") as tf:
            tf.getmembers()
        return True
    except Exception:
        return False


def _tarball_urls(sha):
    """Candidate download URLs for the base tarball, mirror first.

    The mirror (a ghproxy-style host that prefixes the full upstream URL)
    is meant to be fast from China, where codeload.github.com crawls
    (~4KB/s seen on Mac 2026-11-14 even after switching proxy nodes).
    ``REVIEW4_TARBALL_MIRROR`` overrides the mirror prefix; set it to an
    empty string to disable the mirror. codeload is always the fallback.
    """
    codeload = (f"https://codeload.github.com/agentic-review-benchmarks/"
                f"cal.com/tar.gz/{sha}")
    mirror = os.environ.get("REVIEW4_TARBALL_MIRROR",
                            "https://mirror.ghproxy.com").strip()
    if not mirror:
        return [codeload]
    return [f"{mirror.rstrip('/')}/{codeload}", codeload]


def _download_tarball(urls, dest, timeout=900):
    """Download to a temp file and rename into place only on success.

    Tries each URL in order (mirror first, codeload as fallback): a failed
    download or a failed integrity check deletes the temp file and moves
    on to the next source instead of failing the run.

    Never write directly to dest: an interrupted download (or a curl that
    exits 0 on a short file) must not leave a partial file that the next
    run mistakes for a complete tarball. Seen 2026-11-14 on Mac: a 6.3MB
    partial of the 257MB cal.com tarball was reused by existence check
    only and died in extractall with EOFError.

    Logs progress so a slow download is visible instead of silent: a start
    line per source (with whether a proxy is configured, which decides
    the speed), a heartbeat every 15s (MB downloaded + KB/s), and a
    completion line naming the source that served it.
    """
    if isinstance(urls, str):
        urls = [urls]
    tmp = dest.with_name(dest.name + ".part")
    proxy = "on" if (os.environ.get("https_proxy")
                     or os.environ.get("HTTPS_PROXY")) else "off"
    errors = []
    for i, url in enumerate(urls):
        host = url.split("/")[2]
        last = i == len(urls) - 1
        log(f"downloading tarball from {host}… (proxy={proxy}, curl timeout {timeout}s)")
        t0 = time.monotonic()
        stop = threading.Event()

        def _watch():
            while not stop.wait(15):
                if tmp.exists():
                    mb = tmp.stat().st_size / 1e6
                    el = time.monotonic() - t0
                    log(f"downloading tarball… {mb:.1f} MB in {el:.0f}s "
                        f"({mb / max(el, 1) * 1000:.0f} KB/s)")

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        try:
            run(["curl", "-sL", "--retry", "2", "--retry-all-errors",
                 url, "-o", str(tmp)], timeout=timeout)
        except Exception as e:
            tmp.unlink(missing_ok=True)
            errors.append(f"{host}: {e}")
            if not last:
                log(f"tarball download failed from {host}, trying next source…")
            continue
        finally:
            stop.set()
        if not _tarball_ok(tmp):
            tmp.unlink(missing_ok=True)
            errors.append(f"{host}: integrity check failed")
            if not last:
                log(f"tarball from {host} failed integrity check, trying next source…")
            continue
        os.replace(tmp, dest)
        mb = dest.stat().st_size / 1e6
        el = time.monotonic() - t0
        log(f"tarball {mb:.1f} MB downloaded from {host} in {el:.0f}s "
            f"({mb / max(el, 1) * 1000:.0f} KB/s)")
        return
    raise RuntimeError(
        "tarball download failed from all sources: " + "; ".join(errors))


def retry_reviewer_only(work, repo, base, head, diff_text, reviewer, assembler):
    """Re-run only Reviewer + Assembler against an existing report.json.

    The fact engine is skipped: the report (e.g. cal-2's 634 items) is
    reused as-is. A fresh snapshot is still needed because spot checks
    read the worktree, so this costs a repo rebuild (when missing) +
    snapshot, but saves the ~6 min engine stage. Writes review.json and
    a small run.json; returns (review_dict, record_dict).
    """
    import shutil

    from review4 import schemas
    from review4.diffparse import parse_diff
    from review4.report import get_report_page
    from review4.runner import (real_snapshot_fn, review_with_batches,
                               run_spot_check, snapshot_manifest)
    from review4.snapshot import remove_snapshot

    sys.path.insert(0, str(IMPL))
    import runtime  # noqa: E402  (repo-root helper: atomic json write)

    report = json.loads((work / "report.json").read_text())
    packet = parse_diff(diff_text)
    snap_parent = work / "snapshot"
    shutil.rmtree(snap_parent, ignore_errors=True)  # stale dir breaks worktree add
    snap_parent.mkdir(parents=True, exist_ok=True)
    snap = real_snapshot_fn(repo=repo, base=base, head=head,
                            snapshot_dir=snap_parent)
    record = {"mode": "retry-reviewer",
              "snapshot": snapshot_manifest(snap), "stages": []}
    try:
        snap_dir = snap.worktree_path
        reviewer.get_page = (
            lambda page, _r=report: get_report_page(_r, page, 20))
        reviewer.spot_check = (
            lambda req, _d=snap_dir: run_spot_check(_d, req))
        t1 = time.monotonic()
        review, batches = review_with_batches(
            reviewer, diff_text=diff_text, report=report, packet=packet,
            mr_description=None, batches_dir=work / "batches")
        record["batches"] = batches
        record["stages"].append({"name": "reviewer", "status": "completed",
                                 "ms": int((time.monotonic() - t1) * 1000)})
        assembled, actions = assembler.assemble(
            report, review, packet.hunk_refs())
        assembled = (assembled.to_dict() if hasattr(assembled, "to_dict")
                     else dict(assembled))
        record["stages"].append({"name": "assembler", "status": "completed",
                                 "ms": 0})
        errors = schemas.validate_review(assembled, report)
        record["verification"] = {"review_validation": errors,
                                  "assembler_actions": actions}
        record["model_requests"] = [dict(x) for x in
                                    getattr(reviewer, "model_request_log", [])]
        record["spot_checks"] = [dict(x) for x in
                                 getattr(reviewer, "spot_check_log", [])]
        runtime.write_json(work / "review.json", assembled)
        runtime.write_json(work / "run.json", record)
        return assembled, record
    finally:
        try:
            remove_snapshot(snap)
        except Exception:
            pass
        shutil.rmtree(snap_parent, ignore_errors=True)


def main():
    argv = sys.argv[1:]
    n = int(argv[0])
    provider, model, models_config = _default_models()
    retry_reviewer = False
    no_archive = False
    runs_dir = QODO / "runs"
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--provider":
            provider = argv[i + 1]; i += 2
        elif a == "--model":
            model = argv[i + 1]; i += 2
        elif a == "--models-config":
            models_config = argv[i + 1]; i += 2
        elif a == "--runs-dir":
            # The dashboard passes one runs dir per model
            # (runs/<model-key>/); the CLI default keeps the historical
            # runs/cal-<N>/ layout.
            runs_dir = Path(argv[i + 1]); i += 2
        elif a == "--retry-reviewer":
            retry_reviewer = True; i += 1
        elif a == "--no-archive":
            # The dashboard already archived before spawning us; archiving
            # again would create a duplicate history dir (and catch
            # bench.log after the spawn truncated it to empty).
            no_archive = True; i += 1
        else:
            raise SystemExit(f"unknown arg {a!r}")
    work = runs_dir / f"cal-{n}"
    work.mkdir(parents=True, exist_ok=True)
    # Archive the previous run's results before this run overwrites them
    # (bench.log is truncated on spawn, meta.json on every run). Covers
    # the CLI/batch path; the dashboard path archives in bench.py and
    # passes --no-archive.
    sys.path.insert(0, str(IMPL))
    import runtime
    if not no_archive:
        runtime.archive_previous_run(work)
    meta_path = work / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {"pr": n}
    t_all = time.monotonic()

    def save_meta():
        meta["elapsed_s"] = round(time.monotonic() - t_all, 1)
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1))

    try:
        # --- ground truth (from local subset; never re-downloaded) ---
        subs = json.load(open(QODO / "ts_subset.json"))
        entry = next(s for s in subs
                     if s.get("repo") == "cal.com"
                     and s["pr_url_to_review"].rstrip("/").endswith(f"/pull/{n}"))
        (work / "gt.json").write_text(json.dumps(entry["issues"], ensure_ascii=False, indent=1))
        meta["gt_count"] = len(entry["issues"])
        meta["pr_url"] = entry["pr_url_to_review"]

        # --- PR meta via gh_api ---
        pr_json = work / "pr.json"
        if not pr_json.exists():
            d = _fetch_pr_meta(n)
            pr_json.write_text(json.dumps(
                {"base_sha": d["base"]["sha"], "head_sha": d["head"]["sha"],
                 "changed_files": d.get("changed_files"),
                 "additions": d.get("additions"), "deletions": d.get("deletions")},
                indent=1))
        pr = json.loads(pr_json.read_text())
        meta.update({k: pr[k] for k in ("base_sha", "head_sha", "changed_files",
                                        "additions", "deletions")})
        log(f"PR#{n} base={pr['base_sha'][:12]} head={pr['head_sha'][:12]} "
            f"files={pr['changed_files']} +{pr['additions']}/-{pr['deletions']}")

        # --- diff ---
        diff_path = work / "pr.diff"
        if not diff_path.exists() or not diff_path.read_text(errors="replace").startswith("diff --git"):
            log("downloading diff…")
            run(["curl", "-sL",
                 f"https://github.com/agentic-review-benchmarks/cal.com/pull/{n}.diff",
                 "-o", str(diff_path)], timeout=300)
        assert diff_path.read_text(errors="replace").startswith("diff --git"), "bad diff download"
        meta["diff_lines"] = sum(1 for _ in open(diff_path))

        # --- local repo: shared worktree first, tarball as fallback ---
        # A new PR used to need its own 257MB base tarball even though
        # neighbouring cal.com bases share ~all files. Now all PRs build
        # a linked worktree off one shared bare blobless clone, seeded
        # from any already-downloaded tarball; only the blobs that differ
        # from the seeded tree are fetched. The tarball path stays as
        # fallback (and its built repo then seeds the shared clone).
        repo = work / "repo"
        # A crashed run can leave a half-built repo (e.g. killed between
        # `git apply` and the head commit); never trust existence alone.
        # The repo + tarball are kept after a run (2026-11-14), so re-runs
        # reuse them instead of re-downloading the 257MB tarball.
        if not _repo_fully_built(repo, pr["base_sha"], pr["head_sha"]):
            if (repo / ".git").is_file():
                _remove_worktree(_shared_paths()[1], repo)
            else:
                shutil.rmtree(repo, ignore_errors=True)
        if not (repo / ".git").exists():
            t0 = time.monotonic()
            shared = _ensure_shared_repo(runs_dir)
            built = _try_shared_build(shared, repo, pr["base_sha"],
                                      pr["head_sha"], diff_path)
            if built is not None:
                local_base, local_head = built
                log("repo built from shared clone (no tarball download)")
            else:
                tarball = work / "base.tar.gz"
                if tarball.exists() and not _tarball_ok(tarball):
                    # Stale partial from an interrupted earlier run: never
                    # trust existence alone (same class of bug as the repo
                    # guard above). Drop it and re-download.
                    log("tarball incomplete/corrupt, re-downloading")
                    tarball.unlink()
                if not tarball.exists():
                    _download_tarball(_tarball_urls(pr["base_sha"]), tarball)
                meta["tarball_bytes"] = tarball.stat().st_size
                log("extracting tarball…")
                extract_dir = work / "extract"
                extract_dir.mkdir(exist_ok=True)
                with tarfile.open(tarball) as tf:
                    tf.extractall(extract_dir, filter="data")
                inner = next(extract_dir.iterdir())
                inner.rename(repo)
                extract_dir.rmdir()
                log("building repo (git init/add/commit, git apply)…")
                run(["git", "init", "-q"], cwd=repo)
                run(["git", "config", "user.email", "pilot@example.com"], cwd=repo)
                run(["git", "config", "user.name", "pilot"], cwd=repo)
                run(["git", "add", "-A"], cwd=repo, timeout=900)
                run(["git", "commit", "-qm", f"base {pr['base_sha']}"], cwd=repo)
                base_local = run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
                applied = run(["git", "apply", str(diff_path)], cwd=repo, check=False)
                if applied.returncode != 0:
                    meta["stage"] = "git_apply_failed"
                    meta["error"] = (applied.stdout + applied.stderr)[-2000:]
                    save_meta()
                    cleanup_temp(work)
                    log("git apply FAILED; stopping this PR")
                    return 1
                run(["git", "add", "-A"], cwd=repo, timeout=900)
                run(["git", "commit", "-qm", f"head {pr['head_sha']}"], cwd=repo)
                head_local = run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
                local_base, local_head = base_local, head_local
                _push_built_to_shared(shared, repo, pr["base_sha"])
            meta["local_base_sha"] = local_base
            meta["local_head_sha"] = local_head
            meta["repo_build_s"] = round(time.monotonic() - t0, 1)
            log(f"repo built in {meta['repo_build_s']}s "
                f"local base={local_base[:12]} head={local_head[:12]}")
        else:
            meta["local_base_sha"] = run(
                ["git", "rev-parse", "HEAD~1"], cwd=repo).stdout.strip()
            meta["local_head_sha"] = run(
                ["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
            log("repo already built, reusing")

        # --- external tools (outside the repo) + node_modules symlink ---
        # The snapshot preflight resolves tools via origin node_modules/.bin
        # and typescript via NODE_PATH over node_modules_dirs (snapshot,
        # origin, global). A symlink makes the external tools dir visible
        # through the origin repo without installing anything inside it.
        log("ensuring tools…")
        meta["tools"] = ensure_tools()
        link = repo / "node_modules"
        if link.is_symlink() or link.exists():
            if link.is_symlink() and os.readlink(link) == str(TOOLS / "node_modules"):
                pass
            elif link.is_symlink():
                link.unlink()
                os.symlink(TOOLS / "node_modules", link)
            else:
                log("repo already has a real node_modules dir; leaving it")
        else:
            os.symlink(TOOLS / "node_modules", link)
        log(f"tools: {meta['tools']}")

        # --- run review4 (full pipeline, or reviewer-only retry) ---
        sys.path.insert(0, str(IMPL))
        from review4.assembler import Assembler
        from review4.model_adapter import ModelAdapter
        from review4.reviewer import Reviewer
        from review4.runner import real_snapshot_fn

        adapter = ModelAdapter.from_config(models_config, provider, model)
        reviewer = Reviewer(adapter, max_requests=8, max_seconds=600)
        meta["provider"] = provider
        meta["model"] = model
        diff_text = diff_path.read_text()
        retried = retry_reviewer and (work / "report.json").exists()
        t0 = time.monotonic()
        if retried:
            log(f"retrying reviewer only on existing report "
                f"({len(json.loads((work / 'report.json').read_text())['items'])} items)")
            review, record = retry_reviewer_only(
                work, repo, meta["local_base_sha"], meta["local_head_sha"],
                diff_text, reviewer, Assembler())
        else:
            from review4.fact_engine import FactEngine
            from review4.trigger import run_review

            log("running review (fact engine + reviewer; ~7-12 min, quiet until done)…")
            review, record = run_review(
                repo=repo, base=meta["local_base_sha"], head=meta["local_head_sha"],
                diff=diff_path, provider=provider, model=model,
                output_dir=work, engine=FactEngine(), reviewer=reviewer,
                assembler=Assembler(), snapshot_fn=real_snapshot_fn)
        meta["review_s"] = round(time.monotonic() - t0, 1)
        meta["stage"] = "review_retried" if retried else "review_done"
        report = json.loads((work / "report.json").read_text())
        meta["module_status"] = {k: v.get("status") for k, v in report["stats"].items()}
        meta["report_items"] = len(report["items"])
        meta["report_unknown"] = len(report["unknown"])
        meta["risk_verdicts"] = sum(1 for v in review["verdicts"] if v["verdict"] == "risk")
        meta["verdicts"] = len(review["verdicts"])
        meta["model_requests"] = review["stats"].get("model_requests")
        meta["spot_checks_used"] = review["stats"].get("spot_checks_used")
        # A successful run must not keep an earlier failure's error:
        # meta.json is re-read on re-runs, so a stale error would shadow
        # a good result (seen on Mac cal-1/cal-2: curl rc=35 / gh api EOF
        # left in place after the run later succeeded).
        meta.pop("error", None)
        save_meta()
        log(f"REVIEW DONE in {meta['review_s']}s: items={meta['report_items']} "
            f"risk={meta['risk_verdicts']}/{meta['verdicts']} "
            f"modules={meta['module_status']}")
        cleanup_temp(work)
        log("temp build dirs cleaned up (repo + tarball kept for re-runs)")
        return 0
    except Exception as e:  # noqa: BLE001 - record and move on
        meta["stage"] = meta.get("stage", "failed")
        meta["error"] = f"{type(e).__name__}: {str(e)[-2000:]}"
        save_meta()
        cleanup_temp(work)
        log(f"FAILED: {meta['error'][:300]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
