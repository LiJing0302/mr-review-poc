"""Revert (rollback) MR checks + lightweight revert review mode.

A revert MR restores a previously-shipped state: judging every hunk
line-by-line has no information gain (the deleted code was merged
before, the restored code shipped before), and a big rollback does not
fit the reviewer's context window anyway (MallApp !5385: 1829 hunks,
first request rejected by the gateway). What a revert actually needs
checked is different (2026-11-20 user decision):

1. Dangling references — symbols the rollback deleted that surviving
   code still uses. Detector: tsc errors on the head snapshot
   (typecheck items) plus a word search for each deleted symbol name
   in the snapshot (heuristic, catches callers in unchanged files
   that typecheck does not report).
2. Rollback scope — does the MR change exactly the files the reverted
   commits changed (no more, no less)? The reverted commits come from
   "This reverts commit <sha>" lines in the MR branch's commit
   messages; each target's inverse file set is `git diff <target>^!`.
3. Hand-written code — added lines that are NOT part of the inverse
   diff (conflict resolution, smuggled-in new logic). Only hunks
   containing such lines go to the model for a normal verdict; every
   other hunk gets an explicit skip verdict and the checklist lands
   in revert_check.json.

Degradation: a manual rollback (files restored by hand, no revert
commits) has no targets, so checks 2/3 cannot run. The mode then
reports dangling references only, lists net-addition hunks for a
human spot-check, and says so in the notes. Detection is commit-based
(revert_mode="auto"); Runner(revert_mode="on") forces the mode for
manual rollbacks, "off" disables it.

Line matching for check 3 is by exact line-text set per file:
duplicate lines (a lone "}", blank lines) can hide a hand-written
line. That is accepted for v1 and noted in the output.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import diffparse
from .hunk_evidence import build_hunk_evidence

_REVERTS_RE = re.compile(r"This reverts commit ([0-9a-fA-F]{7,40})")
_REVERT_SUBJECT_RE = re.compile(r'^Revert "')
_DIFF_GIT_RE = re.compile(r"^diff --git ", re.M)
_HUNK_START_RE = re.compile(r"^@@ ", re.M)
_B_PATH_RE = re.compile(r"^diff --git a/(.*) b/(.*)$")

SKIP_REASON = "revert 模式：该 hunk 为回滚恢复/删除，未逐条评审（见 revert_check.json）"
SKIP_MISSING = "revert mode: hunk not individually reviewed"

_MAX_RG_HITS_PER_SYMBOL = 20
_MAX_RG_HITS_TOTAL = 200


def _git(repo, args, timeout=120):
    """Best-effort git: stdout text, or None on any failure."""
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


# ---------------------------------------------------------------- detection

def detect_reverts(repo, base, head) -> list[dict]:
    """Revert commits on the MR branch (base..head).

    Returns [{"sha", "subject", "target"}] for commits whose message
    carries "This reverts commit <sha>" (target set) or whose subject
    starts with 'Revert "' (target None when the body names none).
    Empty list when there are none or git cannot answer.
    """
    out = _git(repo, ["log", "--format=%H%x00%s%x00%b%x1e", f"{base}..{head}"])
    if not out:
        return []
    found = []
    for record in out.split("\x1e"):
        parts = record.strip("\n").split("\x00", 2)
        if len(parts) < 2 or not parts[0].strip():
            continue
        sha = parts[0].strip()
        subject = parts[1].strip()
        body = parts[2] if len(parts) > 2 else ""
        m = _REVERTS_RE.search(body) or _REVERTS_RE.search(subject)
        if m:
            found.append({"sha": sha, "subject": subject,
                          "target": m.group(1)})
        elif _REVERT_SUBJECT_RE.match(subject):
            found.append({"sha": sha, "subject": subject, "target": None})
    return found


# ---------------------------------------------------------------- checks 2+3

def _inverse_packet(repo, target):
    """DiffPacket of what `target` introduced (vs first parent), or None.

    Explicit two-tree form `<target>^1 <target>`: the `<target>^!`
    shorthand yields an EMPTY diff for merge commits (verified), and
    reverting a merge uses the first parent as mainline anyway.
    """
    text = _git(repo, ["diff", f"{target}^1", target])
    if text is None:
        return None
    try:
        return diffparse.parse_diff(text)
    except ValueError:
        return None


def scope_and_handwritten(repo, targets, packet):
    """(scope_dict, keep_set | None) for checks 2 and 3.

    keep_set holds (file, hunk_index) pairs whose added lines are not
    explained by the inverse diff — the hand-written hunks. None when
    no target could be read (checks degrade).
    """
    inverse_files: set[str] = set()
    inverse_removed: dict[str, set[str]] = {}
    usable = []
    for target in targets:
        inv = _inverse_packet(repo, target)
        if inv is None:
            continue
        usable.append(target)
        for f in inv.files:
            if not f.path:
                continue
            inverse_files.add(f.path)
            removed = inverse_removed.setdefault(f.path, set())
            for h in f.hunks:
                for line in h.removed_lines():
                    removed.add(line.text)
    if not usable:
        return ({"checked": False, "extra_files": [], "missing_files": [],
                 "note": "no readable revert target commits; scope not checked"},
                None)
    mr_files = set(packet.changed_files())
    scope = {"checked": True,
             "extra_files": sorted(mr_files - inverse_files),
             "missing_files": sorted(inverse_files - mr_files),
             "note": ""}
    keep: set[tuple[str, int]] = set()
    for f in packet.files:
        if not f.path:
            continue
        restored = inverse_removed.get(f.path, set())
        for i, h in enumerate(f.hunks, start=1):
            if any(line.text not in restored for line in h.added_lines()):
                keep.add((f.path, i))
    return scope, keep


def spotcheck_hunks(packet) -> list[dict]:
    """Net-addition hunks, for the degraded (no-target) mode."""
    out = []
    for f in packet.files:
        if not f.path:
            continue
        for i, h in enumerate(f.hunks, start=1):
            added = len(h.added_lines())
            if added > len(h.removed_lines()):
                out.append({"file": f.path, "hunk": i, "header": h.header,
                            "added": added, "removed": len(h.removed_lines())})
    return out


# ---------------------------------------------------------------- check 1

def _is_declaration(text: str, name: str) -> bool:
    """True when a hit line DECLARES `name` (a different, local symbol).

    Word search alone drowns in same-name locals (`const scrollOffset
    = ...` in an unrelated file). A declaration line is another
    symbol that happens to share the name, not a dangling reference.
    """
    n = re.escape(name)
    if re.match(rf"\s*(export\s+)?(default\s+)?(abstract\s+)?"
                rf"(const|let|var|function|interface|type|class|enum)\s+{n}\b",
                text):
        return True
    if re.match(rf"\s*(const|let|var)\s*[\[{{][^\]}}]*\b{n}\b", text):
        return True
    return False


def _rg_search(snapshot_dir, name, cap):
    """Word-boundary hits for `name` in the snapshot: [{file,line,text}].

    Declaration lines (same-name locals in other files) are dropped;
    usages and imports are kept.
    """
    hits = []
    if not snapshot_dir or not Path(snapshot_dir).is_dir():
        return hits
    try:
        proc = subprocess.run(
            ["rg", "--no-heading", "-n", "-w", "--max-count", str(cap),
             "--glob", "!node_modules", "--glob", "!.git",
             "--glob", "!.codegraph", name, str(snapshot_dir)],
            capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        try:
            proc = subprocess.run(
                ["grep", "-rnw", "--exclude-dir=node_modules",
                 "--exclude-dir=.git", "--exclude-dir=.codegraph",
                 "--", name, str(snapshot_dir)],
                capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return hits
    except (OSError, subprocess.SubprocessError):
        return hits
    if proc.returncode not in (0, 1):
        return hits
    base = str(Path(snapshot_dir).resolve())
    for raw in proc.stdout.splitlines():
        # rg output: <path>:<line>:<text>
        m = re.match(r"^(.*?):(\d+):(.*)$", raw)
        if not m:
            continue
        path = m.group(1)
        if path.startswith(base + "/"):
            path = path[len(base) + 1:]
        text = m.group(3).strip()[:200]
        if _is_declaration(text, name):
            continue
        hits.append({"file": path, "line": int(m.group(2)),
                     "text": text})
        if len(hits) >= cap:
            break
    return hits


def dangling_refs(items, snapshot_dir) -> dict:
    """Check 1: deleted symbols still referenced in the head snapshot."""
    deleted: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    type_breaks = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        if it.get("module") == "ast_changes" and it.get("kind") == "symbol_deleted" \
                and it.get("symbol") and it.get("file"):
            key = (it["file"], it["symbol"])
            if key not in seen:
                seen.add(key)
                deleted.append(key)
        elif it.get("module") == "typecheck" and it.get("kind") == "type_break":
            type_breaks.append(it)
    dangling = []
    attached_tb: set[str] = set()
    total_hits = 0
    for file, symbol in deleted:
        word = re.compile(r"\b" + re.escape(symbol) + r"\b")
        tb_ids = [it["id"] for it in type_breaks
                  if it.get("id") and word.search(it.get("summary") or "")]
        attached_tb.update(tb_ids)
        refs = []
        if len(symbol) >= 3 and total_hits < _MAX_RG_HITS_TOTAL:
            refs = _rg_search(snapshot_dir, symbol,
                              _MAX_RG_HITS_PER_SYMBOL)
            total_hits += len(refs)
        if tb_ids or refs:
            dangling.append({"symbol": symbol, "deleted_from": file,
                             "typecheck_item_ids": tb_ids,
                             "references": refs})
    return {"deleted_symbols": len(deleted),
            "dangling": dangling,
            "typecheck_other_item_ids": [it["id"] for it in type_breaks
                                         if it.get("id") and it["id"] not in attached_tb]}


# ---------------------------------------------------------------- orchestration

def run_checks(repo, base, head, packet, report_dict, snapshot_dir,
               detected) -> dict:
    """Run the three checks; returns the revert_check dict (JSON-ready)."""
    targets = [d["target"] for d in detected if d.get("target")]
    notes = []
    if targets:
        scope, keep = scope_and_handwritten(repo, targets, packet)
        if keep is None:
            notes.append("revert targets unreadable; scope and hand-written "
                         "checks degraded")
    else:
        scope = {"checked": False, "extra_files": [], "missing_files": [],
                 "note": "no revert target commits (manual rollback?); "
                         "scope not checked"}
        keep = None
        notes.append("no revert target commits; hand-written hunks cannot "
                     "be separated from restored lines")
    dangling = dangling_refs(report_dict.get("items") or [], snapshot_dir)
    spot = spotcheck_hunks(packet) if keep is None else []
    if keep is not None:
        notes.append("hand-written detection compares added-line text sets "
                     "per file; duplicate lines may hide a hand-written line")
    return {
        "mode": "revert",
        "detected_reverts": detected,
        "targets": targets,
        "scope": scope,
        "dangling_refs": dangling,
        "handwritten_hunks": ([{"file": f, "hunk": h}
                               for f, h in sorted(keep)]
                              if keep is not None else None),
        "spotcheck_hunks": spot,
        "notes": notes,
    }


# ---------------------------------------------------------------- subsetting

def subset_diff_text(diff_text, packet, keep):
    """Diff text containing only the kept hunks + the index mapping.

    Slices the ORIGINAL diff text per file section / hunk block (no
    re-rendering, so binary/mode/rename headers survive). Returns
    (text, {file: [full_hunk_index, ...] in subset order}).
    """
    by_path = {f.path: f for f in packet.files if f.path}
    boundaries = list(_DIFF_GIT_RE.finditer(diff_text))
    sections = []
    for i, m in enumerate(boundaries):
        end = boundaries[i + 1].start() if i + 1 < len(boundaries) else len(diff_text)
        sections.append(diff_text[m.start():end])
    out_parts = []
    mapping: dict[str, list[int]] = {}
    for section in sections:
        first_line = section.split("\n", 1)[0]
        m = _B_PATH_RE.match(first_line)
        path = m.group(2) if m else None
        fc = by_path.get(path) if path else None
        if fc is None:
            continue
        hunk_starts = list(_HUNK_START_RE.finditer(section))
        if not hunk_starts:
            continue
        preamble = section[:hunk_starts[0].start()]
        kept_blocks = []
        kept_idx = []
        for n, hm in enumerate(hunk_starts, start=1):
            block_end = (hunk_starts[n].start() if n < len(hunk_starts)
                         else len(section))
            if (path, n) in keep:
                kept_blocks.append(section[hm.start():block_end])
                kept_idx.append(n)
        if kept_blocks:
            out_parts.append(preamble + "".join(kept_blocks))
            mapping[path] = kept_idx
    return "".join(out_parts), mapping


def subset_report(report_dict, packet, keep) -> dict:
    """Report copy carrying only items attached to kept hunks."""
    items = report_dict.get("items") or []
    ev = build_hunk_evidence(packet, items, report_dict.get("unknown") or [])
    keep_ids = set()
    for h in ev.get("hunks") or []:
        if (h.get("file"), h.get("hunk")) in keep:
            for it in h.get("items") or []:
                iid = it.get("id") if isinstance(it, dict) else getattr(it, "id", None)
                if iid:
                    keep_ids.add(iid)
    sub = dict(report_dict)
    sub["items"] = [it for it in items
                    if isinstance(it, dict) and it.get("id") in keep_ids]
    return sub


def skip_verdict(hunk_ref) -> dict:
    """Explicit skip verdict for a revert hunk nobody judged."""
    return {"id": "V-000",
            "hunk_ref": {"file": hunk_ref["file"], "hunk": hunk_ref["hunk"],
                         "header": hunk_ref["header"],
                         "page": hunk_ref.get("page")},
            "report_item_refs": [], "verdict": "undetermined",
            "scope": "introduced", "reason": SKIP_REASON,
            "missing": SKIP_MISSING, "undetermined_kind": "not_executed"}


def remap_verdicts(verdicts, mapping, packet) -> list[dict]:
    """Subset-review verdicts -> full-packet hunk indices."""
    headers = {}
    pages = {}
    for f in packet.files:
        if not f.path:
            continue
        for i, h in enumerate(f.hunks, start=1):
            headers[(f.path, i)] = h.header
            pages[(f.path, i)] = h.pages[0] if h.pages else None

    def remap_ref(ref):
        if not isinstance(ref, dict):
            return None
        file, sub_idx = ref.get("file"), ref.get("hunk")
        full = mapping.get(file) or []
        if not isinstance(sub_idx, int) or not (1 <= sub_idx <= len(full)):
            return None
        full_idx = full[sub_idx - 1]
        return {"file": file, "hunk": full_idx,
                "header": headers.get((file, full_idx), ref.get("header") or ""),
                "page": pages.get((file, full_idx))}

    out = []
    for v in verdicts or []:
        if not isinstance(v, dict):
            continue
        ref = remap_ref(v.get("hunk_ref"))
        if ref is None:
            continue
        nv = dict(v)
        nv["hunk_ref"] = ref
        extras = [r for r in (remap_ref(x) for x in v.get("additional_hunk_refs") or [])
                  if r is not None]
        nv["additional_hunk_refs"] = extras
        out.append(nv)
    return out
