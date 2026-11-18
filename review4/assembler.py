"""Assemble the final Review from report + reviewer output (stdlib only).

assemble(report_dict, review_dict, hunk_refs=None) -> (review_dict, actions)

  - dedupe: same hunk + same issue label + same report-item refs keeps
    one verdict (different issues on one hunk are kept);
  - citation check: verdicts citing unknown report items are dropped
    (schemas.validate_review(report=...) is the oracle);
  - scope check: risk cannot pair with out_of_scope / preexisting_unaffected;
  - completeness: every diff hunk has a verdict, or is listed as uncovered
    in limitations (hunk_refs comes from diffparse; when omitted, the
    check is skipped);
  - header.partial is set whenever anything was dropped, anything is
    uncovered, or the report itself is partial.

The assembler never invents a judgement: dropped verdicts are not
replaced (the hunk is listed as uncovered), and undetermined verdicts
keep their missing reason (filled with a default only when absent).
"""
from __future__ import annotations

import copy

from . import schemas
from .eval import normalize_issue


class Assembler:
    """Object wrapper around :func:`assemble` for the Runner/trigger.

    The Runner calls ``assembler.assemble(report, review, hunk_refs)``;
    this passes the hunk refs through so the completeness check runs.
    """

    def assemble(self, report_dict, review_dict, hunk_refs=None):
        return assemble(report_dict, review_dict, hunk_refs=hunk_refs)


def _hunk_key(v):
    h = v.get("hunk_ref") or {}
    return (h.get("file"), h.get("hunk"))


