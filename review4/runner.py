"""Runner for review-4: snapshot -> FactEngine -> Reviewer -> Assembler.

Dependency injection: engine/reviewer/assembler are passed to the
constructor, duck-typed to the interfaces in IMPLEMENTATION.md section 2:

  engine.retrieve(diff_packet, snapshot) -> ImpactReport (or dict)
  reviewer.review(diff_text, report, mr_description) -> Review (or dict)
  assembler.assemble(report, review) -> (review, actions)

The snapshot step is injectable too (snapshot_fn); the default is a
minimal git-archive snapshot, used until review4.snapshot lands.

The runner owns stage order, stage timing, budget enforcement and the
run artifacts (report.json, review.json, run.json). It never calls a
model API itself. Budgets are starting values, to be calibrated by shadow
counting (v3 section 7); the runner records compliance, it does not
pretend the numbers are final.
"""
from __future__ import annotations

import inspect
import io
import json
import os
import secrets
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

# runtime.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import runtime  # noqa: E402

from . import diffparse, gate, schemas  # noqa: E402
from .hunk_evidence import build_hunk_evidence  # noqa: E402
from .registry import RunRegistry  # noqa: E402
from .review_progress import (RecordingAdapter, ReviewProgress,  # noqa: E402
                              recording_spot_check)
from .schemas import RunRecord  # noqa: E402
from .scratch import require_scratch_space, scratch_free_bytes, scratch_root  # noqa: E402


class RunnerTimeoutError(RuntimeError):
    """The run exceeded the wall-clock budget before a later stage."""


@dataclass
class RunnerBudget:
    # Starting values; calibrate by shadow counting before hardening (v3 §7).
    # max_model_requests is None: the reviewer budget is time-only
    # (2026-11-16), so there is no request-count check here either.
    max_model_requests: int | None = None
    max_tokens_in: int = 200_000
    max_tokens_out: int = 50_000
    max_duration_seconds: int = 1800  # 30 min, v2 global limit
    max_spot_checks: int = 10         # v3 §4.3 starting value


def _git(repo, args, timeout=120):
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed in {repo}: {proc.stderr.strip()}")
    return proc


def default_snapshot(*, repo, base, head, snapshot_dir):
    """Minimal snapshot until review4.snapshot lands.

    Verifies the repo and both SHAs, records clean status, and extracts the
    head tree with `git archive` (no worktree registration, no repo
    mutation). Returns the snapshot manifest dict.

    The snapshot directory is transient: the runner removes it when the run
    ends. Reproducibility comes from (repo, head_sha) in the manifest, not
    from the directory path.
    """
    repo = Path(repo)
    _git(repo, ["rev-parse", "--git-dir"])  # raises unless a git repo
    for sha in (base, head):
        _git(repo, ["cat-file", "-e", f"{sha}^{{commit}}"])
    status = _git(repo, ["status", "--porcelain"])
    clean = status.stdout.strip() == ""
    snapshot_dir = Path(snapshot_dir)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(["git", "-C", str(repo), "archive", head],
                          capture_output=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git archive {head} failed in {repo}: "
            f"{proc.stderr.decode(errors='replace').strip()}")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        tf.extractall(snapshot_dir, filter="data")
    return {"repo": str(repo), "base_sha": base, "head_sha": head,
            "snapshot_sha": head, "snapshot_dir": str(snapshot_dir),
            "clean": clean}


def snapshot_manifest(snapshot) -> dict:
    """Manifest dict for run.json, from either snapshot shape.

    The default snapshot_fn returns a manifest dict already; the real
    snapshot_fn returns a review4.snapshot.Snapshot object, which is
    converted here (its worktree was validated clean at creation).
    """
    if hasattr(snapshot, "worktree_path"):
        return {"repo": str(snapshot.repo_path), "base_sha": snapshot.base_sha,
                "head_sha": snapshot.head_sha, "snapshot_sha": snapshot.head_sha,
                "snapshot_dir": str(snapshot.worktree_path), "clean": True,
                "preflight": dict(getattr(snapshot, "preflight", None) or {}),
                "limitations": list(getattr(snapshot, "limitations", None) or [])}
    return dict(snapshot)


def real_snapshot_fn(*, repo, base, head, snapshot_dir):
    """Snapshot_fn that freezes a real worktree (review4.snapshot).

    The worktree lives under the runner's snapshot_dir so the runner's
    cleanup (remove_snapshot, called before the tempdir exits) removes
    both the worktree registration and the directory.
    """
    from .snapshot import create_snapshot

    reusable_parent = os.environ.get('REVIEW4_AUTOMATION_WORKTREE_PARENT')
    return create_snapshot(str(repo), head_sha=head, base_sha=base,
                           worktree_parent=reusable_parent or str(snapshot_dir),
                           reuse=bool(reusable_parent))


