"""Two-layer offline evaluation for review-4 (stdlib only).

Layer 0 fact recall: are the annotated facts (patterns) present in the
ImpactReport? Layer 1 judgment accuracy: do the reviewer verdicts match
the expected verdicts?

Fact matching is pattern matching (module/file/symbol/kind), never string
containment. A pattern field that is null/empty is a wildcard. A fact with
an item_id matches by report item id only.

Snapshot matching reuses the review_eval.py rule: the report/review must
match the fixed snapshot (base, head, diff_sha256) or evaluation refuses
to run.

Graph accuracy (precision/recall of the impact graph against a
compiler-generated call graph) is a stub: no ts_ast helper exists in the
repo yet, so graph_accuracy() raises NotImplementedError with an explicit
TODO. Nothing is fabricated.
"""
from __future__ import annotations

import difflib
import json
import random
import re
from pathlib import Path


# ---------------------------------------------------------------- annotations

def load_annotations(path):
    """Load and validate an annotations file (the extended fixture).

    Returns the parsed dict. Raises ValueError on any structural problem.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("annotations must be a JSON object")
    for key in ("base", "head", "diff_sha256", "cases"):
        if key not in data:
            raise ValueError(f"annotations missing {key!r}")
    if not isinstance(data["cases"], list) or not data["cases"]:
        raise ValueError("annotations cases must be a non-empty list")
    seen: set[str] = set()
    for case in data["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str):
            raise ValueError("each case must have a string id")
        if case["id"] in seen:
            raise ValueError(f"duplicate case id {case['id']!r}")
        seen.add(case["id"])
        for fact in case.get("facts", []) or []:
            if not isinstance(fact, dict) or not isinstance(fact.get("id"), str):
                raise ValueError(f"case {case['id']}: each fact must have a string id")
            if not isinstance(fact.get("module"), str) or not fact["module"]:
                raise ValueError(f"case {case['id']} fact {fact['id']}: module required")
            if not isinstance(fact.get("kind"), str) or not fact["kind"]:
                raise ValueError(f"case {case['id']} fact {fact['id']}: kind required")
    return data


def check_snapshot(report, review, annotations):
    """Raise ValueError unless report+review match the fixed snapshot.

    Same rule as review_eval.summarize: head, base and diff_sha256 must all
    match the annotations, otherwise the run is not the fixed snapshot.
    """
    errors: list[str] = []
    header = report.get("header", {}) if isinstance(report, dict) else {}
    if header.get("base_sha") != annotations["base"]:
        errors.append("report header.base_sha does not match annotations base")
    if header.get("head_sha") != annotations["head"]:
        errors.append("report header.head_sha does not match annotations head")
    if header.get("diff_sha") != annotations["diff_sha256"]:
        errors.append("report header.diff_sha does not match annotations diff_sha256")
    rheader = review.get("header", {}) if isinstance(review, dict) else {}
    if rheader.get("diff_sha") != annotations["diff_sha256"]:
        errors.append("review header.diff_sha does not match annotations diff_sha256")
    if errors:
        raise ValueError(
            "report/review do not match the fixed snapshot: " + "; ".join(errors))
    return True


# ---------------------------------------------------------------- fact matching

def _norm_path(value):
    """Repo-relative path, normalized for comparison (strip whitespace and
    one leading './'). This is normalization, not substring matching."""
    if not isinstance(value, str):
        return value
    value = value.strip()
    if value.startswith("./"):
        value = value[2:]
    return value


def fact_matches(fact, item):
    """Does report item match the annotated fact pattern?

    - If the fact has a non-empty item_id, match by report item id only.
    - Otherwise every non-empty pattern field (module, file, symbol, kind)
      must equal the item's value exactly. A null/empty field is a wildcard.
    - Never substring matching: file "src/chat.ts" does not match
      "src/chat.test.ts", symbol "send" does not match "sendMessage".
    """
    if not isinstance(fact, dict) or not isinstance(item, dict):
        return False
    item_id = fact.get("item_id")
    if item_id:
        return item.get("id") == item_id
    for field in ("module", "file", "symbol", "kind"):
        want = fact.get(field)
        if want is None or want == "":
            continue  # wildcard: not pinned yet (draft annotation)
        got = item.get(field)
        if field == "file":
            if _norm_path(got) != _norm_path(want):
                return False
        elif got != want:
            return False
    return True


def fact_recall(report, cases):
    """Per-case and overall fact recall (matched facts / annotated facts)."""
    items = report.get("items", []) if isinstance(report, dict) else []
    per_case = []
    total = 0
    matched_total = 0
    for case in cases:
        facts = case.get("facts", []) or []
        matched, missing = [], []
        for fact in facts:
            if any(fact_matches(fact, item) for item in items):
                matched.append(fact["id"])
            else:
                missing.append(fact["id"])
        total += len(facts)
        matched_total += len(matched)
        per_case.append({
            "id": case["id"],
            "total": len(facts),
            "matched": len(matched),
            "recall": (len(matched) / len(facts)) if facts else None,
            "matched_facts": matched,
            "missing_facts": missing,
        })
    return {
        "total": total,
        "matched": matched_total,
        "recall": (matched_total / total) if total else None,
        "per_case": per_case,
    }


# ---------------------------------------------------------------- judgment accuracy

def verdicts_for_case(case, verdicts):
    """Find the verdicts that judge this case.

    hunks non-empty: match by exact (file, hunk). Otherwise fall back to
    the case's fact files: any verdict whose hunk_ref.file is one of them
    counts as judging the case. If neither hunks nor fact files are pinned
    (draft annotation), no verdict matches and the case is unjudged.
    """
    hunks = case.get("hunks") or []
    if hunks:
        wanted = {(h.get("file"), h.get("hunk")) for h in hunks
                  if isinstance(h, dict)}
        return [v for v in verdicts
                if ((v.get("hunk_ref") or {}).get("file"),
                    (v.get("hunk_ref") or {}).get("hunk")) in wanted]
    files = {f.get("file") for f in case.get("facts", []) or [] if f.get("file")}
    if not files:
        return []
    return [v for v in verdicts if (v.get("hunk_ref") or {}).get("file") in files]


def judgment_accuracy(review, cases):
    """Per-case and overall judgment accuracy.

    A case is correct iff some matched verdict has the expected verdict AND
    scope. "undetermined" is counted separately: it is neither correct nor
    incorrect, even when the expected verdict is itself undetermined.
    Accuracy = correct / (correct + incorrect); undetermined, unjudged and
    no_expected cases are excluded from the denominator and reported apart.
    """
    verdicts = review.get("verdicts", []) if isinstance(review, dict) else []
    per_case = []
    correct = incorrect = undetermined = unjudged = no_expected = 0
    for case in cases:
        expected = case.get("expected_verdict") or {}
        matched = verdicts_for_case(case, verdicts)
        entry = {"id": case["id"],
                 "expected": expected or None,
                 "matched_verdicts": [v.get("id") for v in matched]}
        if not isinstance(expected.get("verdict"), str):
            entry["status"] = "no_expected"
            no_expected += 1
        elif not matched:
            entry["status"] = "unjudged"
            unjudged += 1
        elif all(v.get("verdict") == "undetermined" for v in matched):
            entry["status"] = "undetermined"
            undetermined += 1
        elif any(v.get("verdict") == expected.get("verdict")
                 and v.get("scope") == expected.get("scope") for v in matched):
            entry["status"] = "correct"
            correct += 1
        else:
            entry["status"] = "incorrect"
            incorrect += 1
        per_case.append(entry)
    judged = correct + incorrect
    return {
        "judged": judged,
        "correct": correct,
        "incorrect": incorrect,
        "undetermined": undetermined,
        "unjudged": unjudged,
        "no_expected": no_expected,
        "accuracy": (correct / judged) if judged else None,
        "per_case": per_case,
    }


# ---------------------------------------------------------------- evaluate

def evaluate(report, review, annotations_path):
    """Two-layer evaluation of one run.

    report/review are ImpactReport/Review dicts (to_dict form).
    Returns per-case details for both layers plus an unresolved list
    (missing facts + unjudged/undetermined/incorrect/no_expected cases),
    so one missed finding can be located to "report lacks the fact" vs
    "the fact was there but the verdict was wrong".
    """
    annotations = load_annotations(annotations_path)
    check_snapshot(report, review, annotations)
    recall = fact_recall(report, annotations["cases"])
    accuracy = judgment_accuracy(review, annotations["cases"])
    unresolved = []
    for entry in recall["per_case"]:
        for fact_id in entry["missing_facts"]:
            unresolved.append({"type": "missing_fact",
                               "case_id": entry["id"], "fact_id": fact_id})
    for entry in accuracy["per_case"]:
        if entry["status"] in ("unjudged", "undetermined", "incorrect", "no_expected"):
            unresolved.append({"type": f"{entry['status']}_case",
                               "case_id": entry["id"],
                               "expected": entry["expected"],
                               "matched_verdicts": entry["matched_verdicts"]})
    return {
        "annotations": {"name": annotations.get("name"),
                        "base": annotations["base"],
                        "head": annotations["head"],
                        "diff_sha256": annotations["diff_sha256"],
                        "status": annotations.get("annotations_status", "unknown"),
                        "cases": len(annotations["cases"])},
        "snapshot_match": True,
        "fact_recall": recall,
        "judgment_accuracy": accuracy,
        "unresolved": unresolved,
    }


# ---------------------------------------------------------------- A/B + gate

def compare_runs(a, b):
    """A/B comparison of two evaluate() results.

    Returns the deltas and per-case recall changes. The gate decision itself
    is the caller's: compare the delta against bootstrap_ci() on the
    per-case values (improvement must clear the 95% interval).
    """
    def _metric(result, layer, key):
        return (result or {}).get(layer, {}).get(key)

    def _delta(layer, key):
        av, bv = _metric(a, layer, key), _metric(b, layer, key)
        if av is None or bv is None:
            return None
        return bv - av

    def _direction(delta):
        if delta is None:
            return "unknown"
        if delta > 0:
            return "improved"
        if delta < 0:
            return "regressed"
        return "unchanged"

    a_cases = {c["id"]: c for c in a.get("fact_recall", {}).get("per_case", [])}
    b_cases = {c["id"]: c for c in b.get("fact_recall", {}).get("per_case", [])}
    case_changes = []
    for cid in sorted(set(a_cases) | set(b_cases)):
        ar = a_cases.get(cid, {}).get("recall")
        br = b_cases.get(cid, {}).get("recall")
        case_changes.append({"id": cid, "a_recall": ar, "b_recall": br,
                             "delta": (br - ar) if ar is not None and br is not None else None})
    recall_delta = _delta("fact_recall", "recall")
    acc_delta = _delta("judgment_accuracy", "accuracy")
    return {
        "a": {"fact_recall": _metric(a, "fact_recall", "recall"),
              "judgment_accuracy": _metric(a, "judgment_accuracy", "accuracy")},
        "b": {"fact_recall": _metric(b, "fact_recall", "recall"),
              "judgment_accuracy": _metric(b, "judgment_accuracy", "accuracy")},
        "delta": {"fact_recall": recall_delta, "judgment_accuracy": acc_delta},
        "direction": {"fact_recall": _direction(recall_delta),
                      "judgment_accuracy": _direction(acc_delta)},
        "per_case_recall": case_changes,
    }


def bootstrap_ci(values, n=1000, seed=0):
    """95% bootstrap confidence interval for the mean of `values`.

    Percentile method, deterministic (fixed seed by default) so the gate is
    reproducible. `values` must be a non-empty sequence of numbers
    (e.g. per-case recall 0/1, or per-case correct 0/1).
    """
    values = [float(v) for v in values]
    if not values:
        raise ValueError("bootstrap_ci requires at least one value")
    if n < 1:
        raise ValueError("bootstrap_ci requires n >= 1")
    rng = random.Random(seed)
    mean = sum(values) / len(values)
    means = []
    for _ in range(n):
        sample = [rng.choice(values) for _ in values]
        means.append(sum(sample) / len(sample))
    means.sort()
    lo = means[min(n - 1, int(0.025 * n))]
    hi = means[min(n - 1, int(0.975 * n))]
    return {"mean": mean, "lo": lo, "hi": hi, "n": n, "samples": len(values)}


# ---------------------------------------------------------------- graph accuracy (stub)

def graph_accuracy(report, compiler_graph=None):
    """Graph accuracy: precision/recall of the impact graph against a
    compiler-generated call graph.

    TODO (Phase 4): not implemented — no ts_ast helper exists in the repo
    yet (no tsc/compiler-API or scip call-graph extraction). Do not call
    this expecting numbers, and do not fabricate a compiler graph: add the
    ts_ast helper first, then implement this against it.
    """
    raise NotImplementedError(
        "graph_accuracy is not implemented: no ts_ast helper exists yet. "
        "Phase 4 must add a compiler-generated call graph source "
        "(tsc/compiler API or scip) before this can be measured.")


# ------------------------------------------------------- duplicate verdicts
#
# Same-bug verdicts reported on several hunks inflate FP when each is
# counted separately. Grouping is deterministic (stdlib only) so the
# assembler can reuse it later; the judge uses it now, at scoring time
# only — review.json itself is not rewritten.
#
# Two verdicts are duplicates when EITHER:
#   (a) they cite at least one common report item (same evidence), or
#   (b) their reasons are near-identical text (difflib ratio >= 0.75 with
#       a shared code identifier, or ratio >= 0.85 on its own).
# Measured on the pilot (2026-11-13): the text rule alone groups nothing
# (best same-bug pair ratio 0.65); the shared-evidence rule is what does
# the work — cal-3 8 risks -> 4 groups, cal-2 4 risks -> 2 groups (the
# test-side verdict cites only test-file items, so it stays separate).

_REASON_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when",
    "then", "than", "after", "before", "while", "because", "return",
    "returns", "missing", "causes", "cause", "error", "errors", "value",
    "values", "field", "fields", "function", "method", "calls", "call",
    "uses", "using", "user", "users", "should", "would", "could", "will",
    "also", "only", "still", "even", "more", "there", "here", "which",
    "what", "have", "has", "been", "being", "were", "was", "are", "not",
    "but", "its", "per", "via", "over", "under", "between", "without",
    "within", "null", "true", "false",
})


def normalize_reason_text(text):
    """Lowercase reason with all whitespace/punctuation stripped, so
    difflib compares content, not formatting."""
    if not isinstance(text, str):
        return ""
    return re.sub(r"[^\w]", "", text.lower(), flags=re.UNICODE)


def reason_identifiers(text):
    """Code-like identifiers in a reason (lowercased, len >= 3, generic
    English words removed). Used to require a shared symbol before two
    moderately-similar reasons count as the same bug."""
    if not isinstance(text, str):
        return set()
    found = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text)
    return {t.lower() for t in found
            if len(t) >= 3 and t.lower() not in _REASON_STOPWORDS}


def normalize_issue(text):
    """Normalized issue label for duplicate comparison.

    Lowercased, punctuation stripped, whitespace collapsed, truncated
    to 80 chars. Empty input stays empty (an empty label never equals
    another: two verdicts without labels are not the same issue).
    """
    if not isinstance(text, str):
        return ""
    cleaned = re.sub(r"[^\w\s]", " ", text.lower(), flags=re.UNICODE)
    return " ".join(cleaned.split())[:80]


def reasons_duplicate(a, b, threshold=0.75):
    """Text-only duplicate check for two verdict reasons."""
    ra, rb = normalize_reason_text(a), normalize_reason_text(b)
    if not ra or not rb:
        return False
    ratio = difflib.SequenceMatcher(None, ra, rb).ratio()
    if ratio >= 0.85:
        return True
    return ratio >= threshold and bool(reason_identifiers(a) & reason_identifiers(b))


def _verdicts_duplicate(a, b):
    """Two verdicts describe the same bug.

    When both carry an issue label, the labels decide: the same
    (normalized) label means the same bug, different labels mean
    different bugs -- even when they cite a shared report item. That
    is what lets one hunk carry several verdicts (one per issue)
    that cite the same context item (e.g. the hunk's symbol_modified
    entry) without being merged. Reason similarity stays as a
    backstop for inconsistent labels on one bug.
    When a label is missing (legacy reviews predate the field), the
    old signals apply: similar reasons, or any shared citation.
    Neither old signal alone is enough: the citation-only rule would
    merge same-hunk different issues, and the text-only rule misses
    real repeats (cal-2/cal-3 repeat reasons score 0.15-0.63 against
    a 0.75 threshold).
    """
    ia = normalize_issue(a.get("issue") or "")
    ib = normalize_issue(b.get("issue") or "")
    if ia and ib:
        if ia == ib:
            return True
        return reasons_duplicate(a.get("reason") or "", b.get("reason") or "")
    if reasons_duplicate(a.get("reason") or "", b.get("reason") or ""):
        return True
    refs_a = set(a.get("report_item_refs") or [])
    refs_b = set(b.get("report_item_refs") or [])
    return bool(refs_a & refs_b)


def group_duplicate_verdicts(verdicts):
    """Group verdict dicts that describe the same bug (union-find over
    the pairwise duplicate relation).

    Returns one entry per multi-member group:
    {\"representative_id\", \"member_ids\", \"duplicate_ids\"}; the
    representative is the first member in input order. Singletons are
    not returned.
    """
    items = list(verdicts or [])
    parent = list(range(len(items)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if _verdicts_duplicate(items[i], items[j]):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups = {}
    for i, v in enumerate(items):
        groups.setdefault(find(i), []).append(v)
    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        out.append({"representative_id": members[0].get("id"),
                    "member_ids": [m.get("id") for m in members],
                    "duplicate_ids": [m.get("id") for m in members[1:]]})
    return out


# ---------------------------------------------------------------- CLI

def _main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(
        description="Two-layer offline evaluation for review-4.")
    parser.add_argument("--report", required=True,
                        help="ImpactReport JSON (report.json from a run)")
    parser.add_argument("--review", required=True,
                        help="Review JSON (review.json from a run)")
    parser.add_argument("--annotations", required=True,
                        help="annotations fixture JSON")
    args = parser.parse_args(argv)
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    review = json.loads(Path(args.review).read_text(encoding="utf-8"))
    result = evaluate(report, review, args.annotations)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