def assemble(report_dict, review_dict, hunk_refs=None):
    """Assemble the final Review dict. Returns (review_dict, actions).

    actions: [{"action", "verdict_id"?, "detail"}] — one entry per
    dedupe / drop / fix / uncovered hunk, for run.json verification.
    """
    report = report_dict or {}
    review = copy.deepcopy(review_dict or {})
    actions: list[dict] = []
    limitations: list[str] = list(review.get("limitations") or [])

    report_ids = {x.get("id") for x in (report.get("items") or [])
                  if isinstance(x, dict)}
    hunk_set = None
    if hunk_refs is not None:
        hunk_set = {(h.get("file"), h.get("hunk")) for h in hunk_refs}

    # -- header ---------------------------------------------------------
    header = review.setdefault("header", {})
    report_header = report.get("header") or {}
    fixed = []
    for key in ("snapshot_sha", "diff_sha"):
        if not header.get(key) and report_header.get(key):
            header[key] = report_header[key]
            fixed.append(key)
    if not header.get("report_sha"):
        header["report_sha"] = schemas.canonical_sha256(report)
        fixed.append("report_sha")
    if fixed:
        actions.append({"action": "header_fixed",
                        "detail": f"filled header fields from report: {', '.join(fixed)}"})
    review["protocol"] = schemas.PROTOCOL
    review["protocol_version"] = schemas.PROTOCOL_VERSION

    # -- per-verdict checks ----------------------------------------------
    kept: list[dict] = []
    seen_keys: set = set()
    for v in review.get("verdicts") or []:
        vid = v.get("id") or "?"
        hunk = v.get("hunk_ref") or {}
        if not isinstance(hunk, dict) or not isinstance(hunk.get("file"), str) \
                or not isinstance(hunk.get("hunk"), int) \
                or not isinstance(hunk.get("header"), str):
            actions.append({"action": "drop_invalid_verdict", "verdict_id": vid,
                            "detail": "bad hunk_ref"})
            limitations.append(f"verdict {vid} dropped: bad hunk_ref")
            continue
        if hunk_set is not None and _hunk_key(v) not in hunk_set:
            actions.append({"action": "drop_invalid_verdict", "verdict_id": vid,
                            "detail": f"hunk {hunk['file']}:{hunk['hunk']} not in diff"})
            limitations.append(
                f"verdict {vid} dropped: hunk {hunk['file']}:{hunk['hunk']} not in diff")
            continue
        if v.get("verdict") not in schemas.VERDICTS:
            actions.append({"action": "drop_invalid_verdict", "verdict_id": vid,
                            "detail": f"bad verdict {v.get('verdict')!r}"})
            limitations.append(f"verdict {vid} dropped: bad verdict {v.get('verdict')!r}")
            continue
        if v.get("scope") not in schemas.SCOPES:
            actions.append({"action": "drop_invalid_verdict", "verdict_id": vid,
                            "detail": f"bad scope {v.get('scope')!r}"})
            limitations.append(f"verdict {vid} dropped: bad scope {v.get('scope')!r}")
            continue
        if v.get("verdict") == "risk" and v.get("scope") in (
                "out_of_scope", "preexisting_unaffected"):
            actions.append({"action": "drop_scope_conflict", "verdict_id": vid,
                            "detail": f"risk cannot have scope {v['scope']}"})
            limitations.append(
                f"verdict {vid} dropped: risk cannot have scope {v['scope']}")
            continue
        if not isinstance(v.get("reason"), str) or not v["reason"]:
            actions.append({"action": "drop_invalid_verdict", "verdict_id": vid,
                            "detail": "empty reason"})
            limitations.append(f"verdict {vid} dropped: empty reason")
            continue
        refs = v.get("report_item_refs")
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            actions.append({"action": "drop_invalid_verdict", "verdict_id": vid,
                            "detail": "bad report_item_refs"})
            limitations.append(f"verdict {vid} dropped: bad report_item_refs")
            continue
        unknown_refs = [r for r in refs if r not in report_ids]
        if unknown_refs:
            actions.append({"action": "drop_unknown_citation", "verdict_id": vid,
                            "detail": f"cites unknown report items {unknown_refs}"})
            limitations.append(
                f"verdict {vid} dropped: cites unknown report items {unknown_refs}")
            continue
        if v.get("verdict") == "undetermined":
            if not isinstance(v.get("missing"), str) or not v["missing"]:
                v["missing"] = "undetermined: missing reason not provided"
                actions.append({"action": "fill_missing", "verdict_id": vid,
                                "detail": "undetermined without missing; default filled"})
        elif v.get("missing") is not None:
            v["missing"] = None
            actions.append({"action": "fix_missing", "verdict_id": vid,
                            "detail": "missing is only for undetermined; cleared"})
        key = (_hunk_key(v), normalize_issue(v.get("issue") or ""),
               tuple(sorted(refs)))
        if key in seen_keys:
            actions.append({"action": "dedupe", "verdict_id": vid,
                            "detail": f"duplicate of an earlier verdict for "
                                      f"{hunk['file']}:{hunk['hunk']} "
                                      f"(issue {v.get('issue') or ''!r}) citing "
                                      f"{sorted(refs)}"})
            limitations.append(
                f"duplicate verdict {vid} for {hunk['file']}:{hunk['hunk']} removed")
            continue
        seen_keys.add(key)
        kept.append(v)

    # -- renumber (ids must stay unique after drops) ----------------------
    renumbered = False
    for i, v in enumerate(kept):
        new_id = f"V-{i + 1:03d}"
        if v.get("id") != new_id:
            renumbered = True
        v["id"] = new_id
    if renumbered:
        actions.append({"action": "renumber",
                        "detail": "verdict ids renumbered after drops"})

    review["verdicts"] = kept

    # -- coverage follows kept verdicts ----------------------------------
    # A dropped verdict must not leave its hunk marked judged: rebuild
    # coverage from the verdicts that survived (no verdict ids are
    # stored in coverage, so renumbering needs no remap). When the
    # caller did not pass hunk_refs, coverage is left as-is.
    if hunk_refs is not None and isinstance(review.get("coverage"), list) \
            and review["coverage"]:
        review["coverage"] = schemas.build_coverage(kept, hunk_refs)

    # -- completeness ------------------------------------------------------
    if hunk_set is not None:
        covered = {_hunk_key(v) for v in kept}
        for h in hunk_refs:
            key = (h.get("file"), h.get("hunk"))
            if key not in covered:
                actions.append({"action": "uncovered_hunk",
                                "detail": f"hunk {key[0]}:{key[1]} has no verdict"})
                limitations.append(f"hunk {key[0]}:{key[1]} has no verdict")

    # -- report partial propagates -----------------------------------------
    if (report.get("header") or {}).get("partial"):
        actions.append({"action": "report_partial",
                        "detail": "report header.partial is true"})
        limitations.append("report is partial: some fact modules did not complete")

    # -- final validation (defence in depth) -------------------------------
    review["limitations"] = limitations
    errors = schemas.validate_review(review, report)
    partial = bool(actions) or bool(errors)
    if errors:
        limitations.extend(f"assembler self-check: {e}" for e in errors)
        review["limitations"] = limitations
    review["header"]["partial"] = partial
    return review, actions