def run_spot_check(snapshot_dir, request, items_by_id=None) -> dict:
    """Execute one reviewer spot check against the frozen snapshot.

    request: {"anchor", "kind" ("read"|"rg"|"exists"), "path"?, "pattern"?,
    "start_line"?, "end_line"?}. Returns {"ok", "output", "error"}.
    Paths are confined to the snapshot: anything escaping it is refused.
    Output is bounded (4000 chars); rg matches are capped at 50 lines.

    A report anchor (R-xxx) resolves against items_by_id (id -> report
    item dict, as built by the runner from the fact-engine report):
    read defaults to the item's file, item line +-25; rg without a path
    searches only the item's file. An anchor naming no known item, or
    an item without the location the kind needs (read: file + line;
    rg: file), is a clean ok=False.
    """
    request = dict(request or {})
    anchor = request.get("anchor")
    if isinstance(anchor, str) and anchor.startswith("R-"):
        item = (items_by_id or {}).get(anchor)
        if not isinstance(item, dict):
            return {"ok": False, "output": "",
                    "error": f"unknown report item {anchor!r}"}
        item_file = item.get("file")
        if not item_file:
            return {"ok": False, "output": "",
                    "error": f"report item {anchor!r} has no file to check"}
        if request.get("kind") == "read":
            if not request.get("path"):
                request["path"] = item_file
            if request.get("start_line") is None \
                    and request.get("end_line") is None:
                line = item.get("line")
                if not isinstance(line, int):
                    return {"ok": False, "output": "",
                            "error": f"report item {anchor!r} has no line to read"}
                request["start_line"] = line - 25
                request["end_line"] = line + 25
        elif request.get("kind") == "rg":
            if not request.get("path"):
                request["path"] = item_file
    kind = (request or {}).get("kind")
    base = Path(snapshot_dir).resolve()
    try:
        if kind == "read":
            rel = (request or {}).get("path")
            if not rel:
                return {"ok": False, "output": "", "error": "read requires path"}
            target = (base / rel).resolve()
            if not target.is_relative_to(base):
                return {"ok": False, "output": "",
                        "error": f"path escapes snapshot: {rel!r}"}
            if not target.is_file():
                return {"ok": False, "output": "",
                        "error": f"not a file in snapshot: {rel!r}"}
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            start = (request or {}).get("start_line") or 1
            end = (request or {}).get("end_line") or len(lines)
            start = max(1, int(start))
            end = max(start, min(int(end), len(lines)))
            return {"ok": True,
                    "output": "\n".join(lines[start - 1:end])[:4000], "error": None}
        if kind == "exists":
            # Existence is a program-checkable fact; rg searches file
            # contents and cannot prove a file (e.g. a PNG asset) is
            # missing (2026-11-23 false positive on !5397).
            rel = (request or {}).get("path")
            if not rel:
                return {"ok": False, "output": "", "error": "exists requires path"}
            target = (base / rel).resolve()
            if not target.is_relative_to(base):
                return {"ok": False, "output": "",
                        "error": f"path escapes snapshot: {rel!r}"}
            if target.is_file():
                return {"ok": True,
                        "output": f"exists: true (file, {target.stat().st_size} bytes)",
                        "error": None}
            if target.is_dir():
                return {"ok": True, "output": "exists: true (directory)",
                        "error": None}
            return {"ok": True, "output": "exists: false", "error": None}
        if kind == "rg":
            pattern = (request or {}).get("pattern")
            if not pattern:
                return {"ok": False, "output": "", "error": "rg requires pattern"}
            rel = (request or {}).get("path")
            scope = base if not rel else (base / rel).resolve()
            if not scope.is_relative_to(base):
                return {"ok": False, "output": "",
                        "error": f"path escapes snapshot: {rel!r}"}
            try:
                proc = subprocess.run(
                    ["rg", "--no-heading", "-n", "--max-count", "50",
                     pattern, str(scope)],
                    capture_output=True, text=True, timeout=30)
            except FileNotFoundError:
                proc = subprocess.run(
                    ["grep", "-rn", "--", pattern, str(scope)],
                    capture_output=True, text=True, timeout=30)
            if proc.returncode == 1:
                return {"ok": True, "output": "", "error": None}
            if proc.returncode != 0:
                return {"ok": False, "output": "",
                        "error": (proc.stderr or "").strip()[:300]
                        or f"search failed (exit {proc.returncode})"}
            return {"ok": True, "output": proc.stdout[:4000], "error": None}
    except (OSError, ValueError) as e:
        return {"ok": False, "output": "", "error": f"{type(e).__name__}: {e}"}
    return {"ok": False, "output": "", "error": f"unknown spot check kind {kind!r}"}


