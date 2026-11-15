#!/usr/bin/env python3
"""Qodo pilot judge: deterministic overlap + one model judgement per pair.

Usage (key loaded in env):
    set -a; . ./.env.review4-test; set +a
    python3 benchmark/qodo/judge_pilot.py [--dry-run] [--pr N]

Matching rule (fixed, no double counting):
- A candidate pair is (risk verdict, GT issue) formed by location
  (same file_path + overlapping line ranges: verdict = diff hunk
  new-side range, issue = its start/end_line) or by semantics (same
  file + a shared distinctive code identifier, or a GT issue with no
  file_path + a shared distinctive identifier). One verdict may pair
  with several issues and vice versa; pairs are deduplicated. Each
  pair records how it was formed ("match": location/semantic).
- A pair passes only if the judge model answers YES (see judge_prompt.md).
- TP = issues with >= 1 passing pair (each issue counts at most once).
- FP = risk verdicts with no passing pair. FN = issues with no passing pair.
- Duplicate risks (same bug on several hunks, see review4.eval
  group_duplicate_verdicts) count once: a group with any passing pair is
  a TP for its issue; a group with none is a single FP. Duplicates are
  counted separately and excluded from FP / the P denominator.
- Scores are also split by GT category (logic/style/undecided, see
  benchmark/qodo/gt_categories.json). An FP is attributed to the category
  of the first GT issue it was paired with; a risk paired with no issue
  at all is "unmatched" and counts only in the overall P.
- P = TP / (TP + FP) = TP / risk_count (null when risk_count == 0).
  R = TP / GT_total. F1 = harmonic mean (null when P or R is null/0).
- Judge calls: one per pair, no retries on unparseable output.
  A pair whose judgement is unparseable/judge_error is NOT scored:
  it is excluded from TP/FP/FN and reported separately
  (judge_errors, unscored_issues, unscored_verdicts). A failed
  judgement is a measurement gap, not evidence the review was wrong.

Writes the model's totals file (pilot_results.json for the legacy
model, pilot_results_<model-key>.json otherwise; --pilot-results
overrides) plus per-PR judge detail files under
runs/<model>/cal-<N>/judge.json (--runs-dir overrides).
Never prints or logs the API key.
"""
import json
import re
import sys
import time
from pathlib import Path

IMPL = Path(__file__).resolve().parents[2]
QODO = IMPL / "benchmark" / "qodo"


def _default_models():
    """默认 provider/model/配置：沙箱用 models.test.json + amd-test；
    Mac 上只有 examples/models.json，默认走 suoxie / gpt-6.1-terra。
    显式 --provider/--model/--models-config 永远优先。"""
    if (IMPL / "models.test.json").exists():
        return "amd-test", "DeepSeek-V4-Flash", str(IMPL / "models.test.json")
    return "suoxie", "gpt-6.1-terra", str(IMPL / "examples" / "models.json")
sys.path.insert(0, str(IMPL))

from review4.diffparse import parse_diff  # noqa: E402
from review4.eval import group_duplicate_verdicts, reason_identifiers  # noqa: E402

JUDGE_PROMPT_VERSION = "v2"

SYSTEM = ("You are a strict judge for code review evaluation. Answer with "
          "exactly one line: YES or NO. Then one sentence explaining why, "
          "in the same language as the review comment. Be strict: a vague "
          "comment, a comment about a different problem in the same file, "
          "or a reversed description is NO. First line: exactly YES or NO, "
          "nothing else on that line. Put your explanation on the next line.")


def parse_judge_answer(content):
    """Parse a judge model reply -> (verdict, reason).

    v2: the first line only needs to START with YES or NO (word boundary,
    case-insensitive) — v1 required the whole first line to equal YES/NO
    and lost two pairs whose model wrote e.g. 'YES 肯定...'. The reason is
    the rest of the first line, else the second line. Anything else is
    unparseable (reason = first 300 chars of the raw reply).
    """
    text = (content or "").strip()
    if not text:
        return "unparseable", ""
    lines = text.splitlines()
    m = re.match(r"^(YES|NO)\b[.,:;\uff0c\u3002\s]*(.*)$",
                 lines[0].strip(), re.IGNORECASE)
    if not m:
        return "unparseable", text[:300]
    why = m.group(2).strip()
    if not why and len(lines) > 1:
        why = lines[1].strip()
    return m.group(1).upper(), why


