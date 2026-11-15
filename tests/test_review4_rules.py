"""Tests for review4.rules (rule engine, Phase 3).

Rule execution tests use temp dirs for both rules and code snippets; they do
not depend on the fixture repo. ast-grep is resolved by the engine
(PATH, ~/.local/bin, or npx fallback); the missing-binary case is tested by
injecting a nonexistent command.
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4.rules import BUILTIN_RULES_DIR, load_rules, run_rules, run_rules_module

BUILTIN_IDS = {
    "no-string-route-navigation",
    "fetch-requires-signal",
    "no-direct-async-storage",
    "subscribe-return-discarded",
    "no-new-any",
    # Phase 1 defect coverage (2026-11-15): items 29-34, 41, 42.
    "tautological-condition",
    "assignment-in-condition",
    "effect-interval-no-cleanup",
    "effect-listener-no-cleanup",
    "floating-promise",
    "infinite-loop-no-exit",
    "recursion-no-base-case",
    "duplicate-call-same-block",
    "dangerous-inner-html",
    "sql-string-concat",
    "weak-hash",
    "deprecated-create-cipher",
    "weak-cipheriv-algo",
}

NAV_CODE = """export function a(navigation: any, id: string) {
  navigation.navigate('Detail' + id);
}
export function b(navigation: any, id: string) {
  navigation.navigate(`Detail/${id}`);
}
export function c(navigation: any) {
  navigation.navigate('Home');
}
export function d(navigation: any, name: string) {
  navigation.navigate(name);
}
export function e(navigation: any, x: number) {
  navigation.navigate('Detail', { id: x + 1 });
}
export function f(navigation: any, id: string) {
  navigation.push('Detail' + id);
}
"""

FETCH_CODE = """export async function a(url: string) {
  return fetch(url);
}
export async function b(url: string) {
  return fetch(url, { headers: {} });
}
export async function c(url: string, opts: any) {
  return fetch(url, opts);
}
export async function d(url: string, signal: AbortSignal) {
  return fetch(url, { signal });
}
export async function e(url: string, ctrl: AbortController) {
  return fetch(url, { signal: ctrl.signal });
}
export async function f(url: string) {
  return fetch(url, { timeout: 5000 });
}
export async function g(url: string, signal: AbortSignal) {
  return fetch(url, { headers: {}, signal });
}
export async function h(url: string, signal: AbortSignal) {
  return fetch(url, { signal, headers: {} });
}
"""

STORAGE_CODE = """import AsyncStorage from '@react-native-async-storage/async-storage';
export async function a() {
  return AsyncStorage.getItem('k');
}
export async function b() {
  await AsyncStorage.setItem('k', 'v');
}
export async function c() {
  await AsyncStorage.clear();
}
export async function d(storage: any) {
  return storage.getItem('k');
}
"""

SUBSCRIBE_CODE = """export function a(store: any, fn: any) {
  store.subscribe(fn);
}
export function b(store: any, fn: any) {
  const unsub = store.subscribe(fn);
  return unsub;
}
export function c(store: any, fn: any) {
  return store.subscribe(fn);
}
export function d(store: any, fn: any, useEffect: any) {
  useEffect(() => store.subscribe(fn), []);
}
export function e(store: any, fn: any, useEffect: any) {
  useEffect(() => { store.subscribe(fn); }, []);
}
"""

ANY_CODE = """export function a(x: any) { return x; }
export function b(x: string) { return x; }
export const c: any = 1;
export const d: any[] = [];
export const e: Record<string, any> = {};
export const f = 1 as any;
export const any = 1;
export function g(x: number) { return x; }
"""

TSX_CODE = """export function Screen(navigation: any, id: string) {
  navigation.navigate('Detail' + id);
  return null;
}
"""

ALL_CODE = """import AsyncStorage from '@react-native-async-storage/async-storage';
import { useEffect } from "react";
import crypto from "crypto";
export async function load(navigation: Nav, url: string, store: Store, fn: () => void) {
  navigation.navigate('Detail' + 'x');
  await fetch(url);
  await AsyncStorage.getItem('k');
  store.subscribe(fn);
  const v: any = 1;
  fetch(url);
  if (true) { return v; }
  return v;
}
export function conds(x: number, y: number) {
  if (x = 5) { return x; }
  return y;
}
export function eff() {
  useEffect(() => {
    const id = setInterval(() => console.log("t"), 1000);
  }, []);
  useEffect(() => {
    window.addEventListener("resize", () => console.log("r"));
  }, []);
  return null;
}
export function loops() {
  for (;;) { console.log("loop"); }
}
export function rec(n: number) {
  return rec(n - 1);
}
export function dups() {
  foo(1);
  foo(1);
  return 0;
}
export async function sql(db: any, id: string) {
  return db.query("SELECT * FROM t WHERE id = " + id);
}
export function hashes(input: string) {
  return crypto.createHash("md5").update(input).digest("hex");
}
export function ciphers(key: string, iv: string) {
  const c1 = crypto.createCipher("aes-128-ecb", key);
  const c2 = crypto.createCipheriv("des-cbc", key, iv);
  return [c1, c2];
}
"""

ALL_TSX_CODE = """import React from "react";
export function View(props: { html: string }) {
  return <div dangerouslySetInnerHTML={{ __html: props.html }} />;
}
"""

TAUT_CODE = """export function a(cond: boolean) {
  if (true) { return 1; }
  if (false) { return 2; }
  if (cond) { return 3; }
  while (true) { break; }
  while (cond) { break; }
  return 0;
}
"""

ASSIGN_CODE = """export function a(x: number, y: number) {
  if (x = 5) { return 1; }
  if (x == 5) { return 2; }
  if ((x = 6) === y) { return 3; }
  while (y = 7) { break; }
  return 0;
}
"""

EFFECT_TIMER_CODE = """import { useEffect } from "react";
export function a() {
  useEffect(() => {
    const id = setInterval(() => console.log("tick"), 1000);
  }, []);
  useEffect(() => {
    const id = setInterval(() => console.log("tick"), 1000);
    return () => clearInterval(id);
  }, []);
  useEffect(() => { console.log("ok"); }, []);
  return null;
}
"""

EFFECT_LISTENER_CODE = """import { useEffect } from "react";
export function a() {
  useEffect(() => {
    window.addEventListener("resize", () => console.log("r"));
  }, []);
  useEffect(() => {
    window.addEventListener("resize", () => console.log("r"));
    return () => window.removeEventListener("resize", () => {});
  }, []);
  return null;
}
"""

FLOAT_CODE = """export async function a(url: string) {
  fetch(url);
  const r = await fetch(url);
  fetch(url).then((res) => res.json());
  return fetch(url);
  const p = Promise.all([fetch(url)]);
  Promise.all([fetch(url)]);
  axios.get(url);
  await axios.get(url);
  return 0;
}
"""

LOOP_CODE = """export function a(cond: boolean) {
  while (true) { console.log("loop"); }
  while (true) { if (cond) break; }
  while (true) { return; }
  for (;;) { console.log("for"); }
  for (;;) { break; }
  while (cond) { console.log("x"); }
  return;
}
"""

RECUR_CODE = """export function bad(n: number) {
  return bad(n - 1);
}
export function ok(n: number) {
  if (n <= 0) return 0;
  return ok(n - 1);
}
export function ternary(n: number) {
  return n <= 0 ? 0 : ternary(n - 1);
}
export const arrowBad = (n: number) => {
  return arrowBad(n - 1);
};
export const arrowOk = (n: number) => {
  if (n <= 0) return 0;
  return arrowOk(n - 1);
};
export function annotated(n: number): number {
  return annotated(n - 1);
}
"""

DUP_CODE = """export function a() {
  foo(1);
  foo(1);
  bar(2);
  foo(2);
  foo(2);
}
export function b() {
  foo(1);
  foo(2);
  bar(1);
}
"""

INNERHTML_CODE = """import React from "react";
export function View(props: { html: string }) {
  const safe = <div dangerouslySetInnerHTML={{ __html: "<b>static</b>" }} />;
  const risky = <div dangerouslySetInnerHTML={{ __html: props.html }} />;
  return <>{safe}{risky}</>;
}
"""

SQL_CODE = """export async function loadUser(db: any, id: string) {
  const a = await db.query("SELECT * FROM users WHERE id = " + id);
  const b = await db.query(`SELECT * FROM users WHERE id = ${id}`);
  const c = await db.query("SELECT * FROM users");
  const d = await db.query("SELECT * FROM users WHERE id = ?", [id]);
  const e = await db.query("DELETE FROM t WHERE id = " + id);
  return [a, b, c, d, e];
}
"""

HASH_CODE = """import crypto from "crypto";
export function hashes(input: string) {
  const h1 = crypto.createHash("md5").update(input).digest("hex");
  const h2 = crypto.createHash("sha256").update(input).digest("hex");
  const h3 = crypto.createHash("sha1").update(input).digest("hex");
  const algo = "md5";
  const h4 = crypto.createHash(algo).update(input).digest("hex");
  return [h1, h2, h3, h4];
}
"""

CIPHER_CODE = """import crypto from "crypto";
export function ciphers(key: string, iv: string) {
  const c1 = crypto.createCipher("aes-128-ecb", key);
  const c2 = crypto.createCipheriv("aes-256-gcm", key, iv);
  const c3 = crypto.createCipheriv("des-ede3-cbc", key, iv);
  const c4 = crypto.createCipheriv("rc4", key, iv);
  return [c1, c2, c3, c4];
}
"""


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class RulesTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.snap = self.root / "snap"
        self.snap.mkdir()
        self.rules_dir = self.root / "rules"
        self.rules_dir.mkdir()

    def _code(self, name: str, text: str) -> str:
        _write(self.snap / name, text)
        return name

    def _rule_file(self, name: str, text: str) -> Path:
        return _write(self.rules_dir / name, text)

    def _check_rule(self, rule_id: str, code: str, filename: str = "t.ts"):
        """Run one builtin rule (copied into the temp rules dir) over a snippet.

        Returns the items produced by that rule only (other builtin rules may
        also match the snippet; they are filtered out by source).
        """
        shutil.copy(BUILTIN_RULES_DIR / f"{rule_id}.yml",
                    self.rules_dir / f"{rule_id}.yml")
        self._code(filename, code)
        items, unknown, status = run_rules(self.snap, [filename], self.rules_dir)
        self.assertEqual(status, "done", f"rule {rule_id} run status")
        self.assertEqual(unknown, [])
        return [it for it in items if it.source == f"rule {rule_id}"]

    @staticmethod
    def _lines(items):
        return sorted(it.line for it in items)


class TestLoadRules(RulesTestBase):
    def test_builtin_rules_load(self):
        loaded = load_rules(None)
        self.assertEqual({r.id for r in loaded.rules}, BUILTIN_IDS)
        self.assertEqual(loaded.found_any, True)
        for r in loaded.rules:
            self.assertEqual(r.scope, "global")
            self.assertTrue(r.pattern)

    def test_scope_override_repo_beats_team_beats_global(self):
        for scope, msg in (("global", "global message"), ("team", "team message"),
                           ("repo", "repo message")):
            self._rule_file(f"x-{scope}.yml", f"""id: x-rule