def review_with_batches(reviewer, *, diff_text, report, packet,
                        mr_description=None, batches_dir=None,
                        carryover=None):
    """Single reviewer entry point shared by Runner and retry_reviewer_only.

    NOTE (2026-11-15, user decision): batching is DISABLED for now — this
    function always runs the classic single-pass reviewer.review, no
    matter how many batches plan_batches would produce. The multi-batch
    path below is commented out, not deleted, for the later rework.

    Plans batches from the packet (still used for the summary below).
    Returns (review_dict, batch_summary list). Without batches_dir, batches
    still persist in memory only — a retry would redo them.
    """
    from .batches import plan_batches

    batches = plan_batches(packet)
    # NOTE (2026-11-15, user decision): batching is DISABLED for now.
    # The multi-batch path below is commented out, not deleted: batching
    # truncates cross-batch context (diff/report split, no reviewer
    # memory across batches, per-batch request budget), and will be
    # re-enabled after the grouping/summary/budget rework. Until then
    # every MR runs the classic single-pass review, even large ones
    # (they may fail fast on the input guard or time out — the
    # pre-batch behaviour).
    if True:  # was: if len(batches) <= 1:
        if carryover:
            result = reviewer.review(diff_text, report, mr_description,
                                     carryover=carryover)
        else:
            result = reviewer.review(diff_text, report, mr_description)
        review = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        summary = []
        if batches:
            cov = {(c["hunk_ref"]["file"], c["hunk_ref"]["hunk"]): c["status"]
                   for c in review.get("coverage", [])
                   if isinstance(c, dict)}
            # Single pass judges the whole MR, so the summary covers all
            # batches' hunks, not just batches[0].
            all_refs = [r for b in batches for r in b["hunk_refs"]]
            judged = sum(1 for r in all_refs
                         if cov.get((r["file"], r["hunk"])) == "judged")
            total = len(all_refs)
            summary.append({
                "batch_id": batches[0]["id"],
                "status": ("completed" if judged == total else
                           "failed" if judged == 0 else "partial"),
                "hunks": total,
                "verdicts": len(review.get("verdicts", [])),
                "tokens_in": (review.get("stats") or {}).get("tokens_in", 0),
                "tokens_out": (review.get("stats") or {}).get("tokens_out", 0),
                "reused": False})
        return review, summary
    # # --- Multi-batch path (disabled 2026-11-15, see note above). ---
    # batches_dir = Path(batches_dir) if batches_dir else None
    # reuse: dict = {}
    # if batches_dir is not None:
    #     for b in batches:
    #         path = batches_dir / f"{b['id']}.json"
    #         if not path.exists():
    #             continue
    #         try:
    #             data = json.loads(path.read_text())
    #         except (OSError, ValueError):
    #             continue
    #         if isinstance(data, dict) and data.get("status") == "completed":
    #             reuse[b["id"]] = data
    #
    # def _on_batch(batch_result):
    #     if batches_dir is None:
    #         return
    #     batches_dir.mkdir(parents=True, exist_ok=True)
    #     runtime.write_json(batches_dir / f"{batch_result['batch_id']}.json",
    #                        batch_result)
    #
    # (2026-11-17: review_batches no longer takes a page resolver —
    # each batch's evidence is sliced from the full per-hunk evidence
    # inside review_batches.)
    # result = reviewer.review_batches(
    #     diff_text, report, batches,
    #     on_batch=_on_batch, reuse=reuse, mr_description=mr_description)
    # review = result.to_dict() if hasattr(result, "to_dict") else dict(result)
    # return review, list(getattr(reviewer, "last_batch_summary", []) or [])