def hunk_range(h):
    start = h["new_start"]
    end = max(start, start + h["new_count"] - 1)
    return start, end


def overlap(a_start, a_end, b_start, b_end):
    return a_start <= b_end and b_start <= a_end


def candidate_pairs(review, packet, issues):
    """Return list of (verdict, issue_idx, hunk_ref) with line overlap.

    Two ways to pair (hunk_ref carries "match": "location" | "semantic"):
    - location: same file + overlapping line ranges (the original rule).
    - semantic: same file + a shared distinctive code identifier
      (len >= 6, e.g. bookingUrl), or a GT issue without any file_path
      + a shared distinctive identifier with any risk verdict. This
      covers omission bugs — the GT is anchored on a line that was
      never written (cal-5 #1: bookingUrl never assigned, GT at the
      missing lines 451-460, the risks land on other hunks) — and GTs
      with no location at all (cal-7 #3: file_path null). The judge
      model still decides YES/NO per pair; widening only the candidate
      set, never the verdict.
    """
    hunks = {(h["file"], h["hunk"]): h for h in packet.hunk_refs()}
    # hunk_refs() items have file/hunk/header/page; line range needs the
    # parsed packet, so rebuild from packet.files instead.
    by_key = {}
    for f in packet.files:
        for i, h in enumerate(f.hunks, start=1):
            by_key[(f.path, i)] = h
    pairs = []
    seen = set()
    ranges = {}
    for v in review.get("verdicts") or []:
        if v.get("verdict") != "risk":
            continue
        ref = v.get("hunk_ref") or {}
        h = by_key.get((ref.get("file"), ref.get("hunk")))
        if h is None:
            continue
        hs, he = hunk_range({"new_start": h.new_start, "new_count": h.new_count})
        ranges[v["id"]] = (hs, he)
        for idx, iss in enumerate(issues):
            if iss.get("file_path") != ref.get("file"):
                continue
            if overlap(hs, he, iss.get("start_line", 0), iss.get("end_line", 0)):
                key = (v["id"], idx)
                if key not in seen:
                    seen.add(key)
                    pairs.append((v, idx, {"file": ref.get("file"),
                                           "hunk": ref.get("hunk"),
                                           "new_start": hs, "new_end": he,
                                           "match": "location"}))
    for v in review.get("verdicts") or []:
        if v.get("verdict") != "risk" or v["id"] not in ranges:
            continue
        ref = v.get("hunk_ref") or {}
        hs, he = ranges[v["id"]]
        for idx, iss in enumerate(issues):
            if (v["id"], idx) in seen:
                continue
            iss_file = iss.get("file_path")
            if iss_file is not None and iss_file != ref.get("file"):
                continue
            if not _shared_distinctive(v.get("reason") or "", iss):
                continue
            seen.add((v["id"], idx))
            pairs.append((v, idx, {"file": ref.get("file"),
                                   "hunk": ref.get("hunk"),
                                   "new_start": hs, "new_end": he,
                                   "match": "semantic"}))
    return pairs


def _issue_text(issue):
    return " ".join(x for x in (issue.get("title") or "",
                                issue.get("description") or "",
                                issue.get("problematic_code_snippet") or "") if x)


def _shared_distinctive(reason, issue):
    """Distinctive code identifiers shared by a verdict reason and a GT
    issue (lowercased, len >= 6). Verdict reasons are Chinese and GT
    text is English, so difflib ratios are useless across the two;
    code identifiers (bookingUrl, SelectedCalendarRepository) survive
    the language gap. Returns the shared set (empty = no match)."""
    want = {t for t in reason_identifiers(reason) if len(t) >= 6}
    have = {t for t in reason_identifiers(_issue_text(issue)) if len(t) >= 6}
    return want & have


