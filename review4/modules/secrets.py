"""Module: secrets (item 40).

Language-agnostic scan of ADDED diff lines for leaked secrets: named
patterns (AWS keys, GitHub/Slack tokens, private keys, JWTs, key=value
assignments) plus a Shannon-entropy check on long quoted strings.

A hit is evidence, not a verdict: test fixtures and example values
false-positive (confidence "heuristic"), and the reviewer judges whether
the value is real. The value itself NEVER goes into the report: the
summary keeps only the first 4 and last 2 characters of the match, the
rest is redacted.

Runs on the diff only (no snapshot, no tools). Never fails the run.

Lock files are skipped entirely: their integrity hashes are high-entropy
strings that false-positive the entropy check, and a big lockfile diff
would eat the whole item cap with noise (observed: 20/20 items from
package-lock.json on a rollback MR).
"""
from __future__ import annotations

import math
import re
import time
from collections import Counter

from ..schemas import ReportItem
from .base import ModuleContext, ModuleResult

# (name, regex) — named secret shapes. Keep the list short and precise;
# the entropy check below is the catch-all for the long tail.
PATTERNS: list[tuple[str, re.Pattern]] = [
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github_token", re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{22,}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("private_key", re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")),
    ("api_key_assignment", re.compile(
        r"(?i)(?:api[_-]?key|secret|passwd|password|access[_-]?token)"
        r"\s*[:=]\s*['\"]([^'\"]{8,})['\"]")),
    ("connection_string", re.compile(
        r"(?i)(?:mongodb(?:\+srv)?|postgres(?:ql)?|mysql|redis)"
        r"://[^'\"\s]+:([^'\"\s]+)@")),
]
_QUOTED = re.compile(r"""['"`]([^'"`\s]{20,200})['"`]""")
MIN_ENTROPY = 4.5
MAX_ITEMS = 20

# Dependency lock files: never scanned (see module docstring).
LOCK_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
    "Gemfile.lock", "Cargo.lock", "poetry.lock", "Pipfile.lock",
    "composer.lock", "go.sum",
}


def _is_lock_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in LOCK_FILES or name.endswith(".lock")


def _entropy(text: str) -> float:
    """Shannon entropy in bits per character."""
    if not text:
        return 0.0
    counts = Counter(text)
    n = len(text)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _looks_random(text: str) -> bool:
    """High-entropy string that is not a URL, path or sentence: mixed
    letter/digit classes, no spaces, no slashes, no ://."""
    if "://" in text or "/" in text or " " in text:
        return False
    has_lower = any(c.islower() for c in text)
    has_upper = any(c.isupper() for c in text)
    has_digit = any(c.isdigit() for c in text)
    return (has_lower + has_upper + has_digit) >= 2


def _redacted(match: str) -> str:
    """First 4 + last 2 characters, middle redacted. Never the full value."""
    if len(match) <= 8:
        return match[:2] + "***" + match[-1:]
    return match[:4] + "***" + match[-2:]


def scan_text(text: str) -> list[tuple[str, str]]:
    """Scan one line; returns [(pattern_name, value_to_display)].

    The display value is the secret itself for most patterns; for
    assignment / connection-string patterns it is only the captured
    secret part (group 1), so the summary never shows the key name's
    surroundings as if they were the secret. The entropy check skips
    spans already covered by a named pattern."""
    found: list[tuple[str, str]] = []
    covered: list[tuple[int, int]] = []
    for name, pattern in PATTERNS:
        for m in pattern.finditer(text):
            value = m.group(1) if m.lastindex else m.group(0)
            found.append((name, value))
            covered.append((m.start(), m.end()))
    for m in _QUOTED.finditer(text):
        value = m.group(1)
        if any(s <= m.start(1) and m.end(1) <= e for s, e in covered):
            continue
        if _entropy(value) >= MIN_ENTROPY and _looks_random(value):
            found.append(("high_entropy_string", value))
    return found


def run(ctx: ModuleContext) -> ModuleResult:
    started = time.monotonic()
    module = "secrets"
    items: list[ReportItem] = []
    scanned = 0
    lock_skipped = 0
    for f in ctx.diff.files:
        if not f.head_path:
            continue
        if _is_lock_file(f.head_path):
            lock_skipped += 1
            continue
        for hunk in f.hunks:
            for line in hunk.added_lines():
                if line.new_no is None:
                    continue
                scanned += 1
                for name, match in scan_text(line.text):
                    if len(items) >= MAX_ITEMS:
                        break
                    items.append(ReportItem(
                        id="", module=module, kind="secret", file=f.head_path,
                        line=line.new_no, symbol=None,
                        summary=(f"possible secret ({name}) at "
                                 f"{f.head_path}:{line.new_no}: "
                                 f"`{_redacted(match)}` "
                                 f"(length {len(match)}, value redacted) — "
                                 f"check whether this is a real credential, "
                                 f"not a test fixture"),
                        source="secrets regex + entropy scan of added lines",
                        confidence="heuristic"))
    ms = int((time.monotonic() - started) * 1000)
    result = ModuleResult(module=module, status="done", items=items, ms=ms)
    result.details["added_lines_scanned"] = scanned
    result.details["lock_files_skipped"] = lock_skipped
    if len(items) >= MAX_ITEMS:
        result.details["items_truncated"] = True
    return result