class Runner:
    def __init__(self, engine, reviewer, assembler, budget=None, snapshot_fn=None,
                 runs_dir=None, require_approval=False, install_dependencies=False,
                 revert_mode="auto"):
        if revert_mode not in ("auto", "on", "off"):
            raise ValueError(f"revert_mode must be auto/on/off, got {revert_mode!r}")
        self.revert_mode = revert_mode
        self.engine = engine
        self.reviewer = reviewer
        self.assembler = assembler
        self.budget = budget or RunnerBudget()
        self.snapshot_fn = snapshot_fn or default_snapshot
        # Run registry (observability only): one dir per run under
        # runs_dir (default ~/.cache/review4/runs). Registry I/O is
        # best-effort and never breaks a review (see _registry_call).
        self.registry = RunRegistry(runs_dir)
        self.require_approval = require_approval
        self.install_dependencies = install_dependencies
        self._model_info = None
        self._registry_run_id = None
        self._last_batches: list = []

    # ------------------------------------------------------------ registry

    def _registry_call(self, fn):
        """Best-effort registry update; registry failures never break a run."""
        try:
            registry = getattr(self, "registry", None)
            run_id = getattr(self, "_registry_run_id", None)
            if registry is None or run_id is None:
                return None
            return fn(registry, run_id)
        except Exception:
            return None

    # ------------------------------------------------------------ internals

    def _stage(self, record, name, fn):
        started = time.monotonic()
        self._registry_call(lambda r, rid: r.set_stage(rid, name, "running"))
        try:
            result = fn()
        except BaseException as exc:
            ms = int((time.monotonic() - started) * 1000)
            record.stages.append({"name": name, "status": "failed",
                                  "ms": ms,
                                  "error": f"{type(exc).__name__}: {exc}"})
            self._registry_call(
                lambda r, rid: r.set_stage(rid, name, "failed", ms=ms,
                                           error=f"{type(exc).__name__}: {exc}"))
            raise
        ms = int((time.monotonic() - started) * 1000)
        record.stages.append({"name": name, "status": "completed", "ms": ms})
        self._registry_call(lambda r, rid: r.set_stage(rid, name, "completed", ms=ms))
        return result

    def _approval_gate(self, record, packet, report_dict, diff_text, mr_description):
        """Human approval gate before the reviewer stage.

        Returns True when the human rejected (the caller ends the run
        cleanly); False when approved. The gate stage is recorded in
        both run.json (record.stages) and the registry.
        """
        started = time.monotonic()
        status = self.registry.read_status(self._registry_run_id) or {}
        units = status.get("units") or []
        unit = units[0] if units else gate.make_unit(
            "unit-1", "full", packet.hunk_refs())
        bundle = gate.build_prompt_bundle(
            reviewer=self.reviewer, diff_text=diff_text, report=report_dict,
            mr_description=mr_description, model_info=self._model_info,
            packet=packet, unit=unit)
        run_dir = self.registry.run_dir(self._registry_run_id)
        gate_dir = gate.write_gate_files(run_dir, unit, bundle)
        self._registry_call(
            lambda r, rid: r.set_unit_status(rid, unit["unit_id"], "waiting_approval"))
        self._registry_call(lambda r, rid: r.set_stage(rid, "gate", "running"))
        self._registry_call(lambda r, rid: r.set_status(rid, "waiting_approval"))
        try:
            gate.wait_for_decision(gate_dir)
        except gate.GateRejected as exc:
            ms = int((time.monotonic() - started) * 1000)
            record.stages.append({"name": "gate", "status": "rejected", "ms": ms})
            record.verification["gate"] = {
                "unit_id": unit["unit_id"], "decision": "rejected",
                "error": str(exc)}
            self._registry_call(
                lambda r, rid: r.set_unit_status(rid, unit["unit_id"], "rejected"))
            self._registry_call(
                lambda r, rid: r.set_stage(rid, "gate", "rejected", ms=ms))
            return True
        ms = int((time.monotonic() - started) * 1000)
        record.stages.append({"name": "gate", "status": "completed", "ms": ms})
        record.verification["gate"] = {"unit_id": unit["unit_id"],
                                       "decision": "approved"}
        self._registry_call(
            lambda r, rid: r.set_unit_status(rid, unit["unit_id"], "approved"))
        self._registry_call(
            lambda r, rid: r.set_stage(rid, "gate", "completed", ms=ms))
        self._registry_call(lambda r, rid: r.set_status(rid, "running"))
        return False

    def _check_duration(self, started):
        elapsed = time.monotonic() - started
        if elapsed > self.budget.max_duration_seconds:
            raise RunnerTimeoutError(
                f"run exceeded max_duration_seconds="
                f"{self.budget.max_duration_seconds} (elapsed {elapsed:.1f}s)")

    def _run_engine(self, packet, snapshot):
        result = self.engine.retrieve(packet, snapshot)
        report = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        errors = schemas.validate_report(report)
        if errors:
            raise ValueError(
                "FactEngine returned an invalid report: " + "; ".join(errors))
        return report

    def _fact_queries(self, report):
        for attr in ("last_fact_queries", "fact_queries"):
            queries = getattr(self.engine, attr, None)
            if isinstance(queries, list) and all(isinstance(q, dict) for q in queries):
                return [dict(q) for q in queries]
        # Fall back to one summary entry per module, from report stats.
        out = []
        for module, stat in (report.get("stats") or {}).items():
            if isinstance(stat, dict):
                out.append({"module": module, "query": module,
                            "rows": stat.get("items", 0), "ms": stat.get("ms", 0)})
        return out

    def _run_reviewer(self, diff_text, report, mr_description, packet=None,
                      output_dir=None, carryover=None):
        if packet is not None:
            review, summary = review_with_batches(
                self.reviewer, diff_text=diff_text, report=report,
                packet=packet, mr_description=mr_description,
                batches_dir=(Path(output_dir) / "batches"
                             if output_dir else None),
                carryover=carryover)
            self._last_batches = summary
            return review
        if carryover:
            result = self.reviewer.review(diff_text, report, mr_description,
                                          carryover=carryover)
        else:
            result = self.reviewer.review(diff_text, report, mr_description)
        return result.to_dict() if hasattr(result, "to_dict") else dict(result)

    def _run_reviewer_dispatch(self, diff_text, report, mr_description, packet,
                               output_dir, revert_check, revert_keep,
                               carryover=None):
        if revert_check is None:
            return self._run_reviewer(diff_text, report, mr_description,
                                      packet=packet, output_dir=output_dir,
                                      carryover=carryover)
        return self._run_reviewer_revert(diff_text, report, mr_description,
                                         packet, revert_check, revert_keep)

    def _run_reviewer_revert(self, diff_text, report, mr_description, packet,
                             revert_check, revert_keep):
        """Lightweight revert review: model judges hand-written hunks only.

        The reviewer sees a subset diff + subset report (kept hunks and
        their evidence); its verdicts are remapped to full-packet hunk
        indices, and every other hunk gets an explicit skip verdict so
        coverage stays complete and honest (not_executed, with the
        revert reason). Header SHAs are reset to the FULL diff/report.
        """
        from . import revert as revert_mod

        refs = packet.hunk_refs()
        verdicts: list[dict] = []
        limitations: list[str] = []
        stats = {"model_requests": 0, "tokens_in": 0, "tokens_out": 0,
                 "duration_ms": 0, "spot_checks_used": 0}
        header: dict = {}
        if revert_keep:
            subset_text, mapping = revert_mod.subset_diff_text(
                diff_text, packet, revert_keep)
            subset_rep = revert_mod.subset_report(report, packet, revert_keep)
            result = self.reviewer.review(subset_text, subset_rep,
                                          mr_description)
            sub = result.to_dict() if hasattr(result, "to_dict") else dict(result)
            verdicts = revert_mod.remap_verdicts(
                sub.get("verdicts") or [], mapping, packet)
            stats = sub.get("stats") or stats
            limitations = list(sub.get("limitations") or [])
            header = dict(sub.get("header") or {})
        covered = {(v["hunk_ref"]["file"], v["hunk_ref"]["hunk"])
                   for v in verdicts}
        skipped = 0
        for r in refs:
            if (r["file"], r["hunk"]) not in covered:
                verdicts.append(revert_mod.skip_verdict(r))
                skipped += 1
        rep_header = report.get("header") or {}
        header["diff_sha"] = (rep_header.get("diff_sha")
                              or header.get("diff_sha") or packet.sha256)
        header["snapshot_sha"] = (rep_header.get("snapshot_sha")
                                  or header.get("snapshot_sha") or "")
        header["report_sha"] = schemas.canonical_sha256(report)
        limitations.append(
            f"revert 模式：{skipped} 个回滚 hunk 未逐条评审，"
            f"检查结果见 revert_check.json")
        return {"header": header, "verdicts": verdicts,
                "limitations": limitations, "stats": stats,
                "coverage": schemas.build_coverage(verdicts, refs),
                "protocol": schemas.PROTOCOL,
                "protocol_version": schemas.PROTOCOL_VERSION}

    def _reviewer_model_requests(self, review):
        for attr in ("model_request_log", "model_requests"):
            reqs = getattr(self.reviewer, attr, None)
            if isinstance(reqs, list):
                return [dict(x) for x in reqs if isinstance(x, dict)]
        stats = review.get("stats", {}) if isinstance(review.get("stats"), dict) else {}
        if stats:
            return [{"summary": True,
                     "model_requests": stats.get("model_requests"),
                     "tokens_in": stats.get("tokens_in"),
                     "tokens_out": stats.get("tokens_out"),
                     "spot_checks_used": stats.get("spot_checks_used")}]
        return []

    def _reviewer_spot_checks(self):
        for attr in ("spot_check_log", "spot_checks"):
            checks = getattr(self.reviewer, attr, None)
            if isinstance(checks, list):
                return [dict(x) for x in checks if isinstance(x, dict)]
        return []

    def _reviewer_raw_outputs(self):
        outputs = getattr(self.reviewer, "raw_output_log", None)
        if isinstance(outputs, list):
            return [dict(x) for x in outputs if isinstance(x, dict)]
        return []

    def _check_budget(self, review):
        stats = review.get("stats", {}) if isinstance(review.get("stats"), dict) else {}
        exceeded = []
        for key, limit in (("model_requests", self.budget.max_model_requests),
                           ("tokens_in", self.budget.max_tokens_in),
                           ("tokens_out", self.budget.max_tokens_out),
                           ("spot_checks_used", self.budget.max_spot_checks)):
            value = stats.get(key)
            if limit is not None and isinstance(value, (int, float)) \
                    and not isinstance(value, bool) and value > limit:
                exceeded.append(f"{key} {value} > {limit}")
        return exceeded

    def _run_assembler(self, report, review, hunk_refs=None):
        try:
            supports_refs = "hunk_refs" in inspect.signature(
                self.assembler.assemble).parameters
        except (TypeError, ValueError):
            supports_refs = False
        if supports_refs:
            result = self.assembler.assemble(report, review, hunk_refs)
        else:
            result = self.assembler.assemble(report, review)
        if not isinstance(result, tuple) or len(result) != 2:
            raise ValueError("Assembler.assemble must return (review, actions)")
        assembled, actions = result
        assembled = assembled.to_dict() if hasattr(assembled, "to_dict") \
            else dict(assembled)
        if not isinstance(actions, list):
            raise ValueError("Assembler.assemble must return actions as a list")
        # Preserve structured actions (the real assembler returns dicts);
        # only stringify non-dict entries.
        return assembled, [dict(a) if isinstance(a, dict) else str(a)
                           for a in actions]

    # ------------------------------------------------------------ entry point

    def run(self, *, repo, base, head, diff_text, mr_description=None,
            output_dir, run_id=None, model_info=None, carryover=None):
        """Run one review. Returns (review_dict, run_record_dict).

        Writes report.json, review.json and run.json into output_dir
        (atomically, via runtime.write_json). On stage failure, run.json is
        still written with the failed stage recorded, then the error is
        re-raised; review.json is only written on success. When
        require_approval is on and the human rejects at the gate, the run
        ends cleanly with (None, run_record_dict): report.json and run.json
        are written, no model call is made, and the registry status is
        "rejected".

        Every run is also registered under the runs root
        (``~/.cache/review4/runs/<run_id>/status.json`` unless runs_dir
        was given): stage progress, hunk list with sizes, and gate units
        are updated live for the dashboard.
        """
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        run_id = run_id or secrets.token_hex(8)
        self._model_info = dict(model_info) if model_info else None
        self._registry_run_id = run_id
        self._registry_call(lambda r, rid: r.create_run(rid, meta={
            "repo": str(repo), "base_sha": base, "head_sha": head,
            "provider": (model_info or {}).get("provider"),
            "model": (model_info or {}).get("model"),
            "output_dir": str(output_dir)},
            extra={"require_approval": self.require_approval}))
        # A dashboard pre-created run arrives as "starting"; flip it to
        # "running" now that the runner itself is alive (create_run merges
        # into the existing record instead of clobbering it).
        self._registry_call(lambda r, rid: r.set_status(rid, "running"))
        started = time.monotonic()
        record = RunRecord(run_id=run_id, started_at=runtime.now(), snapshot={})
        if model_info:
            # Recorded here until the real Reviewer writes model stats itself.
            record.verification["model"] = dict(model_info)
        # Fail fast when the scratch disk is too full, with a message that
        # says where to point REVIEW4_SCRATCH_DIR; and pin the whole run
        # (snapshot worktree + codegraph index + tool temp files) to the
        # big-disk scratch root instead of /tmp (512 MB tmpfs). Modules
        # build child envs from os.environ, so TMPDIR set here reaches
        # codegraph/tsc/node; restored when the run ends.
        scratch = require_scratch_space()
        record.verification["scratch"] = {
            "dir": str(scratch),
            "free_bytes_at_start": scratch_free_bytes(scratch)}
        prev_tmpdir = os.environ.get("TMPDIR")
        os.environ["TMPDIR"] = str(scratch)
        try:
            return self._run_inner(
                repo=repo, base=base, head=head, diff_text=diff_text,
                mr_description=mr_description, output_dir=output_dir,
                run_id=run_id, record=record, started=started,
                carryover=carryover)
        finally:
            if prev_tmpdir is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = prev_tmpdir

    def _run_inner(self, *, repo, base, head, diff_text, mr_description,
                   output_dir, run_id, record, started, carryover=None):
        """The run body (split out so run() can own TMPDIR/scratch setup)."""
        snapshot_holder: dict = {}
        cleaned = {"done": False}
        revert_check = None
        revert_keep: set = set()
        # Live review progress (review_progress.json in output_dir):
        # static evidence once the engine finishes, then one event per
        # model request / spot check, then final verdicts. Best-effort
        # only — a progress failure must never break a review.
        progress = ReviewProgress(output_dir, run_id=run_id,
                                  model_info=self._model_info)

        def _cleanup_snapshot():
            if cleaned["done"]:
                return
            cleaned["done"] = True
            snap = snapshot_holder.get("snapshot")
            if (snap is not None and hasattr(snap, "worktree_path")
                    and not getattr(snap, 'persistent', False)):
                try:
                    from .snapshot import remove_snapshot as _remove

                    _remove(snap)
                except Exception:
                    pass

        try:
            # Snapshot tempdir on the big-disk scratch root, not /tmp.
            with tempfile.TemporaryDirectory(
                    prefix="review4-snapshot-", dir=str(scratch_root())) as tmp:
                snapshot_dir = Path(tmp) / "snapshot"
                snapshot_dir.mkdir()
                snapshot = self._stage(
                    record, "snapshot",
                    lambda: self.snapshot_fn(repo=repo, base=base, head=head,
                                             snapshot_dir=snapshot_dir))
                snapshot_holder["snapshot"] = snapshot
                record.snapshot = snapshot_manifest(snapshot)
                if self.install_dependencies and hasattr(snapshot, "worktree_path"):
                    from .snapshot import install_npm_dependencies
                    self._stage(record, "dependencies",
                                lambda: install_npm_dependencies(snapshot, output_dir))
                    record.snapshot = snapshot_manifest(snapshot)
                packet = self._stage(
                    record, "diff", lambda: diffparse.parse_diff(diff_text))
                # Persist the structured diff (per-hunk old/new lines) so
                # a run's changed content can be audited afterwards; a
                # write failure must not sink the review.
                try:
                    runtime.write_json(output_dir / "diff.json",
                                       diffparse.packet_to_dict(packet))
                except Exception:
                    pass
                self._registry_call(lambda r, rid: r.set_diff(rid, packet))
                report_dict = self._stage(
                    record, "engine",
                    lambda: self._run_engine(packet, snapshot))
                record.fact_queries = self._fact_queries(report_dict)
                self._check_duration(started)
                # Static evidence for the progress file: from here on
                # the dashboard can show which report items attach to
                # each hunk, before the reviewer even starts.
                try:
                    progress.set_evidence(build_hunk_evidence(
                        packet, report_dict.get("items") or [],
                        report_dict.get("unknown") or []))
                except Exception:
                    pass
                # Per-run reviewer wiring: spot checks executed against
                # this snapshot (path-checked) and recorded into the
                # progress file. Only the real Reviewer uses these;
                # fakes ignore them.
                snap_dir = record.snapshot.get("snapshot_dir") or ""
                # Report items by id, so the reviewer may anchor a spot
                # check to one (R-xxx): run_spot_check resolves the
                # item's file/line. Only the real Reviewer uses these;
                # fakes ignore them.
                items_by_id = {it.get("id"): it
                               for it in (report_dict.get("items") or [])
                               if isinstance(it, dict) and it.get("id")}
                try:
                    self.reviewer.spot_check = recording_spot_check(
                        progress,
                        lambda req, _d=snap_dir, _m=items_by_id:
                            run_spot_check(_d, req, _m))
                    # Live verdict batches -> progress file, so the
                    # dashboard evidence graph colours hunks as
                    # verdicts land (provisional until assembly).
                    self.reviewer.on_verdicts = progress.record_verdicts
                except (AttributeError, TypeError):
                    pass
                # Revert (rollback) mode: detect revert commits on the
                # MR branch; when found (or forced), run the three
                # revert checks and let the reviewer judge only the
                # hand-written hunks (see review4/revert.py).
                if self.revert_mode != "off":
                    from . import revert as revert_mod
                    detected = revert_mod.detect_reverts(repo, base, head)
                    if detected or self.revert_mode == "on":
                        revert_check = self._stage(
                            record, "revert_check",
                            lambda: revert_mod.run_checks(
                                repo, base, head, packet, report_dict,
                                snap_dir, detected))
                        revert_keep = {
                            (h["file"], h["hunk"])
                            for h in (revert_check.get("handwritten_hunks")
                                      or [])}
                if self.require_approval and self._approval_gate(
                        record, packet, report_dict, diff_text, mr_description):
                    # Human rejected at the gate: clean end, no model call.
                    _cleanup_snapshot()
                    progress.set_final(None, status="rejected")
                    record.ended_at = runtime.now()
                    runtime.write_json(output_dir / "report.json", report_dict)
                    if revert_check is not None:
                        runtime.write_json(output_dir / "revert_check.json",
                                           revert_check)
                    runtime.write_json(output_dir / "run.json", record.to_dict())
                    self._registry_call(
                        lambda r, rid: r.set_status(rid, "rejected"))
                    return None, record.to_dict()
                # Record every model request into the progress file by
                # wrapping the reviewer's adapter (each call() is one
                # real request, retries included); restored afterwards
                # so the reviewer object is left as it was.
                # Model-stage semaphore (pool runs only): at most
                # REVIEW4_MODEL_SLOTS reviewers call the model at once;
                # evidence collection above is bounded by the worktree
                # slot count instead. Queue wait does not count against
                # the run's duration budget.
                model_lease = None
                pool_root = os.environ.get('REVIEW4_POOL_ROOT')
                if pool_root:
                    from . import pool as pool_mod
                    wait_started = time.monotonic()

                    def _waiting_for_model_slot():
                        try:
                            progress.record_stage("reviewer",
                                                  "waiting_model_slot")
                        except Exception:
                            pass
                        self._registry_call(
                            lambda r, rid: r.set_stage(
                                rid, "reviewer", "waiting_model_slot"))

                    model_lease = pool_mod.acquire_model_slot(
                        pool_root, on_wait=_waiting_for_model_slot)
                    started += time.monotonic() - wait_started
                progress.record_stage("reviewer", "started")
                orig_adapter = None
                try:
                    adapter = getattr(self.reviewer, "model_adapter", None)
                    if adapter is not None \
                            and callable(getattr(adapter, "call", None)) \
                            and not isinstance(adapter, RecordingAdapter):
                        orig_adapter = adapter
                        self.reviewer.model_adapter = RecordingAdapter(
                            adapter, progress)
                    review_dict = self._stage(
                        record, "reviewer",
                        lambda: self._run_reviewer_dispatch(
                            diff_text, report_dict, mr_description,
                            packet, output_dir, revert_check, revert_keep,
                            carryover=carryover))
                finally:
                    if orig_adapter is not None:
                        try:
                            self.reviewer.model_adapter = orig_adapter
                        except (AttributeError, TypeError):
                            pass
                    if model_lease is not None:
                        model_lease.close()
                progress.record_stage("reviewer", "finished")
                record.batches = list(getattr(self, "_last_batches", []) or [])
                record.model_requests = self._reviewer_model_requests(review_dict)
                record.spot_checks = self._reviewer_spot_checks()
                self._check_duration(started)
                assembled, actions = self._stage(
                    record, "assembler",
                    lambda: self._run_assembler(report_dict, review_dict,
                                                packet.hunk_refs()))
                _cleanup_snapshot()
            # Post-checks (outside the snapshot tempdir; they need no repo).
            errors = schemas.validate_review(assembled, report_dict)
            record.verification["review_validation"] = errors
            record.verification["assembler_actions"] = actions
            exceeded = self._check_budget(review_dict)
            record.verification["budget"] = {
                "exceeded": exceeded,
                "limits": {"max_model_requests": self.budget.max_model_requests,
                           "max_tokens_in": self.budget.max_tokens_in,
                           "max_tokens_out": self.budget.max_tokens_out,
                           "max_duration_seconds": self.budget.max_duration_seconds,
                           "max_spot_checks": self.budget.max_spot_checks}}
            if errors or exceeded:
                assembled = dict(assembled)
                if errors:
                    header = dict(assembled.get("header", {}))
                    header["partial"] = True
                    assembled["header"] = header
                limitations = list(assembled.get("limitations", []))
                if errors:
                    limitations.append(
                        "review validation failed: " + "; ".join(errors))
                if exceeded:
                    limitations.append("budget exceeded: " + "; ".join(exceeded))
                assembled["limitations"] = limitations
        except BaseException as exc:
            _cleanup_snapshot()
            record.ended_at = runtime.now()
            record.verification["error"] = f"{type(exc).__name__}: {exc}"
            progress.set_final(None, status="failed",
                               error=f"{type(exc).__name__}: {exc}")
            self._registry_call(
                lambda r, rid: r.set_status(
                    rid, "failed", error=f"{type(exc).__name__}: {exc}"))
            try:
                runtime.write_json(output_dir / "run.json", record.to_dict())
            except OSError:
                pass
            raise
        record.ended_at = runtime.now()
        progress.set_final(assembled, status="completed")
        runtime.write_json(output_dir / "report.json", report_dict)
        runtime.write_json(output_dir / "review.json", assembled)
        raw_outputs = self._reviewer_raw_outputs()
        if raw_outputs:
            runtime.write_json(output_dir / "reviewer_raw_outputs.json",
                               raw_outputs)
            record.verification["reviewer_raw_outputs"] = {
                "count": len(raw_outputs),
                "zero_match_chunks": sum(
                    1 for e in raw_outputs
                    if e.get("chunk_hunks") and not e.get("matched_hunks"))}
        if revert_check is not None:
            runtime.write_json(output_dir / "revert_check.json", revert_check)
            record.verification["revert_check"] = {
                "detected_reverts": len(revert_check.get("detected_reverts") or []),
                "targets": revert_check.get("targets") or [],
                "scope_checked": bool((revert_check.get("scope") or {}).get("checked")),
                "extra_files": len((revert_check.get("scope") or {}).get("extra_files") or []),
                "missing_files": len((revert_check.get("scope") or {}).get("missing_files") or []),
                "dangling_symbols": len((revert_check.get("dangling_refs") or {}).get("dangling") or []),
                "handwritten_hunks": len(revert_keep),
                "spotcheck_hunks": len(revert_check.get("spotcheck_hunks") or [])}
        runtime.write_json(output_dir / "run.json", record.to_dict())
        self._registry_call(lambda r, rid: r.set_review_summary(rid, assembled))
        self._registry_call(lambda r, rid: r.set_status(rid, "completed"))
        return assembled, record.to_dict()