def judge_one(adapter, verdict, issue, href, report_items):
    cited = [it for it in report_items
             if it.get("id") in (verdict.get("report_item_refs") or [])]
    cited_text = "; ".join(
        f"{c.get('id')} [{c.get('module')}/{c.get('kind')}] {c.get('summary')}"
        for c in cited) or "(none)"
    user = (
        "Ground truth issue:\n"
        f"- Title: {issue.get('title')}\n"
        f"- Rule: {issue.get('rule_name')}\n"
        f"- File: {issue.get('file_path')} lines {issue.get('start_line')}-{issue.get('end_line')}\n"
        f"- Description: {issue.get('description')}\n"
        "- Problematic code:\n"
        f"{issue.get('problematic_code_snippet')}\n\n"
        "Review comment under judgement:\n"
        f"- File: {href['file']} (diff hunk {href['hunk']}, new lines {href['new_start']}-{href['new_end']})\n"
        f"- Comment: {verdict.get('reason')}\n"
        f"- Cited report items: {cited_text}\n\n"
        "Does the review comment accurately describe the underlying problem of\n"
        "the ground truth issue above? First line must be exactly YES or NO\n"
        "and nothing else. Put your explanation on the next line."
    )
    content, _, usage = adapter.call(
        [{"role": "system", "content": SYSTEM},
         {"role": "user", "content": user}], timeout=180)
    return parse_judge_answer(content)


def pr_f1(tp, fp, fn):
    p = (tp / (tp + fp)) if (tp + fp) > 0 else None
    r = (tp / (tp + fn)) if (tp + fn) > 0 else None
    f1 = (2 * p * r / (p + r)) if (p is not None and r is not None and (p + r) > 0) else None
    return p, r, f1


CATEGORIES = ("logic", "style", "undecided")


def load_categories(path=None):
    """Load GT categories -> {pr_key: {issue_idx: category}}.

    Source is benchmark/qodo/gt_categories.json (rule-based first pass;
    'undecided' items await a human decision). Missing file or missing
    entries fall back to 'undecided' so nothing is silently misclassified.
    """
    path = Path(path or (QODO / "gt_categories.json"))
    cats = {}
    if not path.exists():
        return cats
    data = json.loads(path.read_text(encoding="utf-8"))
    for pr_key, per_pr in (data.get("prs") or {}).items():
        cats[pr_key] = {int(idx): v.get("category", "undecided")
                        for idx, v in per_pr.items()}
    for item in data.get("undecided") or []:
        cats.setdefault(item["pr"], {})[int(item["issue_idx"])] = "undecided"
    return cats


ERROR_JUDGEMENTS = ("unparseable", "judge_error")


