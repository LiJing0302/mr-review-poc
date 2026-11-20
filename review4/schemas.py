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
    end_line: int | None = None      # symbol span end (1-based inclusive),
                                     # symbol_* items only; attachment aid for
                                     # hunk_evidence, never rendered
    symbol_file: str | None = None   # definition file of `symbol`,
                                     # caller/callee items only; attachment
                                     # aid for hunk_evidence, never rendered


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
    undetermined_kind: str = ""     # "" = n/a (risk/not_risk) or legacy;
                                    # undetermined: model | not_executed | failed
                                    #   model: the model judged it unjudgeable
                                    #   not_executed: the run never reached it
                                    #     (budget out, input guard, early submit)
                                    #   failed: the run tried and broke
                                    #     (model error, timeout, unparseable)
    additional_hunk_refs: list = field(default_factory=list)
                                    # extra hunks this verdict also covers
                                    # (a risk spanning several hunks); the
                                    # primary hunk stays in hunk_ref.
    issue: str = ""                 # short issue label, one per verdict
                                    # ("token 不匹配", "每次调用新建容器").
                                    # Empty for legacy reviews. Verdicts on
                                    # the same hunk must have different
                                    # issues; the model side requires it,
                                    # the data layer keeps it optional.


@dataclass
class Review:
    header: dict               # snapshot_sha, diff_sha, report_sha, partial
    verdicts: list[Verdict] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)   # model_requests, tokens_in/out,
                                                # duration_ms, spot_checks_used
    coverage: list[dict] = field(default_factory=list)
                                                # one entry per diff hunk:
                                                # {"hunk_ref", "status"} with
                                                # status judged | not_executed
                                                # | failed (see build_coverage)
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
                   coverage=[dict(c) for c in d.get("coverage", [])],
                   protocol=d.get("protocol", PROTOCOL),
                   protocol_version=d.get("protocol_version", PROTOCOL_VERSION))


COVERAGE_STATUSES = ("judged", "not_executed", "failed")


def build_coverage(verdicts: list, hunk_refs: list) -> list[dict]:
    """One coverage entry per diff hunk, derived from the verdicts.

    A hunk may now carry several verdicts (one per issue). The status
    aggregates over the hunk's verdicts:
      judged: any verdict is risk / not_risk, or undetermined-kind=model
        (the model looked and could not decide) — including legacy
        undetermined with an empty kind;
      failed: the hunk has verdicts and every one is undetermined-failed
        (the run tried and broke);
      not_executed: no verdict at all, or undetermined-kind=not_executed
        (the run never reached it).
    No verdict id is stored (ids are renumbered by the assembler);
    the dashboard joins coverage to verdicts by hunk_ref.
    """
    by_hunk: dict = {}
    for v in verdicts or []:
        h = (v or {}).get("hunk_ref") or {}
        by_hunk.setdefault((h.get("file"), h.get("hunk")), []).append(v)
    out = []
    for h in hunk_refs or []:
        key = (h.get("file"), h.get("hunk"))
        vs = by_hunk.get(key) or []
        if not vs:
            status = "not_executed"
        elif any(_verdict_is_judged(v) for v in vs):
            status = "judged"
        elif all((v.get("undetermined_kind") or "") == "failed" for v in vs):
            status = "failed"
        else:
            status = "not_executed"
        out.append({"hunk_ref": {"file": h.get("file"), "hunk": h.get("hunk"),
                                 "header": h.get("header"),
                                 "page": h.get("page")},
                    "status": status})
    return out


def _verdict_is_judged(v: dict) -> bool:
    """True when a verdict counts as the hunk having been judged."""
    if (v or {}).get("verdict") != "undetermined":
        return True
    return ((v or {}).get("undetermined_kind") or "") in ("model", "")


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
        kind = v.get("undetermined_kind", "")
        if v.get("verdict") == "undetermined" and kind not in (
                "model", "not_executed", "failed", ""):
            errors.append(f"verdicts[{i}].undetermined_kind must be one of "
                          f"model/not_executed/failed (\"\" = legacy)")
        if v.get("verdict") != "undetermined" and kind not in ("", None):
            errors.append(f"verdicts[{i}].undetermined_kind must be empty "
                          f"unless undetermined")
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
        if "issue" in v and not isinstance(v.get("issue"), str):
            errors.append(f"verdicts[{i}].issue must be a string")
        extra = v.get("additional_hunk_refs", [])
        if not isinstance(extra, list) or any(
                not isinstance(x, dict) or not isinstance(x.get("file"), str)
                or not isinstance(x.get("hunk"), int)
                or not isinstance(x.get("header"), str) for x in extra):
            errors.append(f"verdicts[{i}].additional_hunk_refs must be a "
                          f"list of hunk refs")
    # One hunk may carry several verdicts (one per issue), but a hunk
    # with a risk cannot also claim not_risk: a risk means the hunk
    # is not risk-free. (The reviewer drops the not_risk first; this
    # is the defence-in-depth check.)
    by_hunk: dict = {}
    for v in d.get("verdicts", []):
        if not isinstance(v, dict):
            continue
        hunk = v.get("hunk_ref") or {}
        by_hunk.setdefault((hunk.get("file"), hunk.get("hunk")), []).append(v)
    for key, vs in by_hunk.items():
        kinds = {v.get("verdict") for v in vs}
        if "risk" in kinds and "not_risk" in kinds:
            errors.append(
                f"verdicts for hunk {key[0]}:{key[1]} include both risk "
                "and not_risk")
    coverage = d.get("coverage", [])
    if not isinstance(coverage, list):
        errors.append("coverage must be a list")
    else:
        for i, c in enumerate(coverage):
            if not isinstance(c, dict):
                errors.append(f"coverage[{i}] must be an object")
                continue
            hunk = c.get("hunk_ref")
            if not isinstance(hunk, dict) or not isinstance(hunk.get("file"), str) \
                    or not isinstance(hunk.get("hunk"), int) \
                    or not isinstance(hunk.get("header"), str):
                errors.append(f"coverage[{i}].hunk_ref must have file/hunk/header")
            if c.get("status") not in COVERAGE_STATUSES:
                errors.append(f"coverage[{i}].status must be one of "
                              f"{COVERAGE_STATUSES}")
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
    batches: list[dict] = field(default_factory=list)
                                                # one summary per review batch:
                                                # {batch_id, status, hunks,
                                                #  verdicts, tokens_in/out}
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
                   batches=list(d.get("batches", [])),
                   verification=dict(d.get("verification", {})),
                   protocol=d.get("protocol", PROTOCOL),
                   protocol_version=d.get("protocol_version", PROTOCOL_VERSION))
