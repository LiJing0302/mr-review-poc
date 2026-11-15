"""Tests for judge hardening (item 3) and category scoring (item 4).

- parse_judge_answer: v2 first-line token parsing (no model calls).
- group_duplicate_verdicts: real cal-2/cal-3 risk reasons + refs.
- score_from_pairs: duplicate groups, FP attribution, per-category split.
- candidate_pairs: location pairing + semantic pairing (cal-5 omission
  bug, cal-7 no-location GT). No network, no API key.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmark" / "qodo"))

import judge_pilot
from review4.diffparse import DiffPacket, FileChange, Hunk
from review4.eval import group_duplicate_verdicts


def _v(vid, reason, refs):
    return {"id": vid, "verdict": "risk", "reason": reason,
            "report_item_refs": list(refs),
            "hunk_ref": {"file": "f.ts", "hunk": 1, "header": "@@ -1 +1 @@"}}


# Real cal-2 risk reasons/refs (runs/cal-2/review.json): all four are the
# same accepted-flag bug; V-006 cites only test-file items.
CAL2_RISKS = [
    _v("V-002", "新增重定向依赖的 hasPendingInviteByUserId 实际查询 accepted: true。"
                "因此仅有待处理邀请的用户不会按注释预期被重定向，而已有已接受成员资格的用户可能被错误重定向。",
       ["R-002", "R-022"]),
    _v("V-005", "原查询查找 accepted: false，新仓储方法却查找 accepted: true；"
                "在 onboarding-v3 关闭时，仅有待处理邀请的用户不再进入个人设置，"
                "已有已接受成员资格的用户则会进入。条件同时由与改为或，使功能标志开启时"
                "无邀请用户也进入该路径，是否符合预期没有描述。",
       ["R-004", "R-006", "R-007", "R-022"]),
    _v("V-006", "新增测试要求待处理成员资格返回 true、已接受成员资格返回 false，"
                "但新增仓储方法查询 accepted: true，导致这两个测试的断言与实现相反，测试运行会失败。",
       ["R-008", "R-012", "R-014", "R-015"]),
    _v("V-009", "名为 hasPendingInviteByUserId 的新方法使用 accepted: true，"
                "与待处理邀请的 accepted: false 相反，导致调用方得到颠倒的邀请判断。",
       ["R-020", "R-022"]),
]

# Real cal-3 risk reasons/refs (runs/cal-3/review.json): 8 risks, 4 bugs.
CAL3_RISKS = [
    _v("V-010", "新增的引用仓储模块导入了不存在的 @calcom/lib/server/repository/bookingReference；"
                "定点读取该路径失败，阻断此取消服务模块的解析和构建。",
       ["R-013", "R-015"]),
    _v("V-012", "模块从 @calcom/lib/server/repository/bookingReference 导入仓储，"
                "但定点读取该路径失败，目录搜索也未发现对应实现；"
                "实际新增方法位于 features 的仓储类，模块无法解析。",
       ["R-015", "R-006"]),
    _v("V-019", "定点核对显示 findByIdOrThrow 经 findById 使用不含 locale 的 userSelect；"
                "随后取消流程读取 organizer.locale，因此会产生类型错误，"
                "并在运行时退回英文，丢失组织者语言设置。",
       ["R-027", "R-059"]),
    _v("V-024", "定点核对确认批量更新在 allRemainingBookings 场景从当前时间开始，"
                "而后续查询改从所选预约开始：所选预约在未来时会遗漏已取消的较早实例，"
                "在过去时会把未更新的过去实例加入取消审计和后续处理。",
       ["R-025", "R-043"]),
    _v("V-032", "类声明实现 IBookingRepository，但该接口要求 updateMany 返回含 count 的对象，"
                "而新增实现没有返回值；TypeScript 类型检查会失败。",
       ["R-040", "R-064", "R-046"]),
    _v("V-033", "updateMany 丢弃 Prisma 的批量更新结果并返回 void，"
                "与类声明实现的接口要求 Promise<{count:number}> 不兼容，导致类型检查失败。",
       ["R-046", "R-064"]),
    _v("V-042", "定点核对确认多个用户查询共用该选择对象，findByIdOrThrow 也通过 findById 使用它；"
                "移除 locale 使取消流程无法读取组织者语言，并可能影响其他依赖该字段的调用方。",
       ["R-059", "R-027"]),
    _v("V-044", "接口要求 updateMany 返回批量更新数量，而声明实现它的 "
                "BookingRepository.updateMany 返回 void，造成类型不兼容并阻断类型检查。",
       ["R-064", "R-046", "R-040"]),
]


class ParseJudgeAnswerTests(unittest.TestCase):
    def test_plain_yes_no(self):
        self.assertEqual(judge_pilot.parse_judge_answer("YES\nBecause."),
                         ("YES", "Because."))
        self.assertEqual(judge_pilot.parse_judge_answer("NO\nDifferent problem."),
                         ("NO", "Different problem."))

    def test_yes_with_trailing_text(self):
        # v1 lost cal-2 V-005 and cal-3 V-024 exactly like this.
        verdict, why = judge_pilot.parse_judge_answer("YES 肯定是同一个问题")
        self.assertEqual(verdict, "YES")
        self.assertIn("肯定", why)

    def test_yes_with_chinese_period(self):
        verdict, _ = judge_pilot.parse_judge_answer("YES。理由如下")
        self.assertEqual(verdict, "YES")

    def test_no_with_trailing_text(self):
        verdict, why = judge_pilot.parse_judge_answer("NO because it is a different bug")
        self.assertEqual(verdict, "NO")
        self.assertIn("different bug", why)

    def test_case_and_space_insensitive(self):
        self.assertEqual(judge_pilot.parse_judge_answer("  yes  ")[0], "YES")
        self.assertEqual(judge_pilot.parse_judge_answer("no")[0], "NO")

    def test_unparseable(self):
        self.assertEqual(judge_pilot.parse_judge_answer("Maybe, hard to say")[0],
                         "unparseable")
        self.assertEqual(judge_pilot.parse_judge_answer("YESNO")[0], "unparseable")
        self.assertEqual(judge_pilot.parse_judge_answer("")[0], "unparseable")
        self.assertEqual(judge_pilot.parse_judge_answer(None)[0], "unparseable")


class GroupDuplicateVerdictsTests(unittest.TestCase):
    def test_cal2_groups(self):
        groups = group_duplicate_verdicts(CAL2_RISKS)
        # V-002/V-005/V-009 share R-022; V-006 cites only test-file items.
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["member_ids"], ["V-002", "V-005", "V-009"])
        self.assertEqual(groups[0]["duplicate_ids"], ["V-005", "V-009"])

    def test_cal3_groups(self):
        groups = group_duplicate_verdicts(CAL3_RISKS)
        members = sorted(tuple(g["member_ids"]) for g in groups)
        self.assertEqual(members, [
            ("V-010", "V-012"),
            ("V-019", "V-042"),
            ("V-032", "V-033", "V-044"),
        ])

    def test_no_duplicates(self):
        risks = [_v("V-001", "alpha bug in foo", ["R-001"]),
                 _v("V-002", "beta bug in bar", ["R-002"])]
        self.assertEqual(group_duplicate_verdicts(risks), [])

    def test_text_only_fallback(self):
        # Same wording, no shared refs: high ratio groups them.
        risks = [_v("V-001", "updateMany drops the Prisma result and returns void", ["R-001"]),
                 _v("V-002", "updateMany drops the Prisma result and returns void!", ["R-099"])]
        groups = group_duplicate_verdicts(risks)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["member_ids"], ["V-001", "V-002"])


class ScoreFromPairsTests(unittest.TestCase):
    def test_duplicate_group_counts_once(self):
        issues = [{"title": "logic bug"}, {"title": "style nit"}, {"title": "other logic"}]
        cats = {0: "logic", 1: "style", 2: "logic"}
        risk = [
            _v("V-001", "logic bug here", ["R-001"]),
            _v("V-002", "logic bug here again", ["R-001"]),
            _v("V-003", "style nit here", ["R-002"]),
            _v("V-004", "unmatched thing", ["R-003"]),
        ]
        pairs = [
            {"verdict_id": "V-001", "issue_idx": 0, "judgement": "YES"},
            {"verdict_id": "V-002", "issue_idx": 0, "judgement": "YES"},
            {"verdict_id": "V-003", "issue_idx": 1, "judgement": "NO"},
        ]
        res = judge_pilot.score_from_pairs(risk, issues, pairs, cats)
        self.assertEqual(res["tp"], 1)
        self.assertEqual(res["fn"], 2)
        self.assertEqual(res["duplicate_count"], 1)
        self.assertEqual(res["duplicate_of"], {"V-002": "V-001"})
        # V-003 group -> 1 FP in style; V-004 -> unmatched.
        self.assertEqual(res["fp"], 2)
        self.assertEqual(res["unmatched_fp"], 1)
        self.assertEqual(res["by_category"]["logic"]["tp"], 1)
        self.assertEqual(res["by_category"]["logic"]["fn"], 1)
        self.assertEqual(res["by_category"]["style"]["fp"], 1)
        self.assertEqual(res["by_category"]["style"]["fn"], 1)

    def test_group_tp_via_duplicate_member(self):
        # The TP may come from a duplicate member, not the representative
        # (cal-2: TP comes from V-009, representative is V-002).
        issues = [{"title": "logic bug"}]
        cats = {0: "logic"}
        risk = [
            _v("V-001", "logic bug here", ["R-001"]),
            _v("V-002", "logic bug here again", ["R-001"]),
        ]
        pairs = [
            {"verdict_id": "V-001", "issue_idx": 0, "judgement": "NO"},
            {"verdict_id": "V-002", "issue_idx": 0, "judgement": "YES"},
        ]
        res = judge_pilot.score_from_pairs(risk, issues, pairs, cats)
        self.assertEqual(res["tp"], 1)
        self.assertEqual(res["fp"], 0)
        self.assertEqual(res["duplicate_count"], 1)

    def test_load_categories(self):
        cats = judge_pilot.load_categories()
        self.assertEqual(cats["cal-3"][1], "logic")
        self.assertEqual(cats["cal-3"][0], "style")
        self.assertEqual(cats["cal-4"][0], "undecided")
        self.assertEqual(cats["cal-5"][0], "undecided")


# Real cal-5 risk reasons (runs/cal-5/review.json) + GT texts (gt.json).
# GT #1 is an omission bug: anchored on lines 451-460 where bookingUrl
# was never assigned, while the risks land on hunks 177 / 946 / 1427.
CAL5_FILE = "companion/app/(tabs)/(event-types)/event-type-detail.tsx"
CAL5_RISKS = [
    _v("V-005", "新增 bookingUrl 初始为空，但本次变更没有赋值调用；"
                "定点读取确认状态初始化为空。因此详情页预览和复制会始终走 URL 不可用分支。",
       ["R-001"]),
    _v("V-006", "预览和复制改为依赖未赋值的 bookingUrl，"
                "原先可构造的链接现在无法使用。", ["R-002"]),
    _v("V-008", "传入 BasicsTab 的 bookingUrl 始终为空，"
                "导致该页新增的实际域名解析无法生效，继续显示回退地址。", ["R-003"]),
]
CAL5_ISSUES = [
    {"title": "Missing bookingUrl initialization breaks Preview and Copy Link functionality",
     "rule_name": "logic", "file_path": CAL5_FILE, "start_line": 451, "end_line": 460,
     "description": "The bookingUrl state variable is initialized but never "
                    "populated from the fetched eventType data in "
                    "applyEventTypeData(). The original code used setBookingUrl "
                    "to populate this state, but the current version omits this "
                    "call, causing handlePreview() and handleCopyLink() to always "
                    "fail with 'Booking URL not available' error.",
     "problematic_code_snippet": "const [bookingUrl, setBookingUrl] = useState('');"},
    {"title": "URL prefix handling breaks when protocol is included",
     "rule_name": "logic", "file_path": "BasicsTab.tsx", "start_line": 257,
     "end_line": 276,
     "description": "When the bookingUrl contains a protocol prefix the "
                    "hostname parsing drops it.",
     "problematic_code_snippet": "new URL(bookingUrl).hostname"},
    {"title": "Extension copy link still uses fallback address",
     "rule_name": "logic", "file_path": "content.ts", "start_line": 1122,
     "end_line": 1130,
     "description": "The extension copy link keeps using the fallback address.",
     "problematic_code_snippet": "copy(fallbackUrl)"},
]

# Real cal-7 V-013 reason + GT #3 (file_path null in gt.json).
CAL7_FILE = "SelectedCalendarRepository.ts"
CAL7_RISK = _v("V-013", "类重命名后不再导出 SelectedCalendarRepository；"
                        "定点读取确认仓库测试仍从该模块按旧名称导入，"
                        "导致测试模块导入失败或类型检查报错。", ["R-001"])
CAL7_ISSUE_NOFILE = {
    "title": "Incomplete class rename breaks all imports and causes runtime failures",
    "rule_name": "logic", "file_path": None, "start_line": 0, "end_line": 0,
    "description": "The class was renamed from SelectedCalendarRepository to "
                   "PrismaSelectedCalendarRepository without providing a "
                   "backward-compatible export alias. This breaks all existing "
                   "code that imports this class.",
    "problematic_code_snippet": "export class PrismaSelectedCalendarRepository {"}


def _packet(entries):
    """Hand-built DiffPacket: entries = [(file, [(new_start, new_count), ...])]."""
    files = []
    for path, hunks in entries:
        hs = [Hunk(header=f"@@ -{ns},1 +{ns},{nc} @@", pages=[1], old_start=ns,
                   old_count=1, new_start=ns, new_count=nc, lines=[])
              for ns, nc in hunks]
        files.append(FileChange(base_path=path, head_path=path,
                                change_type="modified", pages=[1], hunks=hs))
    return DiffPacket(sha256="x", characters=0, bytes=0, page_count=1,
                      pages=[{}], files=files)


def _risk(vid, reason, file, hunk):
    return {"id": vid, "verdict": "risk", "reason": reason,
            "report_item_refs": [],
            "hunk_ref": {"file": file, "hunk": hunk, "header": "@@ -1 +1 @@"}}


class CandidatePairsTests(unittest.TestCase):
    def test_cal5_omission_bug_pairs_semantically(self):
        packet = _packet([(CAL5_FILE, [(177, 7), (946, 19), (1427, 7)])])
        review = {"verdicts": [
            _risk("V-005", CAL5_RISKS[0]["reason"], CAL5_FILE, 1),
            _risk("V-006", CAL5_RISKS[1]["reason"], CAL5_FILE, 2),
            _risk("V-008", CAL5_RISKS[2]["reason"], CAL5_FILE, 3),
        ]}
        pairs = judge_pilot.candidate_pairs(review, packet, CAL5_ISSUES)
        got = {(v["id"], idx, href["match"]) for v, idx, href in pairs}
        # All three risks describe the bookingUrl omission (GT #1);
        # none overlaps its lines 451-460, so all three are semantic.
        self.assertEqual(got, {("V-005", 0, "semantic"),
                               ("V-006", 0, "semantic"),
                               ("V-008", 0, "semantic")})

    def test_semantic_pairing_does_not_cross_files(self):
        packet = _packet([(CAL5_FILE, [(177, 7)])])
        review = {"verdicts": [_risk("V-005", CAL5_RISKS[0]["reason"], CAL5_FILE, 1)]}
        pairs = judge_pilot.candidate_pairs(review, packet, CAL5_ISSUES)
        # GT #2 also mentions bookingUrl, but it lives in BasicsTab.tsx.
        self.assertEqual([(v["id"], idx) for v, idx, _ in pairs], [("V-005", 0)])

    def test_cal7_nofile_gt_pairs_semantically(self):
        packet = _packet([(CAL7_FILE, [(2, 7)])])
        review = {"verdicts": [
            _risk("V-013", CAL7_RISK["reason"], CAL7_FILE, 1),
            _risk("V-099", "某个无关的缓存问题导致列表偶尔为空。", CAL7_FILE, 1),
        ]}
        pairs = judge_pilot.candidate_pairs(review, packet, [CAL7_ISSUE_NOFILE])
        got = {(v["id"], idx, href["match"]) for v, idx, href in pairs}
        self.assertEqual(got, {("V-013", 0, "semantic")})

    def test_location_pairing_still_works(self):
        packet = _packet([("src/a.ts", [(10, 11)])])
        review = {"verdicts": [_risk("V-001", "off-by-one in the loop bound",
                                      "src/a.ts", 1)]}
        issues = [{"title": "off-by-one", "file_path": "src/a.ts",
                   "start_line": 15, "end_line": 18,
                   "description": "loop bound is off by one",
                   "problematic_code_snippet": "for (let i = 0; i <= n; i++)"}]
        pairs = judge_pilot.candidate_pairs(review, packet, issues)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][2]["match"], "location")

    def test_shared_distinctive_needs_code_identifier(self):
        # Same file, same generic words, no shared code identifier: no pair.
        packet = _packet([("src/a.ts", [(10, 11)])])
        review = {"verdicts": [_risk("V-001", "这里的列表排序有问题",
                                      "src/a.ts", 1)]}
        issues = [{"title": "sorting problem", "file_path": "src/a.ts",
                   "start_line": 100, "end_line": 110,
                   "description": "the list order is wrong",
                   "problematic_code_snippet": "items.sort()"}]
        self.assertEqual(judge_pilot.candidate_pairs(review, packet, issues), [])


DRY_RUN_DIFF = """diff --git a/src/a.ts b/src/a.ts
--- a/src/a.ts
+++ b/src/a.ts
@@ -10,6 +10,7 @@
 ctx1
 ctx2
 ctx3