def score_from_pairs(risk, issues, pair_rows, categories):
    """Pure scoring from judged pairs (shared by live judging and offline
    rescoring of stored judge.json files).

    risk: risk verdict dicts. issues: GT issue list. pair_rows:
    [{verdict_id, issue_idx, judgement}] with judgement YES/NO/
    unparseable/judge_error. categories: {issue_idx: category}.

    Duplicate groups (same bug, several hunks) count once: a group with
    any YES pair is a TP for its issue; a group with none is one FP.
    An FP is attributed to the category of the first issue it was paired
    with; a risk paired with no issue is 'unmatched' (overall P only).

    Judge failures are NOT scored: a pair whose judgement is
    unparseable/judge_error is excluded from TP/FP/FN and reported
    separately (judge_errors, unscored_issues, unscored_verdicts).
    A failed judgement is a measurement gap, not evidence the review
    was wrong — counting it as non-match would mix eval-service
    faults into model performance.
    """
    groups = group_duplicate_verdicts(risk)
    duplicate_of = {d: g["representative_id"] for g in groups
                    for d in g["duplicate_ids"]}
    duplicate_count = len(duplicate_of)
    group_of = {}
    for g in groups:
        for vid in g["member_ids"]:
            group_of[vid] = g["representative_id"]
    for v in risk:
        group_of.setdefault(v["id"], v["id"])
    error_by_verdict: dict[str, list] = {}
    for row in pair_rows:
        if row.get("judgement") in ERROR_JUDGEMENTS:
            error_by_verdict.setdefault(row["verdict_id"], []).append(row)
    judge_errors = sum(len(rows) for rows in error_by_verdict.values())
    pairs_by_verdict = {}
    for row in pair_rows:
        if row.get("judgement") in ERROR_JUDGEMENTS:
            continue
        pairs_by_verdict.setdefault(row["verdict_id"], []).append(row)
    matched_issues = set()
    matched_verdicts = set()
    for row in pair_rows:
        if row.get("judgement") == "YES":
            matched_issues.add(int(row["issue_idx"]))
            matched_verdicts.add(row["verdict_id"])
    # A group counts as matched when ANY member has a YES pair (dropping
    # members before matching would lose TPs: in cal-2 the TP comes from
    # V-009, not from the first member V-002).
    matched_groups = {group_of[vid] for vid in matched_verdicts if vid in group_of}
    tp = len(matched_issues)
    # An issue whose pairs all failed to judge is unscored, not a FN:
    # the review was never actually measured against it.
    rows_by_issue: dict[int, list] = {}
    for row in pair_rows:
        rows_by_issue.setdefault(int(row["issue_idx"]), []).append(row)
    unscored_issues = sum(
        1 for idx in range(len(issues))
        if idx not in matched_issues and rows_by_issue.get(idx)
        and all(r.get("judgement") in ERROR_JUDGEMENTS
                for r in rows_by_issue[idx]))
    fn = len(issues) - tp - unscored_issues
    # One FP per non-matching group (not per verdict).
    fp_by_cat = {c: 0 for c in CATEGORIES}
    unmatched_fp = 0
    unscored_verdicts = 0
    seen_reps = set(matched_groups)
    for v in risk:
        rep = group_of[v["id"]]
        if rep in seen_reps:
            continue
        seen_reps.add(rep)
        member_rows = [r for m in risk if group_of[m["id"]] == rep
                       for r in pairs_by_verdict.get(m["id"], [])]
        if member_rows:
            first_issue = min(int(r["issue_idx"]) for r in member_rows)
            cat = categories.get(first_issue, "undecided")
            fp_by_cat[cat] = fp_by_cat.get(cat, 0) + 1
        elif any(error_by_verdict.get(m["id"])
                 for m in risk if group_of[m["id"]] == rep):
            unscored_verdicts += 1
        else:
            unmatched_fp += 1
    fp = sum(fp_by_cat.values()) + unmatched_fp
    p, r, f1 = pr_f1(tp, fp, fn)
    by_category = {}
    for cat in CATEGORIES:
        gt_cat = sum(1 for idx in range(len(issues))
                     if categories.get(idx, "undecided") == cat)
        tp_cat = sum(1 for idx in matched_issues
                     if categories.get(idx, "undecided") == cat)
        fn_cat = gt_cat - tp_cat
        p_cat, r_cat, f1_cat = pr_f1(tp_cat, fp_by_cat[cat], fn_cat)
        by_category[cat] = {"tp": tp_cat, "fp": fp_by_cat[cat], "fn": fn_cat,
                            "gt": gt_cat, "precision": p_cat, "recall": r_cat,
                            "f1": f1_cat}
    return {"tp": tp, "fp": fp, "fn": fn, "precision": p, "recall": r,
            "f1": f1, "duplicate_count": duplicate_count,
            "duplicate_of": duplicate_of, "unmatched_fp": unmatched_fp,
            "judge_errors": judge_errors,
            "unscored_issues": unscored_issues,
            "unscored_verdicts": unscored_verdicts,
            "by_category": by_category}