scope: {scope}
severity: warning
message: "{msg}"
pattern:
  pattern: fetch($URL)
""")
        loaded = load_rules(self.rules_dir)
        winners = [r for r in loaded.rules if r.id == "x-rule"]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0].scope, "repo")
        self.assertEqual(winners[0].message, "repo message")
        self.assertTrue(any("x-rule" in e and "warning" in e for e in loaded.errors))

    def test_project_rule_beats_builtin_at_same_scope(self):
        self._rule_file("override.yml", """id: no-new-any
scope: global
severity: error
message: "overridden message"
pattern:
  kind: predefined_type
  regex: ^any$
""")
        loaded = load_rules(self.rules_dir)
        winners = [r for r in loaded.rules if r.id == "no-new-any"]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0].message, "overridden message")
        self.assertEqual(winners[0].severity, "error")

    def test_extends_inherits_pattern_and_overrides_message(self):
        self._rule_file("base.yml", """id: base-fetch
scope: global
severity: warning
message: "base message"
abstract: true
pattern:
  pattern: fetch($URL)
""")
        self._rule_file("child.yml", """id: fetch-child
scope: repo
severity: error
message: "child message"
extends: base.yml
""")
        loaded = load_rules(self.rules_dir)
        by_id = {r.id: r for r in loaded.rules}
        self.assertNotIn("base-fetch", by_id)  # abstract: never a runnable rule
        child = by_id["fetch-child"]
        self.assertEqual(child.scope, "repo")
        self.assertEqual(child.severity, "error")
        self.assertEqual(child.message, "child message")
        self.assertEqual(child.pattern, {"pattern": "fetch($URL)"})

    def test_extends_missing_target(self):
        self._rule_file("child.yml", """id: orphan
