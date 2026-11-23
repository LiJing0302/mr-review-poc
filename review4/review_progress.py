"""Live progress of one AI review run (review_progress.json).

The reviewer is a single synchronous model session. Verdicts land
in submission batches (a voluntary submission during exploration,
then chunked final submissions), and each batch is recorded here
as it lands (record_verdicts -> "verdicts_so_far"), so the
dashboard can colour hunks in real time. Those live verdicts are
provisional: the assembler may still drop or merge some of them,
so the final verdicts (set_final, copied from review.json) win
once the run ends. What the progress file records while the run
is alive:

- static evidence: the per-hunk evidence mapping (which report items
  attach to each hunk), computed once the fact engine finishes — the
  dashboard can show it from the start, because all of it is already
  in the reviewer's first message;
- real-time signals: every model request (count, duration, tool calls
  made, tokens), every spot check (anchor, kind, ok or not), and
  every landed verdict batch (file, hunk, verdict, issue only);
- final verdicts: one or more per hunk (one per issue), copied from
  review.json by set_final.

The file lives in the run's output directory (next to report.json /
review.json / run.json), is written atomically after every event, and
persists after the run ends, so the dashboard can replay a finished
run. Recording is best-effort and must never break a review: every
write is guarded, and no model content (prompts, diff text, spot
check output) is stored here — only ids, counts and short labels.

Wiring: the runner wraps the reviewer's model adapter in
RecordingAdapter (each call() is one real request, including
retries), the spot_check callback in recording_spot_check, and
assigns the reviewer's on_verdicts callback to record_verdicts —
all of which record into this file.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

# runtime.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
import sys
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import runtime  # noqa: E402

PROGRESS_FILENAME = "review_progress.json"
PROGRESS_VERSION = 1

_RUNNING = "running"
_TERMINAL = ("completed", "failed", "rejected")

# Fields the dashboard shows for one report item; source text and
# token costs are dropped (they are in report.json already).
_ITEM_FIELDS = ("id", "module", "kind", "file", "line", "symbol",
                "summary", "confidence")
_UNKNOWN_FIELDS = ("id", "category", "description", "affected_files",
                   "affected_symbols", "impact_estimate")


def _trim(item, fields):
    if not isinstance(item, dict):
        return {}
    return {k: item.get(k) for k in fields if item.get(k) is not None}


def trim_item(item) -> dict:
    """One report item, trimmed to what the progress UI shows."""
    return _trim(item, _ITEM_FIELDS)


def trim_unknown(item) -> dict:
    """One unknown-list item, trimmed to what the progress UI shows."""
    return _trim(item, _UNKNOWN_FIELDS)


def load_progress(run_dir) -> dict | None:
    """Parsed review_progress.json for a run dir, or None.

    Unreadable, malformed or wrong-shaped files are treated as 'no
    progress yet' — never an error.
    """
    try:
        data = json.loads(
            (Path(run_dir) / PROGRESS_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != PROGRESS_VERSION:
        return None
    return data


class ReviewProgress:
    """In-memory progress state + atomic file writes for one run."""

    def __init__(self, run_dir, run_id=None, model_info=None):
        self.run_dir = Path(run_dir)
        self._started = time.monotonic()
        self.state = {
            "version": PROGRESS_VERSION,
            "run_id": run_id,
            "model": dict(model_info or {}),
            "status": _RUNNING,
            "started_at": runtime.now(),
            "ended_at": None,
            "error": None,
            # Static evidence (set once the engine finishes): the
            # per-hunk mapping from hunk_evidence.build_hunk_evidence,
            # items trimmed. "hunks" lists only hunks with >= 1 item.
            "evidence": {"hunks": [], "global_items": [],
                         "unknown": [], "stats": {}},
            "events": [],
            "counts": {"model_requests": 0, "spot_checks": 0,
                       "tokens_in": 0, "tokens_out": 0},
            # Live verdicts landed so far (record_verdicts), one
            # entry per verdict: provisional until set_final copies
            # the assembled verdicts into "verdicts" below.
            "verdicts_so_far": [],
            # Final verdicts (set_final only): one or more per hunk
            # (one per issue), copied from review.json. None while
            # the run is alive.
            "verdicts": None,
            "verdict_counts": None,
        }

    # -- state ----------------------------------------------------------

    def to_dict(self) -> dict:
        return json.loads(json.dumps(self.state, ensure_ascii=False))

    def _now_rel(self) -> float:
        return round(time.monotonic() - self._started, 3)

    def write(self) -> None:
        """Atomic write of the current state. Best-effort: never raises."""
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            runtime.write_json(self.run_dir / PROGRESS_FILENAME, self.state)
        except Exception:
            pass

    def _event(self, event_type, **fields):
        event = {"seq": len(self.state["events"]) + 1,
                 "at": runtime.now(), "t": self._now_rel(),
                 "type": event_type}
        event.update(fields)
        self.state["events"].append(event)
        return event

    # -- recording ------------------------------------------------------

    def set_evidence(self, evidence) -> None:
        """Store the per-hunk evidence mapping (trimmed items)."""
        ev = evidence or {}
        self.state["evidence"] = {
            "hunks": [{
                "file": h.get("file"), "hunk": h.get("hunk"),
                "header": h.get("header"),
                "items": [trim_item(it) for it in (h.get("items") or [])],
            } for h in (ev.get("hunks") or [])],
            "global_items": [{
                "item": trim_item(e.get("item") or {}),
                "hunk": e.get("hunk"),
            } for e in (ev.get("global_items") or [])],
            "unknown": [trim_unknown(u) for u in (ev.get("unknown") or [])],
            "stats": dict(ev.get("stats") or {}),
        }
        self.write()

    def record_stage(self, stage, status) -> None:
        self._event("stage", stage=stage, status=status)
        self.write()

    def record_model_request(self, n, duration_ms, tool_calls,
                             usage=None, error=None) -> None:
        """One model request (one adapter call(), retries included).

        tool_calls: names of the tools the model asked for (or [] when
        it answered directly). usage: the provider's usage dict (only
        token counts are kept).
        """
        usage = usage or {}
        tokens_in = usage.get("input_tokens")
        if tokens_in is None:
            tokens_in = usage.get("prompt_tokens") or 0
        tokens_out = usage.get("output_tokens")
        if tokens_out is None:
            tokens_out = usage.get("completion_tokens") or 0
        self._event("model_request", n=n, duration_ms=int(duration_ms),
                    tool_calls=[str(t) for t in (tool_calls or [])],
                    tokens_in=int(tokens_in or 0),
                    tokens_out=int(tokens_out or 0),
                    error=(str(error)[:200] if error else None))
        counts = self.state["counts"]
        counts["model_requests"] += 1
        counts["tokens_in"] += int(tokens_in or 0)
        counts["tokens_out"] += int(tokens_out or 0)
        self.write()

    def record_spot_check(self, request, result) -> None:
        """One spot check (request + ok/error). No output text is kept:
        the code it read may contain secrets; run.json already holds
        the output for diagnosis."""
        request = request or {}
        result = result or {}
        self._event("spot_check", anchor=request.get("anchor"),
                    kind=request.get("kind"), path=request.get("path"),
                    pattern=request.get("pattern"),
                    ok=bool(result.get("ok")),
                    error=(str(result.get("error") or "")[:200]
                           or None))
        self.state["counts"]["spot_checks"] += 1
        self.write()

    def record_verdicts(self, delta) -> None:
        """Verdicts landed by one submission batch (live, provisional).

        delta: [{file, hunk, verdict, issue}] — only these fields are
        kept (no reason text; the final verdicts carry it). Appended
        to verdicts_so_far in landing order; set_final's assembled
        verdicts supersede them at the end of the run.
        """
        clean = []
        for item in (delta or []):
            if not isinstance(item, dict):
                continue
            clean.append({
                "file": item.get("file"), "hunk": item.get("hunk"),
                "verdict": item.get("verdict"),
                "issue": str(item.get("issue") or "")[:120],
            })
        if not clean:
            return
        self.state.setdefault("verdicts_so_far", []).extend(clean)
        self._event("verdicts", count=len(clean))
        self.write()

    def set_final(self, review=None, status="completed", error=None) -> None:
        """Close the run: status + final verdicts from review.json.

        review is the assembled review dict (or None when the run
        ended before any verdicts existed). Verdicts are stored as
        they appear in review.json; the dashboard joins them to hunks
        via hunk_states().
        """
        verdicts = None
        counts = None
        if isinstance(review, dict):
            raw = review.get("verdicts") or []
            verdicts = [{
                "id": v.get("id"),
                "file": (v.get("hunk_ref") or {}).get("file"),
                "hunk": (v.get("hunk_ref") or {}).get("hunk"),
                "header": (v.get("hunk_ref") or {}).get("header"),
                "verdict": v.get("verdict"),
                "scope": v.get("scope"),
                "reason": v.get("reason") or "",
                "issue": v.get("issue") or "",
                "missing": v.get("missing"),
                "report_item_refs": list(v.get("report_item_refs") or []),
            } for v in raw if isinstance(v, dict)]
            counts = {"risk": 0, "not_risk": 0, "undetermined": 0,
                      "total": len(verdicts)}
            for v in verdicts:
                key = v["verdict"] if v["verdict"] in counts else "undetermined"
                counts[key] += 1
        self.state["status"] = status
        self.state["ended_at"] = runtime.now()
        self.state["error"] = str(error)[:500] if error else None
        self.state["verdicts"] = verdicts
        self.state["verdict_counts"] = counts
        self.write()


# -- hunk states (dashboard view model) ---------------------------------

def hunk_states(hunk_refs, progress):
    """One display row per hunk: status + evidence + verdict.

    hunk_refs: [{"file", "hunk", "header"}] in diff order (from the
    run's status.json). progress: a progress doc (or None for a run
    with no progress file: every hunk is pending, no evidence).

    status is honest about what is known when:
      "judged"  — a final verdict exists for this hunk;
      "probed"  — no verdict yet, but a spot check anchored to it;
      "pending" — neither (the model may still have read its evidence:
                   the evidence was in the first message, so "pending"
                   means "not yet judged", not "not yet seen").
    """
    progress = progress or {}
    evidence = progress.get("evidence") or {}
    by_hunk = {}
    for h in (evidence.get("hunks") or []):
        by_hunk[(h.get("file"), h.get("hunk"))] = h
    verdicts = {}
    for v in (progress.get("verdicts") or []):
        verdicts.setdefault((v.get("file"), v.get("hunk")), []).append(v)
    probed = {}
    for e in (progress.get("events") or []):
        if e.get("type") != "spot_check":
            continue
        anchor = e.get("anchor") or ""
        if not anchor.startswith("hunk:"):
            continue
        rest = anchor[len("hunk:"):]
        file_part, _, num = rest.rpartition(":")
        try:
            probed.setdefault((file_part, int(num)), []).append(e)
        except ValueError:
            continue
    rows = []
    for h in (hunk_refs or []):
        key = (h.get("file"), h.get("hunk"))
        ev = by_hunk.get(key) or {}
        hunk_verdicts = verdicts.get(key) or []
        checks = probed.get(key) or []
        if hunk_verdicts:
            status = "judged"
        elif checks:
            status = "probed"
        else:
            status = "pending"
        rows.append({
            "file": h.get("file"), "hunk": h.get("hunk"),
            "header": h.get("header"),
            "status": status,
            # "verdicts": every verdict for this hunk (one per issue).
            # "verdict" keeps the first one for older dashboard code.
            "verdict": hunk_verdicts[0] if hunk_verdicts else None,
            "verdicts": [dict(v) for v in hunk_verdicts],
            "evidence": [dict(it) for it in (ev.get("items") or [])],
            "probed_by": [{
                "seq": c.get("seq"), "at": c.get("at"), "t": c.get("t"),
                "anchor": c.get("anchor"), "kind": c.get("kind"),
                "path": c.get("path"), "pattern": c.get("pattern"),
                "ok": c.get("ok"), "error": c.get("error"),
            } for c in checks],
        })
    return rows


# -- recorder wrappers (runner side, no reviewer.py change) --------------

class RecordingAdapter:
    """Model adapter wrapper that records every call() as one event.

    Delegates everything else (config, supports_structured_output,
    ...) to the wrapped adapter via __getattr__, so the reviewer
    cannot tell it is wrapped. Failures are recorded too (error set,
    then re-raised unchanged).
    """

    def __init__(self, adapter, progress):
        self._adapter = adapter
        self._progress = progress
        self._calls = 0

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    def call(self, messages, tools=None, response_format=None, timeout=120):
        self._calls += 1
        n = self._calls
        started = time.monotonic()
        try:
            content, tool_calls, usage = self._adapter.call(
                messages, tools=tools, response_format=response_format,
                timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - record, then re-raise
            self._progress.record_model_request(
                n, int((time.monotonic() - started) * 1000), [],
                usage=None, error=exc)
            raise
        names = [tc.get("name") for tc in (tool_calls or [])
                 if isinstance(tc, dict) and tc.get("name")]
        self._progress.record_model_request(
            n, int((time.monotonic() - started) * 1000), names,
            usage=usage if isinstance(usage, dict) else None)
        return content, tool_calls, usage


def recording_spot_check(progress, fn):
    """Wrap a spot_check callback so each call is recorded."""
    def _recorded(request):
        result = fn(request)
        try:
            progress.record_spot_check(request, result)
        except Exception:
            pass
        return result
    return _recorded