def judge_pr(n, adapter=None, dry_run=False, judge_model="DeepSeek-V4-Flash",
             categories=None, pr_key=None, runs_dir=None):
    work = (Path(runs_dir) if runs_dir else QODO / "runs") / f"cal-{n}"
    review = json.loads((work / "review.json").read_text())
    report = json.loads((work / "report.json").read_text())
    issues = json.loads((work / "gt.json").read_text())
    packet = parse_diff((work / "pr.diff").read_text())
    pairs = candidate_pairs(review, packet, issues)
    risk = [v for v in review.get("verdicts", []) if v.get("verdict") == "risk"]
    pr_key = pr_key or f"cal-{n}"
    cats = (categories or {}).get(pr_key, {})
    result = {"pr": n, "gt_total": len(issues), "risk_count": len(risk),
              "candidate_pairs": len(pairs), "pairs": []}
    if dry_run:
        result["pairs"] = [{"verdict_id": v["id"], "issue_idx": idx,
                            "issue_title": issues[idx].get("title"),
                            "file": href["file"], "hunk": href["hunk"],
                            "match": href.get("match", "location")}
                           for v, idx, href in pairs]
        groups = group_duplicate_verdicts(risk)
        result["duplicate_count"] = sum(len(g["duplicate_ids"]) for g in groups)
        result["duplicate_of"] = {d: g["representative_id"] for g in groups
                                  for d in g["duplicate_ids"]}
        return result
    pair_rows = []
    for v, idx, href in pairs:
        try:
            verdict, why = judge_one(adapter, v, issues[idx], href, report.get("items") or [])
        except Exception as e:  # noqa: BLE001 - transport/model error: non-match, recorded
            verdict, why = "judge_error", f"{type(e).__name__}: {str(e)[:200]}"
        pair_rows.append({"verdict_id": v["id"], "issue_idx": idx,
                          "issue_title": issues[idx].get("title"),
                          "file": href["file"], "hunk": href["hunk"],
                          "match": href.get("match", "location"),
                          "judgement": verdict, "reason": why})
    result["pairs"] = pair_rows
    result.update(score_from_pairs(risk, issues, pair_rows, cats))
    result.update({"judge_prompt_version": JUDGE_PROMPT_VERSION,
                   "judge_model": judge_model})
    return result