scope: repo
message: "orphan"
extends: nope.yml
pattern:
  pattern: fetch($URL)
""")
        loaded = load_rules(self.rules_dir)
        self.assertNotIn("orphan", {r.id for r in loaded.rules})
        self.assertTrue(any("extends" in e and "nope.yml" in e for e in loaded.errors))

    def test_extends_cycle(self):
        self._rule_file("a.yml", """id: cyc-a
scope: global
message: "a"
extends: b.yml
pattern:
  pattern: fetch($URL)
""")
        self._rule_file("b.yml", """id: cyc-b
scope: global
message: "b"
extends: a.yml
pattern:
  pattern: fetch($URL)
""")
        loaded = load_rules(self.rules_dir)
        self.assertNotIn("cyc-a", {r.id for r in loaded.rules})
        self.assertNotIn("cyc-b", {r.id for r in loaded.rules})
        self.assertTrue(any("cycle" in e for e in loaded.errors))

    def test_invalid_yaml_does_not_block_other_rules(self):
        self._rule_file("bad.yml", "id: [unclosed\n  scope: global\n")
        self._rule_file("good.yml", """id: good-rule
scope: global
message: "good"
pattern:
  pattern: fetch($URL)
""")
        loaded = load_rules(self.rules_dir)
        self.assertIn("good-rule", {r.id for r in loaded.rules})
        self.assertTrue(any("bad.yml" in e for e in loaded.errors))

    def test_missing_required_fields(self):
        self._rule_file("no-id.yml", """scope: global
