"""Human approval gate for review-4 (review-unit model).

Before the reviewer stage, when ``--require-approval`` is on, the
runner writes the *exact* prompt the model is about to receive to
``<run_dir>/gate/<unit_id>/prompt_bundle.json`` (plus
``gate/<unit_id>/status.json`` = waiting_approval) and polls
``gate/<unit_id>/decision.json`` every 2 s until a human approves or
rejects (dashboard ``POST /api/runs/<id>/gate/approve|reject`` writes
that file). Approved: the run continues into the reviewer stage.
Rejected: the run ends cleanly with status ``rejected`` and no model
call is made. The gate waits indefinitely; Ctrl-C interrupts it.

Review units: today one run has one unit (``unit-1``, kind ``full`` =
the whole MR). After Hunk batching lands, each batch is a unit of
kind ``batch`` with its own hunks and its own gate directory — the
functions here already take a unit, so no shape change is needed then.

Secrets: the prompt never contains an API key (the adapter adds the
``Authorization`` header at call time, it is not part of the prompt).
Before writing, :func:`scrub_bundle` redacts any credential material
it can see (the adapter key, when the reviewer exposes it) from the
stored copy and records how many redactions happened. The stored
bundle is a copy for human inspection; the prompt actually sent to
the model is unaffected.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

# runtime.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import runtime  # noqa: E402

from . import diffparse  # noqa: E402
from .report import estimate_tokens, get_report_page  # noqa: E402
from .registry import validate_run_id, validate_unit_id  # noqa: E402

GATE_POLL_INTERVAL = 2.0
GATE_PAGE_SIZE = 20  # same page size the runner wires into the reviewer
REDACTED = "[REDACTED]"

# Section markers of Reviewer.build_prompt's user message, in order.
# Used to split the built message back into measurable parts without
# duplicating the prompt rendering.
_PART_MARKERS = (
    ("mr_description", "# MR 描述\n"),
    ("rules", "# 仓库规则（判断上下文，不是工具）\n"),
    ("diff", "# Diff（本次变更）\n```diff\n"),
    ("report_page_1", "# 影响报告（第 "),
    ("unknown", "# 未知清单（程序算不出来的东西）\n"),
)


class GateRejected(RuntimeError):
    """The approval gate decision was 'rejected'."""


def make_unit(unit_id: str = "unit-1", kind: str = "full",
              hunk_refs: list[dict] | None = None) -> dict:
    """One review unit: an id, a kind, and the hunks it covers."""
    return {"unit_id": unit_id, "kind": kind,
            "hunks": [dict(h) for h in (hunk_refs or [])],
            "status": "pending", "created_at": runtime.now()}


# ---------------------------------------------------------------- bundle

def _adapter_secrets(reviewer) -> list[str]:
    """Credential strings visible on the reviewer (adapter key).

    Only used for the scrub check; the values are never written anywhere.
    """
    secrets: list[str] = []
    adapter = getattr(reviewer, "model_adapter", None)
    key = getattr(getattr(adapter, "config", None), "api_key", None)
    if isinstance(key, str) and len(key) >= 8:
        secrets.append(key)
    return secrets


def scrub_bundle(bundle: dict, secrets: list[str]) -> tuple[dict, int]:
    """Redact credential material from a bundle copy.

    Returns (bundle, redactions). Only secrets of length >= 8 are
    considered, so short strings cannot false-positive. The bundle is
    serialized once and scanned as text, so a secret hiding in any
    field (diff, report, description) is caught.
    """
    text = json.dumps(bundle, ensure_ascii=False)
    redactions = 0
    for secret in secrets or []:
        if not isinstance(secret, str) or len(secret) < 8:
            continue
        count = text.count(secret)
        if count:
            text = text.replace(secret, REDACTED)
            redactions += count
    if not redactions:
        return bundle, 0
    return json.loads(text), redactions


def _initial_page(reviewer, report: dict) -> dict:
    """The report page 1 the reviewer will see (same source the runner
    wires into reviewer.get_page: 20 items per page, unknown in full)."""
    get_page = getattr(reviewer, "get_page", None)
    if callable(get_page):
        try:
            page = dict(get_page(1))
            page.setdefault("unknown", list(report.get("unknown") or []))
            return page
        except Exception:  # noqa: BLE001 - fall back to a direct page
            pass
    page = get_report_page(report, 1, GATE_PAGE_SIZE)
    page.setdefault("unknown", list(report.get("unknown") or []))
    return page


def _fallback_messages(diff_text, page, mr_description):
    """User message for reviewers without build_prompt (test fakes).

    Same sections as the real prompt, rendered from the same parts.
    """
    try:
        from .reviewer import _render_items as _ri, _render_unknown as _ru
        items_text, unknown_text = _ri(page.get("items")), _ru(page.get("unknown"))
    except Exception:  # noqa: BLE001 - rendering is best-effort here
        items_text = json.dumps(page.get("items") or [], ensure_ascii=False)
        unknown_text = json.dumps(page.get("unknown") or [], ensure_ascii=False)
    user = (
        "# MR 描述\n" + (mr_description or "（无）") + "\n\n"
        "# 仓库规则（判断上下文，不是工具）\n（无）\n\n"
        "# Diff（本次变更）\n```diff\n" + diff_text + "\n```\n\n"
        f"# 影响报告（第 {page.get('page', 1)} 页，共 {page.get('page_count', 1)} 页）\n"
        + items_text + "\n\n"
        "# 未知清单（程序算不出来的东西）\n" + unknown_text + "\n"
    )
    return [{"role": "system",
             "content": "（评审员未提供 build_prompt，系统提示不可见）"},
            {"role": "user", "content": user}]


def _split_parts(messages: list[dict]) -> list[dict]:
    """Split the built messages into named parts with sizes.

    The system message is the instructions part; the user message is
    split on the section markers build_prompt emits. Unknown layout
    degrades to one part per message instead of failing.
    """
    parts: list[dict] = []
    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content", "") or ""
        if role == "system":
            parts.append({"name": "instructions", "chars": len(content),
                          "tokens_est": estimate_tokens(content)})
            continue
        if role != "user":
            parts.append({"name": role, "chars": len(content),
                          "tokens_est": estimate_tokens(content)})
            continue
        positions = []
        for name, marker in _PART_MARKERS:
            idx = content.find(marker)
            if idx >= 0:
                positions.append((idx, name, marker))
        positions.sort()
        if not positions:
            parts.append({"name": "user", "chars": len(content),
                          "tokens_est": estimate_tokens(content)})
            continue
        for i, (idx, name, marker) in enumerate(positions):
            start = idx + len(marker)
            end = positions[i + 1][0] if i + 1 < len(positions) else len(content)
            text = content[start:end]
            if name == "diff":
                # The section is diff + "\n```\n\n" (build_prompt adds one
                # newline after the diff, then the closing fence). Strip
                # the fence and that one added newline to recover the
                # diff text exactly.
                if text.endswith("```\n\n"):
                    text = text[:-5]
                elif text.endswith("```"):
                    text = text[:-3]
                if text.endswith("\n"):
                    text = text[:-1]
            parts.append({"name": name, "chars": len(text),
                          "tokens_est": estimate_tokens(text)})
    return parts


def build_prompt_bundle(*, reviewer, diff_text: str, report: dict,
                        mr_description: str | None, model_info: dict | None,
                        packet, unit: dict) -> dict:
    """Build the approval bundle for one review unit.

    ``messages`` is exactly what the reviewer is about to send: the
    real Reviewer's build_prompt output when available, else the
    fallback rendering of the same parts. ``parts`` measures each
    section; ``hunks`` lists the unit's hunks with sizes.
    """
    page = _initial_page(reviewer, report)
    build_prompt = getattr(reviewer, "build_prompt", None)
    if callable(build_prompt):
        messages = build_prompt(diff_text, page, mr_description or "", "")
        prompt_source = "reviewer"
    else:
        messages = _fallback_messages(diff_text, page, mr_description)
        prompt_source = "fallback"
    try:
        from .reviewer import TOOLS as _TOOLS
        tools = json.loads(json.dumps(_TOOLS, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - tools are informational here
        tools = []
    hunks = diffparse.hunk_summaries(packet)
    unit_hunks = {(h.get("file"), h.get("hunk"))
                  for h in (unit or {}).get("hunks") or []}
    if unit_hunks:
        hunks = [h for h in hunks
                 if (h["file"], h["hunk"]) in unit_hunks]
    parts = _split_parts(messages)
    total_chars = sum(len((m.get("content") or "")) for m in messages)
    bundle = {
        "unit_id": (unit or {}).get("unit_id", "unit-1"),
        "kind": (unit or {}).get("kind", "full"),
        "diff_scope": "full" if (unit or {}).get("kind", "full") == "full" else "unit",
        "model": dict(model_info or {}),
        "created_at": runtime.now(),
        "prompt_source": prompt_source,
        "messages": messages,
        "tools": tools,
        "parts": parts,
        "hunks": hunks,
        "report": {"page": page.get("page", 1),
                   "page_count": page.get("page_count", 1),
                   "total_items": page.get("total_items", len(page.get("items") or [])),
                   "items_on_page": len(page.get("items") or []),
                   "unknown_items": len(page.get("unknown") or [])},
        "totals": {"chars": total_chars,
                   "tokens_est": sum(p["tokens_est"] for p in parts)},
        "secret_redactions": 0,
    }
    scrubbed, redactions = scrub_bundle(bundle, _adapter_secrets(reviewer))
    scrubbed["secret_redactions"] = redactions
    return scrubbed


# ---------------------------------------------------------------- files

def gate_dir_for(run_dir: str | Path, unit_id: str) -> Path:
    return Path(run_dir) / "gate" / validate_unit_id(unit_id)


def write_gate_files(run_dir: str | Path, unit: dict, bundle: dict) -> Path:
    """Write prompt_bundle.json + status.json (waiting_approval) for a unit."""
    unit_id = validate_unit_id((unit or {}).get("unit_id") or "unit-1")
    gate_dir = gate_dir_for(run_dir, unit_id)
    gate_dir.mkdir(parents=True, exist_ok=True)
    runtime.write_json(gate_dir / "prompt_bundle.json", bundle)
    runtime.write_json(gate_dir / "status.json", {
        "unit_id": unit_id, "kind": (unit or {}).get("kind", "full"),
        "status": "waiting_approval", "created_at": runtime.now(),
        "bundle_path": f"gate/{unit_id}/prompt_bundle.json"})
    return gate_dir


def read_gate_status(run_dir: str | Path, unit_id: str) -> dict | None:
    try:
        data = json.loads((gate_dir_for(run_dir, unit_id) / "status.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_prompt_bundle(run_dir: str | Path, unit_id: str) -> dict | None:
    try:
        data = json.loads((gate_dir_for(run_dir, unit_id) / "prompt_bundle.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_decision(gate_dir: str | Path) -> dict | None:
    """The decision dict, or None when undecided / malformed.

    Malformed files are treated as 'not yet decided' (the dashboard
    writes atomically, so a partial file means a write in flight).
    """
    try:
        data = json.loads((Path(gate_dir) / "decision.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("decision") not in ("approved", "rejected"):
        return None
    return data


def decide(gate_dir: str | Path, decision: str, by: str = "dashboard",
           note: str | None = None) -> dict:
    """Record a decision. First decision wins; later calls return the
    existing one without overwriting."""
    if decision not in ("approved", "rejected"):
        raise ValueError(f"decision must be approved or rejected, got {decision!r}")
    existing = read_decision(gate_dir)
    if existing is not None:
        return dict(existing, already=True)
    record = {"decision": decision, "by": by, "at": runtime.now(),
              "note": note}
    Path(gate_dir).mkdir(parents=True, exist_ok=True)
    runtime.write_json(Path(gate_dir) / "decision.json", record)
    return record


def wait_for_decision(gate_dir: str | Path,
                      poll_interval: float = GATE_POLL_INTERVAL) -> dict:
    """Block until decision.json appears. Returns the decision dict on
    approval; raises GateRejected on rejection. Ctrl-C propagates."""
    gate_dir = Path(gate_dir)
    while True:
        decision = read_decision(gate_dir)
        if decision is not None:
            if decision["decision"] == "approved":
                return decision
            raise GateRejected(
                f"review unit rejected at approval gate "
                f"(by {decision.get('by')}, at {decision.get('at')})")
        time.sleep(poll_interval)


def waiting_units(run_dir: str | Path) -> list[str]:
    """Unit ids whose gate status is waiting_approval."""
    gate_root = Path(run_dir) / "gate"
    out = []
    if not gate_root.is_dir():
        return out
    for entry in sorted(gate_root.iterdir()):
        if not entry.is_dir():
            continue
        status = read_gate_status(run_dir, entry.name)
        if status and status.get("status") == "waiting_approval":
            out.append(entry.name)
    return out