def main():
    args = sys.argv[1:]
    dry_run = "--dry-run" in args
    only = None
    if "--pr" in args:
        only = int(args[args.index("--pr") + 1])
    provider, model, models_config = _default_models()
    if "--provider" in args:
        provider = args[args.index("--provider") + 1]
    if "--model" in args:
        model = args[args.index("--model") + 1]
    if "--models-config" in args:
        models_config = args[args.index("--models-config") + 1]
    # Per-model storage (the dashboard passes one runs dir + totals file
    # per model); the defaults keep the historical layout.
    runs_dir = Path(args[args.index("--runs-dir") + 1]) \
        if "--runs-dir" in args else QODO / "runs"
    pilot_path = Path(args[args.index("--pilot-results") + 1]) \
        if "--pilot-results" in args else QODO / "pilot_results.json"
    prs = [only] if only else [1, 2, 3, 4, 5]
    adapter = None
    if not dry_run:
        from review4.model_adapter import ModelAdapter
        adapter = ModelAdapter.from_config(models_config, provider, model)
    categories = load_categories()
    all_results = {}
    if pilot_path.exists():
        all_results = json.loads(pilot_path.read_text())
    for n in prs:
        t0 = time.monotonic()
        try:
            res = judge_pr(n, adapter, dry_run=dry_run, judge_model=model,
                           categories=categories, runs_dir=runs_dir)
        except FileNotFoundError as e:
            print(f"cal-{n}: SKIP ({e.filename} missing, review not done?)", flush=True)
            continue
        res["judge_s"] = round(time.monotonic() - t0, 1)
        if not dry_run:
            # A dry run must not touch state: it lists candidate pairs
            # only. (Before 2026-11-14 it overwrote judge.json with an
            # unscored result, losing the per-PR judgements.)
            (runs_dir / f"cal-{n}" / "judge.json").write_text(
                json.dumps(res, ensure_ascii=False, indent=1))
        if dry_run:
            print(f"cal-{n}: gt={res['gt_total']} risk={res['risk_count']} "
                  f"candidate_pairs={res['candidate_pairs']} "
                  f"duplicates={res.get('duplicate_count', 0)}", flush=True)
            for p in res["pairs"]:
                print(f"   {p['verdict_id']} <-> issue#{p['issue_idx']} "
                      f"{p['file']}:{p['hunk']} [{p.get('match', 'location')}] "
                      f"{p['issue_title'][:60]}", flush=True)
        else:
            print(f"cal-{n}: TP={res['tp']} FP={res['fp']} FN={res['fn']} "
                  f"P={res['precision']} R={res['recall']} F1={res['f1']} "
                  f"dup={res.get('duplicate_count', 0)} "
                  f"je={res.get('judge_errors', 0)} "
                  f"unscored={res.get('unscored_issues', 0)}i/"
                  f"{res.get('unscored_verdicts', 0)}v "
                  f"({res['judge_s']}s)", flush=True)
            all_results.setdefault("prs", {})[f"cal-{n}"] = res
    if not dry_run:
        prs_scored = all_results.get("prs", {})
        tot_tp = sum(r["tp"] for r in prs_scored.values())
        tot_fp = sum(r["fp"] for r in prs_scored.values())
        tot_fn = sum(r["fn"] for r in prs_scored.values())
        p, r, f1 = pr_f1(tot_tp, tot_fp, tot_fn)
        by_category = {}
        for cat in CATEGORIES:
            c_tp = sum(v.get("by_category", {}).get(cat, {}).get("tp", 0)
                       for v in prs_scored.values())
            c_fp = sum(v.get("by_category", {}).get(cat, {}).get("fp", 0)
                       for v in prs_scored.values())
            c_fn = sum(v.get("by_category", {}).get(cat, {}).get("fn", 0)
                       for v in prs_scored.values())
            c_gt = sum(v.get("by_category", {}).get(cat, {}).get("gt", 0)
                       for v in prs_scored.values())
            c_p, c_r, c_f1 = pr_f1(c_tp, c_fp, c_fn)
            by_category[cat] = {"tp": c_tp, "fp": c_fp, "fn": c_fn, "gt": c_gt,
                                "precision": c_p, "recall": c_r, "f1": c_f1}
        all_results["total"] = {"tp": tot_tp, "fp": tot_fp, "fn": tot_fn,
                                "precision": p, "recall": r, "f1": f1,
                                "prs_scored": len(prs_scored),
                                "duplicate_count": sum(
                                    v.get("duplicate_count", 0)
                                    for v in prs_scored.values()),
                                "unmatched_fp": sum(
                                    v.get("unmatched_fp", 0)
                                    for v in prs_scored.values()),
                                "judge_errors": sum(
                                    v.get("judge_errors", 0)
                                    for v in prs_scored.values()),
                                "unscored_issues": sum(
                                    v.get("unscored_issues", 0)
                                    for v in prs_scored.values()),
                                "unscored_verdicts": sum(
                                    v.get("unscored_verdicts", 0)
                                    for v in prs_scored.values()),
                                "by_category": by_category}
        all_results["provider"] = provider
        all_results["model"] = model
        pilot_path.write_text(
            json.dumps(all_results, ensure_ascii=False, indent=1))
        print(f"TOTAL: TP={tot_tp} FP={tot_fp} FN={tot_fn} P={p} R={r} F1={f1}", flush=True)
        for cat in CATEGORIES:
            c = by_category[cat]
            print(f"  {cat}: TP={c['tp']} FP={c['fp']} FN={c['fn']} "
                  f"P={c['precision']} R={c['recall']} F1={c['f1']}", flush=True)


if __name__ == "__main__":
    main()