message: "x"
pattern:
  pattern: fetch($URL)
""")
        self._rule_file("no-pattern.yml", """id: no-pat
scope: global
message: "x"
""")
        self._rule_file("no-message.yml", """id: no-msg
scope: global
pattern:
  pattern: fetch($URL)
""")
        loaded = load_rules(self.rules_dir)
        ids = {r.id for r in loaded.rules}
        self.assertNotIn("no-pat", ids)
        self.assertNotIn("no-msg", ids)
        self.assertEqual(len(loaded.errors), 3)

    def test_rules_dir_as_single_file(self):
        single = self._rule_file("only.yml", """id: single-rule
scope: team
message: "single"
pattern:
  pattern: fetch($URL)
""")
        loaded = load_rules(single)
        self.assertIn("single-rule", {r.id for r in loaded.rules})

    def test_missing_rules_dir_falls_back_to_builtin(self):
        loaded = load_rules(self.root / "does-not-exist")
        self.assertEqual({r.id for r in loaded.rules}, BUILTIN_IDS)
        self.assertTrue(any("not found" in e for e in loaded.errors))


class TestBuiltinRules(RulesTestBase):
    def test_navigation_string_concat_hit_and_miss(self):
        items = self._check_rule("no-string-route-navigation", NAV_CODE)
        self.assertEqual(self._lines(items), [2, 5, 17])

    def test_navigation_tsx(self):
        items = self._check_rule("no-string-route-navigation", TSX_CODE, "screen.tsx")
        self.assertEqual(self._lines(items), [2])

    def test_fetch_requires_signal_hit_and_miss(self):
        items = self._check_rule("fetch-requires-signal", FETCH_CODE)
        self.assertEqual(self._lines(items), [2, 5, 8])

    def test_async_storage_hit_and_miss(self):
        items = self._check_rule("no-direct-async-storage", STORAGE_CODE)
        self.assertEqual(self._lines(items), [3, 6, 9])

    def test_subscribe_return_discarded_hit_and_miss(self):
        items = self._check_rule("subscribe-return-discarded", SUBSCRIBE_CODE)
        self.assertEqual(self._lines(items), [2, 15])

    def test_no_new_any_hit_and_miss(self):
        items = self._check_rule("no-new-any", ANY_CODE)
        self.assertEqual(self._lines(items), [1, 3, 4, 5, 6])

    def test_all_builtin_rules_together(self):
        self._code("all.ts", ALL_CODE)
        self._code("all.tsx", ALL_TSX_CODE)
        items, unknown, status = run_rules(self.snap, ["all.ts", "all.tsx"], None)
        self.assertEqual(status, "done")
        self.assertEqual(unknown, [])
        by_rule = {}
        for it in items:
            by_rule.setdefault(it.source, []).append(it.line)
        self.assertEqual(set(by_rule), {f"rule {i}" for i in BUILTIN_IDS})
        self.assertEqual(by_rule["rule no-string-route-navigation"], [5])
        self.assertEqual(by_rule["rule fetch-requires-signal"], [6, 10])
        self.assertEqual(by_rule["rule no-direct-async-storage"], [7])
        self.assertEqual(by_rule["rule subscribe-return-discarded"], [8])
        self.assertEqual(by_rule["rule no-new-any"], [9, 38])
        self.assertEqual(by_rule["rule floating-promise"], [10])
        self.assertEqual(by_rule["rule tautological-condition"], [11])
        self.assertEqual(by_rule["rule assignment-in-condition"], [15])
        self.assertEqual(by_rule["rule effect-interval-no-cleanup"], [20])
        self.assertEqual(by_rule["rule effect-listener-no-cleanup"], [23])
        self.assertEqual(by_rule["rule infinite-loop-no-exit"], [28])
        self.assertEqual(by_rule["rule recursion-no-base-case"], [31])
        self.assertEqual(by_rule["rule duplicate-call-same-block"], [33])
        self.assertEqual(by_rule["rule sql-string-concat"], [39])
        self.assertEqual(by_rule["rule weak-hash"], [42])
        self.assertEqual(by_rule["rule deprecated-create-cipher"], [45])
        self.assertEqual(by_rule["rule weak-cipheriv-algo"], [46])
        self.assertEqual(by_rule["rule dangerous-inner-html"], [3])


class TestNewBuiltinRules(RulesTestBase):
    """Phase 1 defect coverage: items 29-34, 41, 42 (2026-11-15)."""

    def test_tautological_condition(self):
        items = self._check_rule("tautological-condition", TAUT_CODE)
        self.assertEqual(self._lines(items), [2, 3, 5])

    def test_assignment_in_condition(self):
        items = self._check_rule("assignment-in-condition", ASSIGN_CODE)
        # line 4 nests the assignment inside === : deliberate, not a hit.
        self.assertEqual(self._lines(items), [2, 5])

    def test_effect_interval_no_cleanup(self):
        items = self._check_rule("effect-interval-no-cleanup", EFFECT_TIMER_CODE)
        self.assertEqual(self._lines(items), [4])

    def test_effect_listener_no_cleanup(self):
        items = self._check_rule("effect-listener-no-cleanup", EFFECT_LISTENER_CODE)
        self.assertEqual(self._lines(items), [4])

    def test_floating_promise(self):
        items = self._check_rule("floating-promise", FLOAT_CODE)
        self.assertEqual(self._lines(items), [2, 7, 8])

    def test_infinite_loop_no_exit(self):
        items = self._check_rule("infinite-loop-no-exit", LOOP_CODE)
        self.assertEqual(self._lines(items), [2, 5])

    def test_recursion_no_base_case(self):
        items = self._check_rule("recursion-no-base-case", RECUR_CODE)
        # line 19 (annotated) is a documented gap: ast-grep patterns
        # cannot express a return-type annotation, so it is not matched.
        self.assertEqual(self._lines(items), [2, 12])

    def test_duplicate_call_same_block(self):
        items = self._check_rule("duplicate-call-same-block", DUP_CODE)
        self.assertEqual(self._lines(items), [1])

    def test_dangerous_inner_html(self):
        items = self._check_rule("dangerous-inner-html", INNERHTML_CODE, "t.tsx")
        # static HTML is flagged too: the API itself is worth a look.
        self.assertEqual(self._lines(items), [3, 4])

    def test_sql_string_concat(self):
        items = self._check_rule("sql-string-concat", SQL_CODE)
        self.assertEqual(self._lines(items), [2, 3, 6])

    def test_weak_hash(self):
        items = self._check_rule("weak-hash", HASH_CODE)
        self.assertEqual(self._lines(items), [3, 5])

    def test_deprecated_create_cipher_and_weak_cipheriv(self):
        items = self._check_rule("deprecated-create-cipher", CIPHER_CODE)
        self.assertEqual(self._lines(items), [3])
        items = self._check_rule("weak-cipheriv-algo", CIPHER_CODE)
        self.assertEqual(self._lines(items), [5, 6])

    def test_constraints_reach_ast_grep(self):
        # The engine must pass top-level `constraints` through to the
        # inline ast-grep document (nested under `rule:` ast-grep rejects
        # the document). The sql/hash hit/miss tests above prove the
        # plumbing end to end; here we check the loader keeps the field.
        loaded = load_rules(None)
        by_id = {r.id: r for r in loaded.rules}
        self.assertEqual(by_id["sql-string-concat"].constraints,
                         {"SQL": {"regex": "(?i)(SELECT|INSERT|UPDATE|DELETE).*"
                                           "(\\+|\\$\\{)"}})
        self.assertEqual(by_id["weak-hash"].constraints,
                         {"ALGO": {"regex": "^[\"'](md5|sha1)[\"']$"}})
        self.assertEqual(by_id["tautological-condition"].constraints, {})

    def test_invalid_constraints_rejected(self):
        self._rule_file("bad.yml", """id: bad-constraints
