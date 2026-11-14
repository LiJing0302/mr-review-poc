"""Tests for review4.modules.contracts (contract evidence collection).

End-to-end: a temp git repo is built from the tiny_repo fixture plus
contract-shaped changes (a removed .sort(), conflicting boolean
defaults, a changed default), and FactEngine.retrieve() runs on the
real diff. No model API is called anywhere. Pure helpers are tested
directly.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4 import schemas
from review4.diffparse import DiffLine, DiffPacket, FileChange, Hunk, parse_diff
from review4.fact_engine import FactEngine
from review4.modules import contracts as contracts_mod
from review4.modules.base import ModuleContext
from review4.snapshot import create_snapshot, remove_snapshot

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tiny_repo"


def _copy_fixture(dest: Path) -> None:
    for item in FIXTURE.iterdir():
        if item.name in ("node_modules", ".codegraph"):
            continue
        if item.is_dir():
            shutil.copytree(item, dest / item.name)
        else:
            shutil.copy2(item, dest / item.name)
    os.symlink(FIXTURE / "node_modules", dest / "node_modules")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True)


ORDERS_BASE = '''export interface Booking {
  id: string;
  start: Date;
}

export class BookingService {
  getRecurringBookings(bookings: Booking[]): Booking[] {
    return bookings.sort((a, b) => a.start.getTime() - b.start.getTime());
  }

  getSeatedBookings(bookings: Booking[]): Booking[] {
    return bookings.sort((a, b) => a.start.getTime() - b.start.getTime());
  }
}
'''

ORDERS_TEST = '''import { BookingService } from "./orders";

// Minimal test (no runner): asserts are plain throws.
export function testSeatedOrder(): void {
  const svc = new BookingService();
  const out = svc.getSeatedBookings([
    { id: "b", start: new Date("2026-02-01") },
    { id: "a", start: new Date("2026-01-01") },
  ]);
  // getSeatedBookings returns bookings in chronological order
  if (out[0].id !== "a") {
    throw new Error("getSeatedBookings did not sort chronologically");
  }
}
'''

NOTIFY_BASE = '''export interface NotifyOpts {
  urgent?: boolean;
}

export function notifyOpts(opts: NotifyOpts): { urgent: boolean } {
  return { urgent: opts.urgent ?? false };
}
'''

PAYLOAD_HEAD = '''export interface BookingDto {
  requestReschedule?: boolean;
}

export function buildPayload(dto: BookingDto): { requestReschedule: boolean } {
  return { requestReschedule: dto.requestReschedule ?? true };
}
'''

FACTORY_HEAD = '''import type { BookingDto } from "./payload";

export function buildFromFactory(dto: BookingDto): { requestReschedule: boolean } {
  return { requestReschedule: dto.requestReschedule ?? false };
}
'''


def _make_repo_with_head(root: Path):
    """Temp repo with base + head commits; returns (repo, base, head, diff)."""
    repo = root / "repo"
    repo.mkdir()
    _copy_fixture(repo)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write("node_modules\n")
    (repo / "src" / "orders.ts").write_text(ORDERS_BASE, encoding="utf-8")
    (repo / "src" / "orders.test.ts").write_text(ORDERS_TEST, encoding="utf-8")
    (repo / "src" / "notify.ts").write_text(NOTIFY_BASE, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    orders = repo / "src" / "orders.ts"
    text = orders.read_text(encoding="utf-8")
    text = text.replace(
        "  getSeatedBookings(bookings: Booking[]): Booking[] {\n"
        "    return bookings.sort((a, b) => a.start.getTime() - b.start.getTime());\n"
        "  }",
        "  getSeatedBookings(bookings: Booking[]): Booking[] {\n"
        "    return bookings;\n"
        "  }")
    orders.write_text(text, encoding="utf-8")
    notify = repo / "src" / "notify.ts"
    ntext = notify.read_text(encoding="utf-8")
    ntext = ntext.replace("opts.urgent ?? false", "opts.urgent ?? true")
    notify.write_text(ntext, encoding="utf-8")
    (repo / "src" / "payload.ts").write_text(PAYLOAD_HEAD, encoding="utf-8")
    (repo / "src" / "factory.ts").write_text(FACTORY_HEAD, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    diff = _git(repo, "diff", base, head).stdout
    return repo, base, head, diff


class ContractsEndToEndTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo, self.base, self.head, self.diff_text = _make_repo_with_head(self.root)
        self.packet = parse_diff(self.diff_text)
        self.snap = create_snapshot(str(self.repo), self.head, self.base)
        self.addCleanup(remove_snapshot, self.snap)

    def _contracts_items(self, report):
        return [it for it in report.items if it.module == "contracts"]

    def test_removed_sort_detected_with_sibling_and_test_evidence(self):
        report = FactEngine().retrieve(self.packet, self.snap)
        items = [it for it in self._contracts_items(report)
                 if it.kind == "contract_order"]
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it.symbol, "getSeatedBookings")
        self.assertEqual(it.file, "src/orders.ts")
        self.assertEqual(it.confidence, "heuristic")
        self.assertIn(".sort() removed", it.summary)
        # Sibling that still sorts.
        self.assertIn("getRecurringBookings", it.summary)
        # Test asserting chronological order.
        self.assertIn("orders.test.ts", it.summary)

    def test_conflicting_defaults_in_diff(self):
        report = FactEngine().retrieve(self.packet, self.snap)
        items = [it for it in self._contracts_items(report)
                 if it.kind == "contract_default"]
        by_field = {it.symbol: it for it in items}
        self.assertIn("requestReschedule", by_field)
        self.assertIn("uses true", by_field["requestReschedule"].summary)
        self.assertIn("uses false", by_field["requestReschedule"].summary)
        self.assertIn("src/payload.ts", by_field["requestReschedule"].summary)
        self.assertIn("src/factory.ts", by_field["requestReschedule"].summary)

    def test_changed_default_base_to_head(self):
        report = FactEngine().retrieve(self.packet, self.snap)
        items = [it for it in self._contracts_items(report)
                 if it.kind == "contract_default" and it.symbol == "urgent"]
        self.assertEqual(len(items), 1)
        self.assertIn("uses true", items[0].summary)
        self.assertIn("uses false", items[0].summary)

    def test_no_false_positives_for_unchanged_symbols(self):
        report = FactEngine().retrieve(self.packet, self.snap)
        items = self._contracts_items(report)
        # Exactly 1 sort item + 2 default items; nothing for the sibling
        # that kept its sort or for DEFAULT_RETRY (not a boolean literal).
        self.assertEqual(len(items), 3)
        self.assertEqual(
            sorted((it.kind, it.symbol) for it in items),
            [("contract_default", "requestReschedule"),
             ("contract_default", "urgent"),
             ("contract_order", "getSeatedBookings")])

    def test_module_done_and_not_listed_as_pending(self):
        report = FactEngine().retrieve(self.packet, self.snap)
        self.assertEqual(report.stats["contracts"].status, "done")
        self.assertEqual(schemas.validate_report(report.to_dict()), [])
        self.assertNotIn("contracts", " ".join(report.limitations))


class BoolDefaultsTests(unittest.TestCase):
    def test_fallback_operators(self):
        self.assertEqual(
            contracts_mod._bool_defaults("  return { urgent: opts.urgent ?? false };"),
            [("urgent", "false")])
        self.assertEqual(
            contracts_mod._bool_defaults("  const x = flag || true;"),
            [("flag", "true")])

    def test_object_literal(self):
        self.assertEqual(
            contracts_mod._bool_defaults("  requestReschedule: true,"),
            [("requestReschedule", "true")])
        self.assertEqual(
            contracts_mod._bool_defaults("  { requestReschedule: false }"),
            [("requestReschedule", "false")])

    def test_ternary_and_types_not_matched(self):
        # Ternary `cond ? a : true` must not read as a default for `a`.
        self.assertEqual(
            contracts_mod._bool_defaults("  const v = cond ? a : true;"), [])
        # Type annotation, non-literal default, short names.
        self.assertEqual(
            contracts_mod._bool_defaults("  retry?: boolean;"), [])
        self.assertEqual(
            contracts_mod._bool_defaults("  const retry = opts.retry ?? DEFAULT_RETRY;"), [])
        self.assertEqual(
            contracts_mod._bool_defaults("  const x = on ?? true;"), [])


class RgFallbackTests(unittest.TestCase):
    def _packet_with_default(self):
        hunk = Hunk(header="@@ -0,0 +1,3 @@", pages=[1], old_start=0, old_count=0,
                    new_start=1, new_count=3, lines=[
                        DiffLine(kind="add", old_no=None, new_no=1,
                                 text="export function buildPayload(dto: BookingDto) {"),
                        DiffLine(kind="add", old_no=None, new_no=2,
                                 text="  return { requestReschedule: dto.requestReschedule ?? true };"),
                        DiffLine(kind="add", old_no=None, new_no=3, text="}"),
                    ])
        f = FileChange(base_path=None, head_path="src/payload.ts",
                       change_type="added", pages=[1], hunks=[hunk])
        return DiffPacket(sha256="x", characters=0, bytes=0, page_count=1,
                          pages=[{}], files=[f])

    def test_rg_missing_skips_repo_search_but_keeps_module_honest(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = ModuleContext(snapshot_dir=tmp, diff=self._packet_with_default(),
                                shared={}, rules=[], config={"origin_dir": tmp}, log=[])
            real_resolve = contracts_mod.resolve_tool
            contracts_mod.resolve_tool = lambda *a, **k: None
            try:
                items, details = contracts_mod._detect_conflicting_defaults(ctx, ctx.diff.files)
            finally:
                contracts_mod.resolve_tool = real_resolve
            # No conflict inside the diff itself, so no items; the skip is recorded.
            self.assertEqual(items, [])
            self.assertIn("rg", details)
            self.assertIn("unavailable", details["rg"])


if __name__ == "__main__":
    unittest.main()
