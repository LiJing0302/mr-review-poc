"""Run registry for review-4: one directory per run, live status.json.

Every run gets ``<runs_root>/<run_id>/`` (default runs root
``~/.cache/review4/runs``, override with ``REVIEW4_RUNS_DIR``), holding
``status.json`` — the dashboard's source of truth — plus ``gate/``
subdirectories (see review4.gate). The existing ``--output-dir``
artifacts (report.json / review.json / run.json) are untouched; the
registry is observability only and must never break a review (the
runner calls it best-effort).

status.json shape::

    {
      "run_id": "...", "repo": "...", "base_sha": "...", "head_sha": "...",
      "provider": "...", "model": "...", "output_dir": "...",
      "require_approval": true | false | null, "created_via": "dashboard" | "cli" | null,
      "merge_sha": "..." | null,
      "status": "starting" | "running" | "waiting_approval" | "completed" | "failed" | "rejected",
      "current_stage": "snapshot" | "diff" | "engine" | "gate" | "reviewer" | "assembler" | null,
      "started_at": "...", "ended_at": "..." | null, "error": null | "...",
      "stages": [{"name": "snapshot", "status": "completed", "ms": 123}, ...],
      "diff": {"hunks": 5, "files": 2, "chars": 1234, "added": 10, "removed": 4},
      "hunks": [{"file": "...", "hunk": 1, "header": "@@ ...",
                 "added": 3, "removed": 1, "chars": 120}, ...],
      "units": [{"unit_id": "unit-1", "kind": "full",
                 "hunks": [{"file": "...", "hunk": 1}, ...],
                 "status": "pending" | "waiting_approval" | "approved" | "rejected" | "done"}],
      "review": {"model_requests": 1, "tokens_in": 0, "tokens_out": 0,
                 "spot_checks_used": 0} | null
    }

"units" is the review-unit model (gate data model): today one run has
exactly one unit (``unit-1``, kind ``full`` = the whole MR). After Hunk
batching lands, each batch is a unit of kind ``batch`` with its own
hunks and its own approval — the registry and gate code already speak
units, so no shape change is needed then.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# runtime.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import runtime  # noqa: E402

from . import diffparse  # noqa: E402

#: Env var overriding the runs root (absolute or ~-expanded path).
RUNS_ENV_VAR = "REVIEW4_RUNS_DIR"

RUN_STATUSES = ("starting", "running", "waiting_approval", "completed", "failed", "rejected", "superseded", "cancelled")
UNIT_STATUSES = ("pending", "waiting_approval", "approved", "rejected", "done")
TERMINAL_STATUSES = ("completed", "failed", "rejected", "superseded", "cancelled")

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def default_runs_root() -> Path:
    """Return the runs root, creating it. Env override wins."""
    override = os.environ.get(RUNS_ENV_VAR)
    root = Path(override).expanduser() if override else (
        Path.home() / ".cache" / "review4" / "runs")
    root.mkdir(parents=True, exist_ok=True)
    return root


def validate_run_id(run_id: str) -> str:
    """Reject ids that could escape the runs root (path traversal)."""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id) \
            or run_id in (".", ".."):
        raise ValueError(f"invalid run_id {run_id!r}")
    return run_id


def validate_unit_id(unit_id: str) -> str:
    if not isinstance(unit_id, str) or not _RUN_ID_RE.match(unit_id) \
            or unit_id in (".", ".."):
        raise ValueError(f"invalid unit_id {unit_id!r}")
    return unit_id


class RunRegistry:
    """Filesystem-backed run registry (status.json per run)."""

    def __init__(self, runs_root=None):
        self.runs_root = Path(runs_root).expanduser() if runs_root else default_runs_root()
        self.runs_root.mkdir(parents=True, exist_ok=True)

    # -- paths ----------------------------------------------------------

    def run_dir(self, run_id: str) -> Path:
        return self.runs_root / validate_run_id(run_id)

    def gate_dir(self, run_id: str, unit_id: str) -> Path:
        return self.run_dir(run_id) / "gate" / validate_unit_id(unit_id)

    def status_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "status.json"

    # -- create / read ----------------------------------------------------

    def create_run(self, run_id: str, meta: dict | None = None,
                   status: str = "running", extra: dict | None = None) -> Path:
        """Create the run directory and its initial status.json.

        When the run already has a status.json (the dashboard pre-created
        it as "starting" before launching the runner), merge the meta
        into it and keep the recorded status/stages — never clobber a
        live run. ``extra`` carries dashboard fields (require_approval,
        created_via, merge_sha). Fresh runs start at ``status``.
        """
        if status not in RUN_STATUSES:
            raise ValueError(f"unknown run status {status!r}")
        run_dir = self.run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        meta = dict(meta or {})
        existing = self.read_status(run_id)
        if existing is not None:
            for key in ("repo", "base_sha", "head_sha", "provider", "model",
                        "output_dir"):
                if meta.get(key) is not None:
                    existing[key] = meta[key]
            for key, value in (extra or {}).items():
                if value is not None:
                    existing[key] = value
            runtime.write_json(self.status_path(run_id), existing)
            return run_dir
        status_doc = {
            "run_id": run_id,
            "repo": meta.get("repo"),
            "base_sha": meta.get("base_sha"),
            "head_sha": meta.get("head_sha"),
            "provider": meta.get("provider"),
            "model": meta.get("model"),
            "output_dir": meta.get("output_dir"),
            "require_approval": (extra or {}).get("require_approval"),
            "created_via": (extra or {}).get("created_via"),
            "merge_sha": (extra or {}).get("merge_sha"),
            "mr_url": (extra or {}).get("mr_url"),
            "mr_title": (extra or {}).get("mr_title"),
            "status": status,
            "current_stage": None,
            "started_at": runtime.now(),
            "ended_at": None,
            "error": None,
            "stages": [],
            "diff": {"hunks": 0, "files": 0, "chars": 0, "added": 0, "removed": 0},
            "hunks": [],
            "units": [],
            "review": None,
        }
        runtime.write_json(self.status_path(run_id), status_doc)
        return run_dir

    def read_status(self, run_id: str) -> dict | None:
        """Return the status dict, or None when the run has none."""
        path = self.status_path(run_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def list_runs(self) -> list[dict]:
        """All runs with a readable status.json, newest first."""
        out = []
        try:
            entries = list(self.runs_root.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not entry.is_dir():
                continue
            try:
                status = self.read_status(entry.name)
            except ValueError:
                # Private bookkeeping directories are not run IDs.
                continue
            if status is not None:
                out.append(status)
        out.sort(key=lambda s: s.get("started_at") or "", reverse=True)
        return out

    # -- updates (read-modify-write; no-op when the run is unknown) --------

    def _mutate(self, run_id: str, fn) -> dict | None:
        status = self.read_status(run_id)
        if status is None:
            return None
        fn(status)
        runtime.write_json(self.status_path(run_id), status)
        return status

    def update(self, run_id: str, **fields) -> dict | None:
        return self._mutate(run_id, lambda s: s.update(fields))

    def set_stage(self, run_id: str, name: str, stage_status: str,
                  ms: int | None = None, error: str | None = None) -> dict | None:
        def _apply(status):
            stages = status.setdefault("stages", [])
            entry = next((x for x in stages if x.get("name") == name), None)
            if entry is None:
                entry = {"name": name, "status": stage_status}
                stages.append(entry)
            entry["status"] = stage_status
            if ms is not None:
                entry["ms"] = ms
            if error is not None:
                entry["error"] = error
            if stage_status == "running":
                status["current_stage"] = name
        return self._mutate(run_id, _apply)

    def set_status(self, run_id: str, status: str, error: str | None = None) -> dict | None:
        if status not in RUN_STATUSES:
            raise ValueError(f"unknown run status {status!r}")
        def _apply(s):
            s["status"] = status
            if error is not None:
                s["error"] = error
            if status in TERMINAL_STATUSES:
                s["ended_at"] = runtime.now()
        return self._mutate(run_id, _apply)

    def set_diff(self, run_id: str, packet) -> dict | None:
        """Record the diff summary, the per-hunk sizes, and the default
        review unit (unit-1, kind full = the whole MR)."""
        summaries = diffparse.hunk_summaries(packet)
        files = packet.changed_files() if hasattr(packet, "changed_files") else []
        totals = {"hunks": len(summaries), "files": len(files),
                  "chars": getattr(packet, "characters", 0),
                  "added": sum(h["added"] for h in summaries),
                  "removed": sum(h["removed"] for h in summaries)}
        refs = [{"file": h["file"], "hunk": h["hunk"]} for h in summaries]
        def _apply(s):
            s["diff"] = totals
            s["hunks"] = summaries
            if not s.get("units"):
                s["units"] = [{"unit_id": "unit-1", "kind": "full",
                               "hunks": refs, "status": "pending"}]
        return self._mutate(run_id, _apply)

    def set_unit_status(self, run_id: str, unit_id: str, status: str) -> dict | None:
        if status not in UNIT_STATUSES:
            raise ValueError(f"unknown unit status {status!r}")
        def _apply(s):
            for unit in s.get("units", []):
                if unit.get("unit_id") == unit_id:
                    unit["status"] = status
                    return
            s.setdefault("units", []).append(
                {"unit_id": unit_id, "kind": "full", "hunks": [],
                 "status": status})
        return self._mutate(run_id, _apply)

    def set_review_summary(self, run_id: str, review: dict | None) -> dict | None:
        stats = (review or {}).get("stats") if isinstance(review, dict) else None
        summary = None
        if isinstance(stats, dict):
            summary = {"model_requests": stats.get("model_requests"),
                       "tokens_in": stats.get("tokens_in"),
                       "tokens_out": stats.get("tokens_out"),
                       "spot_checks_used": stats.get("spot_checks_used")}
        return self.update(run_id, review=summary)