scope: global
message: "bad"
pattern:
  pattern: fetch($URL)
constraints: not-a-dict
""")
        loaded = load_rules(self.rules_dir)
        self.assertNotIn("bad-constraints", {r.id for r in loaded.rules})
        self.assertTrue(any("bad-constraints" in e and "constraints" in e
                            for e in loaded.errors))


class TestRunRules(RulesTestBase):
    def test_ast_grep_missing_returns_skipped(self):
        self._code("t.ts", "export const x = fetch('/a');\n")
        items, unknown, status = run_rules(
            self.snap, ["t.ts"], None, ast_grep_cmd=["/nonexistent/ast-grep"])
        self.assertEqual((items, unknown, status), ([], [], "skipped"))

    def test_no_scannable_files(self):
        self._code("README.md", "# hi\n")
        items, unknown, status = run_rules(self.snap, ["README.md"], None)
        self.assertEqual((items, unknown, status), ([], [], "done"))

    def test_empty_changed_files(self):
        items, unknown, status = run_rules(self.snap, [], None)
        self.assertEqual((items, unknown, status), ([], [], "done"))

    def test_missing_changed_file_skipped(self):
        items, unknown, status = run_rules(self.snap, ["gone.ts"], None)
        self.assertEqual((items, unknown, status), ([], [], "done"))

    def test_item_shape(self):
        items = self._check_rule("fetch-requires-signal", FETCH_CODE)
        hit = [it for it in items if it.line == 2][0]
        self.assertEqual(hit.module, "rules")
        self.assertEqual(hit.kind, "rule_hit")
        self.assertEqual(hit.confidence, "confirmed")
        self.assertEqual(hit.source, "rule fetch-requires-signal")
        self.assertEqual(hit.file, "t.ts")
        self.assertIsNone(hit.symbol)
        self.assertTrue(hit.id.startswith("rules-fetch-requires-signal-"))
        self.assertGreaterEqual(hit.cost_tokens, 1)
        self.assertIn("fetch", hit.summary)
        ids = [it.id for it in items]
        self.assertEqual(len(ids), len(set(ids)))

    def test_run_rules_module_shape(self):
        self._code("t.ts", "export const x = fetch('/a');\n")
        mod = run_rules_module(self.snap, ["t.ts"], None)
        self.assertEqual(set(mod), {"module", "status", "items", "unknown", "ms", "error"})
        self.assertEqual(mod["module"], "rules")
        self.assertEqual(mod["status"], "done")
        self.assertEqual(mod["unknown"], [])
        self.assertGreaterEqual(mod["ms"], 0)
        self.assertIsNone(mod["error"])
        self.assertEqual(len(mod["items"]), 1)

    def test_bad_rule_file_does_not_block_other_rules(self):
        self._rule_file("bad.yml", "id: [unclosed\n  scope: global\n")
        self._rule_file("good.yml", """id: good-rule
