"""Rule engine for review-4 (Phase 3).

Rules are deterministic project conventions (Kody Rules style) that the
Fact Engine runs as one of its modules. A rule is a *fact* finder, not a
verdict: a hit becomes a ReportItem (module="rules", kind="rule_hit") and
the Reviewer judges whether it is a risk in this MR.

Rule file format (YAML, one rule per mapping; a file may hold one mapping,
a list of mappings, or several ``---`` documents)::

    id: fetch-requires-signal
    scope: repo                      # global | team | repo (default: global)
    languages: [TypeScript, Tsx]     # optional, default [TypeScript, Tsx]
    severity: warning                # error | warning | info | hint (default: warning)
    message: "fetch 未确认带 AbortSignal 或 timeout"
    pattern:                         # ast-grep rule (goes under ast-grep's `rule:` key)
      any:
        - pattern: fetch($URL)
        - pattern: fetch($URL, $OPTS)
          not:
            has: {kind: arguments, has: {kind: object, ...}}
    extends: ../base/fetch-base.yml  # optional, inherit fields from another rule file
    abstract: true                   # optional, base-only: never executed directly

Scopes and override (same id): repo beats team beats global, regardless of
which directory the rule came from. Within the same scope, a rule from the
project rules dir beats one from the builtin dir; within the same directory
the alphabetically last file wins (with a warning).

``extends`` is a path, resolved relative to the extending file first, then
relative to the project rules dir, then the builtin dir. The child inherits
every field of the parent and overrides with its own; ``abstract`` is never
inherited. Cycles are an error and the rule is skipped.

Execution goes through the ast-grep CLI (``scan --inline-rules --json``).
The binary is resolved in this order:

1. the ``ast_grep_cmd`` argument (tests / explicit override),
2. ``$AST_GREP_BIN``,
3. ``ast-grep`` on ``$PATH``,
4. ``~/.local/bin/ast-grep`` (``npm install -g --prefix ~/.local @ast-grep/cli``),
5. ``npx -y -p @ast-grep/cli ast-grep`` (fallback; needs network on first use).

If ast-grep is unavailable, :func:`run_rules` returns ``status="skipped"``
with the reason recorded (see :func:`run_rules_module`); it never fabricates
results. PyYAML is required to load rules; if it is missing the module also
reports ``skipped``. Deployment note (Phase 4 Dockerfile): install both
``pyyaml`` and ``@ast-grep/cli``.

Public entry points:

- :func:`load_rules` -- load + resolve + override, no execution.
- :func:`run_rules` -- ``(items, unknown, status)``; ``items`` are
  :class:`review4.schemas.ReportItem` (module="rules", kind="rule_hit",
  confidence="confirmed", source="rule <id>").
- :func:`run_rules_module` -- Phase 3 integration point: returns a dict with
  exactly the fields of ``modules.base.ModuleResult`` (module/status/items/
  unknown/ms/error), so the Fact Engine can plug it in as a module with
  ``ModuleResult(**run_rules_module(...))`` once ``modules/base.py`` exists.

``unknown`` is always empty for now: rules produce facts, not coverage gaps;
the slot exists so the return shape matches ``ModuleResult``.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..langspec import TYPESCRIPT
from ..schemas import ReportItem, UnknownItem

BUILTIN_RULES_DIR = Path(__file__).resolve().parent / "builtin"

SCOPES = ("global", "team", "repo")
_SCOPE_RANK = {"global": 1, "team": 2, "repo": 3}
SEVERITIES = ("error", "warning", "info", "hint")
# Default rule languages come from the TypeScript spec (Phase 0: the only
# registered spec). Rules that declare `languages` are unaffected.
DEFAULT_LANGUAGES = list(TYPESCRIPT.rule_languages)

# ast-grep language -> file extensions the engine scans for it.
# A language not listed here gets all changed files and ast-grep decides.
LANG_EXTENSIONS = {
    "TypeScript": {".ts", ".mts", ".cts"},
    "Tsx": {".tsx"},
    "JavaScript": {".js", ".mjs", ".cjs"},
    "Jsx": {".jsx"},
}

_AST_GREP_TIMEOUT_S = 120
_RULE_EXTENSIONS = (".yml", ".yaml")
_YAML_MISSING_MSG = "PyYAML is not installed; rules cannot be loaded (pip install pyyaml)"


# ---------------------------------------------------------------- data

@dataclass
class Rule:
    id: str
    scope: str                     # global | team | repo
    message: str
    severity: str                  # error | warning | info | hint
    languages: list                # ast-grep language names, e.g. ["TypeScript", "Tsx"]
    pattern: dict                  # ast-grep rule (goes under ast-grep's `rule:` key)
    source: str                    # rule file path (for diagnostics / override order)
    source_rank: int               # 1 = builtin, 2 = project rules dir
    abstract: bool = False         # base-only: never executed directly
    # ast-grep metavariable constraints (regex/kind per $VAR). This is a
    # TOP-LEVEL field of the ast-grep rule document (sibling of `rule:`),
    # not part of the `rule:` mapping: nested under `rule:` ast-grep
    # rejects the document. Verified 2026-11-15 on ast-grep 0.51.2.
    constraints: dict = field(default_factory=dict)


@dataclass
class LoadResult:
    rules: list                    # runnable Rule objects, sorted by id
    errors: list                   # str; warnings are prefixed "warning: "
    found_any: bool                # at least one rule file was found


@dataclass
class _RulesOutcome:
    items: list
    unknown: list
    status: str                    # done | skipped | failed
    ms: int
    errors: list = field(default_factory=list)


# ---------------------------------------------------------------- loading

def load_rules(rules_dir=None) -> LoadResult:
    """Load rules from the builtin dir plus an optional project rules dir.

    ``rules_dir`` may be a directory (searched recursively for *.yml/*.yaml)
    or a single rule file. Returns runnable rules (abstract bases excluded)
    after extends resolution and scope override, plus diagnostics.
    """
    try:
        import yaml
    except ImportError:
        return LoadResult(rules=[], errors=[_YAML_MISSING_MSG], found_any=False)

    errors: list[str] = []
    candidates: list[tuple[Path, int]] = []   # (path, source_rank)
    found_any = False

    if BUILTIN_RULES_DIR.is_dir():
        for p in sorted(BUILTIN_RULES_DIR.rglob("*")):
            if p.is_file() and p.suffix in _RULE_EXTENSIONS:
                candidates.append((p, 1))
                found_any = True

    search_dirs: list[Path] = []
    if rules_dir is not None:
        rd = Path(rules_dir)
        if rd.is_file() and rd.suffix in _RULE_EXTENSIONS:
            candidates.append((rd, 2))
            found_any = True
            search_dirs.append(rd.parent)
        elif rd.is_dir():
            for p in sorted(rd.rglob("*")):
                if p.is_file() and p.suffix in _RULE_EXTENSIONS:
                    candidates.append((p, 2))
                    found_any = True
            search_dirs.append(rd)
        else:
            errors.append(f"rules_dir not found: {rules_dir}")
    search_dirs.append(BUILTIN_RULES_DIR)

    rules: list[Rule] = []
    for path, rank in candidates:
        raw_docs, parse_errors = _load_rule_docs(path)
        errors.extend(parse_errors)
        for raw in raw_docs:
            resolved, err = _resolve_extends(raw, path, search_dirs, {path.resolve()})
            if err is not None:
                errors.append(err)
                continue
            rule, verr = _validate_rule(resolved, path, rank)
            if verr is not None:
                errors.append(verr)
                continue
            if rule.abstract:
                continue
            rules.append(rule)

    # Scope override: same id -> highest scope wins; ties -> project dir wins;
    # further ties -> alphabetically last file wins (with a warning).
    winners: list[Rule] = []
    by_id: dict[str, list[Rule]] = {}
    for rule in rules:
        by_id.setdefault(rule.id, []).append(rule)
    for rule_id, group in by_id.items():
        winner = max(group, key=lambda r: (_SCOPE_RANK[r.scope], r.source_rank, r.source))
        winners.append(winner)
        if len(group) > 1:
            errors.append(
                f"warning: rule id {rule_id!r} defined {len(group)} times; "
                f"using {winner.source} (scope={winner.scope})"
            )
    winners.sort(key=lambda r: r.id)
    return LoadResult(rules=winners, errors=errors, found_any=found_any)


def _load_rule_docs(path: Path) -> tuple[list[dict], list[str]]:
    """Parse one rule file. A doc may be a mapping (one rule) or a list of
    mappings; several ``---`` documents are supported. Returns (raw dicts, errors)."""
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        return [], [f"{path}: cannot read: {e}"]
    try:
        docs = [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as e:
        return [], [f"{path}: invalid YAML: {e}"]
    raws: list[dict] = []
    errors: list[str] = []
    for doc in docs:
        if isinstance(doc, dict):
            raws.append(doc)
        elif isinstance(doc, list):
            for item in doc:
                if isinstance(item, dict):
                    raws.append(item)
                else:
                    errors.append(f"{path}: rule entries must be mappings, got {type(item).__name__}")
        else:
            errors.append(f"{path}: rule document must be a mapping or a list of mappings")
    return raws, errors


def _load_single_rule_dict(path: Path) -> tuple[dict | None, str | None]:
    """Load an ``extends`` target: exactly one rule mapping, or an error."""
    raws, errors = _load_rule_docs(path)
    if errors:
        return None, errors[0]
    if len(raws) != 1:
        return None, f"{path}: extends target must contain exactly one rule mapping"
    return raws[0], None


def _find_extends_target(extends: str, source_path: Path, search_dirs: list[Path]) -> Path | None:
    p = Path(extends)
    candidates: list[Path] = []
    if p.is_absolute():
        candidates.append(p)
    else:
        candidates.append(Path(source_path).parent / p)
        for d in search_dirs:
            candidates.append(Path(d) / p)
    for c in candidates:
        if c.is_file():
            return c.resolve()
    return None


def _resolve_extends(raw: dict, source_path: Path, search_dirs: list[Path],
                     seen: set[Path]) -> tuple[dict | None, str | None]:
    """Resolve ``extends`` (path-based inheritance). Returns (resolved dict, error)."""
    extends = raw.get("extends")
    if not extends:
        return dict(raw), None
    if not isinstance(extends, str) or not extends:
        return None, f"{source_path}: 'extends' must be a path string"
    parent_path = _find_extends_target(extends, source_path, search_dirs)
    if parent_path is None:
        return None, f"{source_path}: extends target not found: {extends!r}"
    if parent_path in seen:
        return None, f"{source_path}: extends cycle involving {parent_path}"
    parent_raw, err = _load_single_rule_dict(parent_path)
    if err is not None:
        return None, f"{source_path}: extends target {parent_path} is invalid: {err}"
    parent_resolved, err = _resolve_extends(parent_raw, parent_path, search_dirs,
                                            seen | {parent_path})
    if err is not None:
        return None, err
    merged = dict(parent_resolved)
    merged.pop("abstract", None)          # abstract is never inherited
    merged.update({k: v for k, v in raw.items() if k != "extends"})
    return merged, None


def _validate_rule(raw: dict, source_path: Path, source_rank: int) -> tuple[Rule | None, str | None]:
    if not isinstance(raw, dict):
        return None, f"{source_path}: rule must be a mapping"
    rule_id = raw.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        return None, f"{source_path}: rule 'id' is required and must be a non-empty string"
    scope = raw.get("scope", "global")
    if scope not in SCOPES:
        return None, f"{source_path}: rule {rule_id!r} has invalid scope {scope!r} (expected one of {SCOPES})"
    message = raw.get("message")
    if not isinstance(message, str) or not message:
        return None, f"{source_path}: rule {rule_id!r} requires a non-empty 'message'"
    severity = raw.get("severity", "warning")
    if severity not in SEVERITIES:
        return None, f"{source_path}: rule {rule_id!r} has invalid severity {severity!r}"
    languages = raw.get("languages", list(DEFAULT_LANGUAGES))
    if isinstance(languages, str):
        languages = [languages]
    if (not isinstance(languages, list) or not languages
            or not all(isinstance(x, str) and x for x in languages)):
        return None, f"{source_path}: rule {rule_id!r} 'languages' must be a non-empty list of strings"
    pattern = raw.get("pattern")
    if not isinstance(pattern, dict) or not pattern:
        return None, f"{source_path}: rule {rule_id!r} requires a non-empty 'pattern' mapping (ast-grep rule)"
    constraints = raw.get("constraints", {})
    if not isinstance(constraints, dict):
        return None, f"{source_path}: rule {rule_id!r} 'constraints' must be a mapping"
    abstract = raw.get("abstract", False)
    if not isinstance(abstract, bool):
        return None, f"{source_path}: rule {rule_id!r} 'abstract' must be a boolean"
    return Rule(id=rule_id, scope=scope, message=message, severity=severity,
                languages=list(languages), pattern=pattern,
                source=str(source_path), source_rank=source_rank,
                abstract=abstract, constraints=constraints), None


# ---------------------------------------------------------------- ast-grep

def _resolve_ast_grep_cmd(ast_grep_cmd=None) -> list[str] | None:
    """Resolve the ast-grep command line, or None if no binary is available."""
    if ast_grep_cmd is not None:
        return list(ast_grep_cmd)
    env_bin = os.environ.get("AST_GREP_BIN")
    if env_bin:
        return [env_bin]
    found = shutil.which("ast-grep")
    if found:
        return [found]
    local = Path.home() / ".local" / "bin" / "ast-grep"
    if local.is_file() and os.access(local, os.X_OK):
        return [str(local)]
    if shutil.which("npx"):
        return ["npx", "-y", "-p", "@ast-grep/cli", "ast-grep"]
    return None


def _binary_available(cmd: list[str]) -> bool:
    if not cmd:
        return False
    exe = cmd[0]
    if os.sep in exe or (os.altsep and os.altsep in exe):
        return os.path.isfile(exe) and os.access(exe, os.X_OK)
    return shutil.which(exe) is not None


def _run_one_rule(cmd: list[str], rule: Rule, language: str,
                  rel_files: list[str], cwd: Path) -> tuple[list[dict] | None, str | None]:
    """Run one rule in one language. Returns (matches, error)."""
    import yaml

    doc = {"id": rule.id, "language": language, "severity": rule.severity,
           "message": rule.message, "rule": rule.pattern}
    if rule.constraints:
        doc["constraints"] = rule.constraints
    rule_text = yaml.dump(doc, allow_unicode=True, sort_keys=False)
    argv = list(cmd) + ["scan", "--inline-rules", rule_text, "--json", *rel_files]
    try:
        proc = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True,
                              timeout=_AST_GREP_TIMEOUT_S)
    except FileNotFoundError as e:
        return None, f"ast-grep binary not found: {cmd[0]} ({e})"
    except subprocess.TimeoutExpired:
        return None, (f"ast-grep timed out after {_AST_GREP_TIMEOUT_S}s "
                      f"for rule {rule.id!r} ({language})")
    if proc.returncode != 0:
        first_line = (proc.stderr or "").strip().splitlines()
        detail = first_line[0] if first_line else f"exit code {proc.returncode}"
        return None, f"ast-grep failed for rule {rule.id!r} ({language}): {detail}"
    out = (proc.stdout or "").strip()
    if not out:
        return [], None
    try:
        data = json.loads(out)
    except json.JSONDecodeError as e:
        return None, f"ast-grep returned invalid JSON for rule {rule.id!r} ({language}): {e}"
    if not isinstance(data, list):
        return None, f"ast-grep returned unexpected JSON for rule {rule.id!r} ({language})"
    return data, None


# ---------------------------------------------------------------- entry points

def _scannable_files(snapshot: Path, changed_files) -> list[str]:
    """Changed files that exist inside the snapshot, as repo-relative paths."""
    snap = snapshot.resolve()
    out: list[str] = []
    for f in changed_files:
        p = Path(str(f))
        if not p.is_absolute():
            p = snap / p
        try:
            rp = p.resolve().relative_to(snap)
        except ValueError:
            continue  # escapes the snapshot: never scanned
        if not p.is_file():
            continue  # deleted / missing in the snapshot
        out.append(str(rp))
    seen: set[str] = set()
    uniq: list[str] = []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def _files_for_language(files: list[str], language: str) -> list[str]:
    exts = LANG_EXTENSIONS.get(language)
    if exts is None:
        return list(files)  # unknown language: let ast-grep decide
    return [f for f in files if Path(f).suffix in exts]


def _one_line(text: str, limit: int = 80) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _match_to_item(rule: Rule, match: dict, snapshot: Path, n: int) -> ReportItem | None:
    try:
        rel = match["file"]
        line = int(match["range"]["start"]["line"]) + 1  # ast-grep is 0-based
        text = str(match.get("text", ""))
    except (KeyError, TypeError, ValueError):
        return None
    fpath = Path(rel)
    if fpath.is_absolute():
        try:
            rel = str(fpath.resolve().relative_to(snapshot.resolve()))
        except ValueError:
            return None  # match outside the snapshot: ignore
    elif rel.startswith("./"):
        rel = rel[2:]
    summary = f"[{rule.id}] [{rule.severity}] {rule.message}: `{_one_line(text)}`"
    return ReportItem(
        id=f"rules-{rule.id}-{n}",
        module="rules",
        kind="rule_hit",
        file=rel,
        line=line,
        symbol=None,
        summary=summary,
        source=f"rule {rule.id}",
        confidence="confirmed",
        cost_tokens=max(1, len(summary) // 3),
    )


def _dedup(seq: list) -> list:
    seen: set = set()
    out: list = []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _run_rules_detailed(snapshot_dir, changed_files, rules_dir=None,
                        ast_grep_cmd=None, added_lines=None) -> _RulesOutcome:
    """Run all loaded rules over the changed files in a snapshot.

    ``added_lines`` maps a repo-relative file to the set of its NEW (head)
    line numbers from the diff. When given, a hit is kept only if its line
    is in the set: rules are about what the MR newly introduces (e.g.
    no-new-any must not report ``any`` that was already in the file).
    When None, every hit is kept (legacy behaviour for direct callers).
    """
    t0 = time.monotonic()
    snapshot = Path(snapshot_dir)

    try:
        import yaml  # noqa: F401  (load_rules needs it; checked here so the
    except ImportError:              # reason is visible even to run_rules)
        return _RulesOutcome(items=[], unknown=[], status="skipped", ms=0,
                             errors=[_YAML_MISSING_MSG])

    loaded = load_rules(rules_dir)
    errors = list(loaded.errors)
    if not loaded.rules and not loaded.found_any:
        return _RulesOutcome(items=[], unknown=[], status="skipped",
                             ms=int((time.monotonic() - t0) * 1000),
                             errors=errors + ["no rule files found"])
    if not loaded.rules:
        return _RulesOutcome(items=[], unknown=[], status="failed",
                             ms=int((time.monotonic() - t0) * 1000),
                             errors=errors)

    cmd = _resolve_ast_grep_cmd(ast_grep_cmd)
    if cmd is None:
        return _RulesOutcome(
            items=[], unknown=[], status="skipped",
            ms=int((time.monotonic() - t0) * 1000),
            errors=errors + ["ast-grep not found (install @ast-grep/cli or set AST_GREP_BIN)"])
    if not _binary_available(cmd):
        return _RulesOutcome(
            items=[], unknown=[], status="skipped",
            ms=int((time.monotonic() - t0) * 1000),
            errors=errors + [f"ast-grep binary not available: {cmd[0]}"])

    scannable = _scannable_files(snapshot, changed_files)
    if not scannable:
        return _RulesOutcome(items=[], unknown=[], status="done",
                             ms=int((time.monotonic() - t0) * 1000),
                             errors=errors)

    items: list[ReportItem] = []
    invoked = 0
    failed_invocations = 0
    for rule in sorted(loaded.rules, key=lambda r: r.id):
        n = 0
        for language in _dedup(rule.languages):
            files = _files_for_language(scannable, language)
            if not files:
                continue
            invoked += 1
            matches, err = _run_one_rule(cmd, rule, language, files, snapshot)
            if err is not None:
                failed_invocations += 1
                errors.append(err)
                continue
            for m in matches:
                item = _match_to_item(rule, m, snapshot, n + 1)
                if item is None:
                    continue
                if added_lines is not None and item.line not in added_lines.get(item.file, set()):
                    continue  # pre-existing line: not this MR's violation
                items.append(item)
                n += 1
    items.sort(key=lambda x: (x.file or "", x.line or 0, x.source))
    status = "failed" if invoked > 0 and failed_invocations == invoked else "done"
    return _RulesOutcome(items=items, unknown=[], status=status,
                         ms=int((time.monotonic() - t0) * 1000), errors=errors)


def run_rules(snapshot_dir, changed_files, rules_dir=None,
              ast_grep_cmd=None, added_lines=None) -> tuple[list[ReportItem], list[UnknownItem], str]:
    """Run the rules over the changed files in a snapshot.

    ``snapshot_dir`` is the frozen worktree; ``changed_files`` are
    repo-relative paths; ``rules_dir`` is the optional project rules dir
    (``None`` means builtin rules only). ``added_lines`` maps a file to
    its new (head) line numbers; when given, only hits on added lines
    are kept. Returns ``(items, unknown, status)`` with ``status`` in
    ``done | skipped | failed``. ``unknown`` is always empty for now (see
    module docstring). ``ast_grep_cmd`` overrides the ast-grep binary
    resolution (tests / explicit override).
    """
    outcome = _run_rules_detailed(snapshot_dir, changed_files, rules_dir,
                                  ast_grep_cmd, added_lines)
    return outcome.items, outcome.unknown, outcome.status


def run_rules_module(snapshot_dir, changed_files, rules_dir=None,
                     ast_grep_cmd=None, added_lines=None) -> dict:
    """Phase 3 integration point: the rules engine as a Fact Engine module.

    Returns a dict with exactly the fields of ``modules.base.ModuleResult``
    (module/status/items/unknown/ms/error), so the Fact Engine can plug it in
    with ``ModuleResult(**run_rules_module(...))`` once ``modules/base.py``
    exists. ``error`` is None when nothing went wrong, else a ``"; "``-joined
    list of diagnostics (load warnings, per-rule failures, ast-grep problems).
    """
    outcome = _run_rules_detailed(snapshot_dir, changed_files, rules_dir,
                                  ast_grep_cmd, added_lines)
    return {
        "module": "rules",
        "status": outcome.status,
        "items": outcome.items,
        "unknown": outcome.unknown,
        "ms": outcome.ms,
        "error": "; ".join(outcome.errors) if outcome.errors else None,
    }