+  const x = 1;
 ctx4
 ctx5
 ctx6
"""


class DryRunDoesNotWriteTests(unittest.TestCase):
    """--dry-run lists candidate pairs only and must not touch judge.json
    (before 2026-11-14 main() overwrote it with an unscored result)."""

    def test_dry_run_writes_no_judge_json(self):
        import io
        import json
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            qodo = Path(tmp)
            work = qodo / "runs" / "cal-1"
            work.mkdir(parents=True)
            (work / "review.json").write_text(json.dumps({
                "verdicts": [_risk("V-001", "off-by-one in the loop bound",
                                   "src/a.ts", 1)]}), encoding="utf-8")
            (work / "report.json").write_text(json.dumps({"items": []}),
                                              encoding="utf-8")
            (work / "gt.json").write_text(json.dumps([{
                "title": "off-by-one", "file_path": "src/a.ts",
                "start_line": 12, "end_line": 13,
                "description": "loop bound is off by one",
                "rule_name": "logic",
                "problematic_code_snippet": "for (let i = 0; i <= n; i++)"}]),
                encoding="utf-8")
            (work / "pr.diff").write_text(DRY_RUN_DIFF, encoding="utf-8")
            old_qodo = judge_pilot.QODO
            judge_pilot.QODO = qodo
            self.addCleanup(setattr, judge_pilot, "QODO", old_qodo)
            buf = io.StringIO()
            with mock.patch.object(sys, "argv",
                                  ["judge_pilot.py", "--dry-run", "--pr", "1"]), \
                 mock.patch.object(sys, "stdout", buf):
                judge_pilot.main()
            # No judge.json written, and the pair was still listed.
            self.assertFalse((work / "judge.json").exists())
            self.assertIn("candidate_pairs=1", buf.getvalue())
            self.assertIn("[location]", buf.getvalue())


class RunsDirTests(unittest.TestCase):
    """--runs-dir / --pilot-results (2026-11-14): the dashboard passes
    one runs dir + totals file per model; a model's judge run must read
    and write only inside its own directory."""

    def _make_qodo(self, tmp, key=None):
        import json
        import tempfile

        qodo = Path(tmp)
        runs = qodo / "runs" / key if key else qodo / "runs"
        work = runs / "cal-1"
        work.mkdir(parents=True)
        (work / "review.json").write_text(json.dumps({
            "verdicts": [_risk("V-001", "off-by-one in the loop bound",
                               "src/a.ts", 1)]}), encoding="utf-8")
        (work / "report.json").write_text(json.dumps({"items": []}),
                                          encoding="utf-8")
        (work / "gt.json").write_text(json.dumps([{
            "title": "off-by-one", "file_path": "src/a.ts",
            "start_line": 12, "end_line": 13,
            "description": "loop bound is off by one",
            "rule_name": "logic",
            "problematic_code_snippet": "for (let i = 0; i <= n; i++)"}]),
            encoding="utf-8")
        (work / "pr.diff").write_text(DRY_RUN_DIFF, encoding="utf-8")
        return qodo, work

    def test_judge_pr_reads_model_runs_dir(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            key = "dashscope__qwen3-8-flash"
            qodo, work = self._make_qodo(tmp, key)
            old_qodo = judge_pilot.QODO
            judge_pilot.QODO = qodo
            try:
                res = judge_pilot.judge_pr(
                    1, dry_run=True, runs_dir=qodo / "runs" / key)
            finally:
                judge_pilot.QODO = old_qodo
            self.assertEqual(res["candidate_pairs"], 1)

    def test_main_writes_model_pilot_results(self):
        import io
        import json
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            key = "dashscope__qwen3-8-flash"
            qodo, work = self._make_qodo(tmp, key)
            pilot_path = qodo / f"pilot_results_{key}.json"
            old_qodo = judge_pilot.QODO
            judge_pilot.QODO = qodo
            try:
                class FakeAdapter:
                    def call(self, messages, timeout=None):
                        return ("YES\nsame bug", [], {})

                with mock.patch.object(
                        sys, "argv",
                        ["judge_pilot.py", "--pr", "1",
                         "--provider", "dashscope", "--model", "qwen3.8-flash",
                         "--runs-dir", str(qodo / "runs" / key),
                         "--pilot-results", str(pilot_path)]), \
                     mock.patch(
                        "review4.model_adapter.ModelAdapter.from_config",
                        return_value=FakeAdapter()):
                    judge_pilot.main()
            finally:
                judge_pilot.QODO = old_qodo
            judge = json.loads((work / "judge.json").read_text())
            self.assertEqual(judge["tp"], 1)
            totals = json.loads(pilot_path.read_text())
            self.assertEqual(totals["total"]["tp"], 1)
            self.assertEqual(totals["model"], "qwen3.8-flash")
            # Nothing leaked into the legacy layout.
            self.assertFalse((qodo / "runs" / "cal-1").exists())
            self.assertFalse((qodo / "pilot_results.json").exists())


class TestJudgeErrorsNotScored(unittest.TestCase):
    def test_error_only_pair_is_unscored_not_fp(self):
        risk = [_v("V-001", "something risky here", ["R-001"])]
        issues = [{"title": "real bug"}]
        pairs = [{"verdict_id": "V-001", "issue_idx": 0,
                  "judgement": "judge_error"}]
        res = judge_pilot.score_from_pairs(risk, issues, pairs, {0: "logic"})
        self.assertEqual(res["tp"], 0)
        self.assertEqual(res["fp"], 0)
        self.assertEqual(res["fn"], 0)
        self.assertEqual(res["judge_errors"], 1)
        self.assertEqual(res["unscored_issues"], 1)
        self.assertEqual(res["unscored_verdicts"], 1)

    def test_no_pair_plus_error_pair_still_fp(self):
        risk = [_v("V-001", "something risky here", ["R-001"])]
        issues = [{"title": "real bug"}]
        pairs = [{"verdict_id": "V-001", "issue_idx": 0, "judgement": "NO"},
                 {"verdict_id": "V-001", "issue_idx": 0,
                  "judgement": "unparseable"}]
        res = judge_pilot.score_from_pairs(risk, issues, pairs, {0: "logic"})
        self.assertEqual(res["fp"], 1)
        self.assertEqual(res["fn"], 1)
        self.assertEqual(res["judge_errors"], 1)
        self.assertEqual(res["unscored_issues"], 0)
        self.assertEqual(res["unscored_verdicts"], 0)


if __name__ == "__main__":
    unittest.main()