scope: global
message: "good"
pattern:
  pattern: fetch($URL)
""")
        self._code("t.ts", "export const x = fetch('/a');\n")
        items, unknown, status = run_rules(self.snap, ["t.ts"], self.rules_dir)
        self.assertEqual(status, "done")
        # The builtin fetch rule also matches fetch('/a'); the point is the
        # good project rule still runs despite the broken file next to it.
        self.assertEqual(sorted(it.source for it in items),
                         ["rule fetch-requires-signal", "rule good-rule"])
        self.assertEqual([it.line for it in items
                          if it.source == "rule good-rule"], [1])
        mod = run_rules_module(self.snap, ["t.ts"], self.rules_dir)
        self.assertIsNotNone(mod["error"])
        self.assertIn("bad.yml", mod["error"])

    def test_missing_rules_dir_falls_back_to_builtin(self):
        self._code("t.ts", "export const x = fetch('/a');\n")
        items, unknown, status = run_rules(self.snap, ["t.ts"], self.root / "nope")
        self.assertEqual(status, "done")
        self.assertEqual([it.source for it in items], ["rule fetch-requires-signal"])


class TestAddedLinesFilter(RulesTestBase):
    """Item 1: only hits on added lines are kept (2026-11-13 layout MR:
    10 no-new-any hits, all pre-existing ``any`` outside the diff)."""

    CODE = ("export function old(x: any) { return x; }\n"
            "export function mid(x: number) { return x; }\n"
            "export function added(x: any) { return x; }\n")

    def test_only_added_line_hit_kept(self):
        shutil.copy(BUILTIN_RULES_DIR / "no-new-any.yml",
                    self.rules_dir / "no-new-any.yml")
        self._code("t.ts", self.CODE)
        items, _, status = run_rules(self.snap, ["t.ts"], self.rules_dir,
                                     added_lines={"t.ts": {3}})
        self.assertEqual(status, "done")
        hits = [it for it in items if it.source == "rule no-new-any"]
        self.assertEqual([it.line for it in hits], [3])

    def test_no_added_lines_keeps_all_hits(self):
        # added_lines=None is the legacy behaviour for direct callers.
        items = self._check_rule("no-new-any", self.CODE)
        self.assertEqual(self._lines(items), [1, 3])

    def test_file_missing_from_map_yields_no_hits(self):
        shutil.copy(BUILTIN_RULES_DIR / "no-new-any.yml",
                    self.rules_dir / "no-new-any.yml")
        self._code("t.ts", self.CODE)
        items, _, status = run_rules(self.snap, ["t.ts"], self.rules_dir,
                                     added_lines={"other.ts": {1}})
        self.assertEqual(status, "done")
        self.assertEqual([it for it in items
                          if it.source == "rule no-new-any"], [])


if __name__ == "__main__":
    unittest.main()
