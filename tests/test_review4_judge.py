"""Tests for judge hardening (item 3) and category scoring (item 4).

- parse_judge_answer: v2 first-line token parsing (no model calls).
- group_duplicate_verdicts: real cal-2/cal-3 risk reasons + refs.
- score_from_pairs: duplicate groups, FP attribution, per-category split.
No network, no API key.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmark" / "qodo"))

import judge_pilot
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


if __name__ == "__main__":
    unittest.main()
