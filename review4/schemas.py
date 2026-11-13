"""Data contracts for protocol review-4-fact-engine (stdlib only).

Three contracts, all versioned JSON:
  ImpactReport  FactEngine -> Reviewer
  Review        Reviewer (+Assembler) -> review.json
  RunRecord     Runner -> run.json (audit log, frozen after run)

Validation is explicit (validate_* returns a list of error strings;
empty means valid). No string matching is used anywhere for grading.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

from . import ENGINE_VERSION, PROTOCOL, PROTOCOL_VERSION

CONFIDENCES = ("confirmed", "heuristic")
MODULE_STATUSES = ("done", "skipped", "failed", "unknown")
VERDICTS = ("risk", "not_risk", "undetermined")
SCOPES = ("introduced", "triggered", "expanded", "preexisting_unaffected", "out_of_scope")
IMPACT_ESTIMATES = ("low", "medium", "high")


def canonical_sha256(value) -> str:
    """Stable digest of a JSON value (for report_sha / run identity)."""
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


# ---------------------------------------------------------------- ImpactReport

@dataclass
class ReportItem:
    id: str                    # e.g. R-001
    module: str                # e.g. impact_graph
    kind: str                  # e.g. caller / callee / type_break / test / rule_hit
    file: str | None           # repo-relative path, or None
    line: int | None           # 1-based, or None
    symbol: str | None         # symbol name, or None
    summary: str               # one line, fact only, no verdict
    source: str                # how it was computed, e.g. "codegraph impact sendMessage --json"
    confidence: str            # confirmed | heuristic
    cost_tokens: int = 0       # estimated tokens, for budget packing


@dataclass
class UnknownItem:
    id: str                    # e.g. U-001
    category: str              # dynamic_dispatch | string_route | native_bridge |
                               # cross_repo_contract | runtime_config | missing_dependency
    description: str
    affected_files: list[str] = field(default_factory=list)
    affected_symbols: list[str] = field(default_factory=list)
    impact_estimate: str = "medium"   # low | medium | high


@dataclass
class ModuleStat:
    status: str                # done | skipped | failed | unknown
    ms: int = 0
    items: int = 0
    error: str | None = None


@dataclass
class ImpactReport:
    header: dict               # snapshot_sha, diff_sha, base_sha, head_sha,
                               # engine_version, module_versions, generated_at, partial
    items: list[ReportItem] = field(default_factory=list)
    unknown: list[UnknownItem] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    stats: dict[str, ModuleStat] = field(default_factory=dict)
    protocol: str = PROTOCOL
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "ImpactReport":
        items = [ReportItem(**x) for x in d.get("items", [])]
        unknown = [UnknownItem(**x) for x in d.get("unknown", [])]
        stats = {k: ModuleStat(**v) for k, v in d.get("stats", {}).items()}
        return cls(header=d.get("header", {}), items=items, unknown=unknown,
                   limitations=list(d.get("limitations", [])), stats=stats,
                   protocol=d.get("protocol", PROTOCOL),
                   protocol_version=d.get("protocol_version", PROTOCOL_VERSION))

    def item_ids(self) -> set[str]:
        return {x.id for x in self.items}


def validate_report(d: dict) -> list[str]:
    errors: list[str] = []
    if d.get("protocol") != PROTOCOL:
        errors.append(f"protocol must be {PROTOCOL}")
    if d.get("protocol_version") != PROTOCOL_VERSION:
        errors.append(f"protocol_version must be {PROTOCOL_VERSION}")
    header = d.get("header")
    if not isinstance(header, dict):
        errors.append("header must be an object")
    else:
        for k in ("snapshot_sha", "diff_sha", "base_sha", "head_sha"):
            if not isinstance(header.get(k), str) or not header.get(k):
                errors.append(f"header.{k} must be a non-empty string")
        if header.get("engine_version") != ENGINE_VERSION:
            errors.append(f"header.engine_version must be {ENGINE_VERSION}")
    ids: set[str] = set()
    for i, item in enumerate(d.get("items", [])):
        if not isinstance(item, dict):
            errors.append(f"items[{i}] must be an object")
            continue
        if not isinstance(item.get("id"), str) or not item["id"]:
            errors.append(f"items[{i}].id must be a non-empty string")
        elif item["id"] in ids:
            errors.append(f"duplicate item id {item['id']}")
        else:
            ids.add(item["id"])
        if item.get("confidence") not in CONFIDENCES:
            errors.append(f"items[{i}].confidence must be one of {CONFIDENCES}")
        if not isinstance(item.get("cost_tokens"), int) or item["cost_tokens"] < 0:
            errors.append(f"items[{i}].cost_tokens must be a non-negative int")
        if not isinstance(item.get("summary"), str) or not item["summary"]:
            errors.append(f"items[{i}].summary must be a non-empty string")
    for i, item in enumerate(d.get("unknown", [])):
        if not isinstance(item, dict):
            errors.append(f"unknown[{i}] must be an object")
            continue
        if item.get("impact_estimate") not in IMPACT_ESTIMATES:
            errors.append(f"unknown[{i}].impact_estimate must be one of {IMPACT_ESTIMATES}")
    for k, v in (d.get("stats") or {}).items():
        if not isinstance(v, dict) or v.get("status") not in MODULE_STATUSES:
            errors.append(f"stats.{k}.status must be one of {MODULE_STATUSES}")
    return errors


# ---------------------------------------------------------------- Review

@dataclass
class HunkRef:
    file: str                  # repo-relative path
    hunk: int                  # 1-based hunk index within the file
    header: str                # e.g. @@ -1,3 +1,4 @@
    page: int | None = None    # diff page (planner_input), or None


@dataclass
class Verdict:
    id: str                    # e.g. V-001
    hunk_ref: HunkRef
    report_item_refs: list[str] = field(default_factory=list)
    verdict: str = "undetermined"   # risk | not_risk | undetermined
    scope: str = "introduced"       # introduced | triggered | expanded |
                                    # preexisting_unaffected | out_of_scope
    reason: str = ""
    missing: str | None = None      # only for undetermined: what fact is missing


@dataclass
class Review:
    header: dict               # snapshot_sha, diff_sha, report_sha, partial
    verdicts: list[Verdict] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)   # model_requests, tokens_in/out,
                                                # duration_ms, spot_checks_used
    protocol: str = PROTOCOL
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Review":
        verdicts = []
        for x in d.get("verdicts", []):
            x = dict(x)
            x["hunk_ref"] = HunkRef(**x["hunk_ref"])
            verdicts.append(Verdict(**x))
        return cls(header=d.get("header", {}), verdicts=verdicts,
                   limitations=list(d.get("limitations", [])),
                   stats=dict(d.get("stats", {})),
                   protocol=d.get("protocol", PROTOCOL),
                   protocol_version=d.get("protocol_version", PROTOCOL_VERSION))


def validate_review(d: dict, report: dict | None = None) -> list[str]:
    """Validate a Review dict. If a report dict is given, also check that
    every report_item_ref exists in the report (citation check)."""
    errors: list[str] = []
    if d.get("protocol") != PROTOCOL:
        errors.append(f"protocol must be {PROTOCOL}")
    if d.get("protocol_version") != PROTOCOL_VERSION:
        errors.append(f"protocol_version must be {PROTOCOL_VERSION}")
    header = d.get("header")
    if not isinstance(header, dict):
        errors.append("header must be an object")
    else:
        for k in ("snapshot_sha", "diff_sha", "report_sha"):
            if not isinstance(header.get(k), str) or not header.get(k):
                errors.append(f"header.{k} must be a non-empty string")
    report_ids = None
    if report is not None:
        report_ids = {x.get("id") for x in report.get("items", []) if isinstance(x, dict)}
    ids: set[str] = set()
    for i, v in enumerate(d.get("verdicts", [])):
        if not isinstance(v, dict):
            errors.append(f"verdicts[{i}] must be an object")
            continue
        if not isinstance(v.get("id"), str) or not v["id"]:
            errors.append(f"verdicts[{i}].id must be a non-empty string")
        elif v["id"] in ids:
            errors.append(f"duplicate verdict id {v['id']}")
        else:
            ids.add(v["id"])
        if v.get("verdict") not in VERDICTS:
            errors.append(f"verdicts[{i}].verdict must be one of {VERDICTS}")
        if v.get("scope") not in SCOPES:
            errors.append(f"verdicts[{i}].scope must be one of {SCOPES}")
        if v.get("verdict") == "risk" and v.get("scope") in ("out_of_scope", "preexisting_unaffected"):
            errors.append(f"verdicts[{i}]: risk cannot have scope {v.get('scope')}")
        if v.get("verdict") == "undetermined" and not isinstance(v.get("missing"), str):
            errors.append(f"verdicts[{i}]: undetermined requires a missing string")
        if v.get("verdict") != "undetermined" and v.get("missing") is not None:
            errors.append(f"verdicts[{i}]: missing is only for undetermined")
        hunk = v.get("hunk_ref")
        if not isinstance(hunk, dict) or not isinstance(hunk.get("file"), str) \
                or not isinstance(hunk.get("hunk"), int) or not isinstance(hunk.get("header"), str):
            errors.append(f"verdicts[{i}].hunk_ref must have file/hunk/header")
        refs = v.get("report_item_refs")
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            errors.append(f"verdicts[{i}].report_item_refs must be a list of strings")
        elif report_ids is not None:
            for r in refs:
                if r not in report_ids:
                    errors.append(f"verdicts[{i}] cites unknown report item {r}")
        if not isinstance(v.get("reason"), str) or not v["reason"]:
            errors.append(f"verdicts[{i}].reason must be a non-empty string")
    return errors


# ---------------------------------------------------------------- RunRecord

@dataclass
class RunRecord:
    run_id: str
    started_at: str
    ended_at: str | None = None
    snapshot: dict = field(default_factory=dict)
    stages: list[dict] = field(default_factory=list)        # name/status/ms
    fact_queries: list[dict] = field(default_factory=list)  # module/query/rows/ms
    model_requests: list[dict] = field(default_factory=list)
    spot_checks: list[dict] = field(default_factory=list)
    verification: dict = field(default_factory=dict)
    protocol: str = PROTOCOL
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "RunRecord":
        return cls(run_id=d["run_id"], started_at=d["started_at"],
                   ended_at=d.get("ended_at"), snapshot=dict(d.get("snapshot", {})),
                   stages=list(d.get("stages", [])),
                   fact_queries=list(d.get("fact_queries", [])),
                   model_requests=list(d.get("model_requests", [])),
                   spot_checks=list(d.get("spot_checks", [])),
                   verification=dict(d.get("verification", {})),
                   protocol=d.get("protocol", PROTOCOL),
                   protocol_version=d.get("protocol_version", PROTOCOL_VERSION))
