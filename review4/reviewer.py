"""Reviewer: single model session that judges diff + report (stdlib only).

The reviewer never touches the repository. Evidence is attached to
each hunk up front (see hunk_evidence): the first message carries the
diff plus, per hunk, the report items about that hunk — the model
does not flip report pages. Its only tool is:
  - spot_check: a bounded, anchored read/rg, executed by the injected
    callback (the runner runs it with path checks; the reviewer only asks).

Hard constraints (enforced here, not in the prompt):
  - at most max_spot_checks spot checks per MR (default 10);
  - every spot check must anchor to an unknown-list item id (U-xxx), a
    diff hunk (hunk:<file>:<n>), or a visible report item (R-xxx);
  - the only budget is time (max_seconds, default 600): there is no
    request-count cap (max_requests=None by default; an explicit cap
    still works for tests and callers that pass one). Exploration
    stops final_reserve_seconds (default 60) before the deadline so
    the final, tool-free submission call always gets a chance; only
    when the whole time budget is gone do unjudged hunks become
    undetermined (missing="reviewer budget").
  - before every model call the input is estimated (chars/3) and
    refused when estimate + output reserve exceeds the model's
    context window, so a request that is certain to overflow never
    spends tokens; the post-request usage is the billed truth.
  - undetermined verdicts carry undetermined_kind: model (the model
    judged it unjudgeable), not_executed (the run never reached it),
    or failed (the run tried and broke). Gap-filled verdicts are
    never silently the same as model-judged ones.

Structured output (response_format) is used only on the final, tool-free
call: it is never sent together with tools (some gateways reject the
combination, and the old pipeline already separates the two).
"""
from __future__ import annotations

import json
import time

from . import diffparse, schemas
from .batches import batch_diff
from .hunk_evidence import (build_hunk_evidence, evidence_item_ids,
                            slice_evidence)
from .model_adapter import ModelAdapterError, estimate_tokens

VERDICTS = ("risk", "not_risk", "undetermined")
# Deletion-only hunks (no added lines) may only carry risk verdicts for
# these deletion-triggered categories; the model must tag the reason
# with one of these prefixes, anything else is downgraded to
# undetermined (2026-11-23 user decision: prompt checklist + program
# category check, option C).
DELETION_RISK_TAGS = ("[删除风险-守卫]", "[删除风险-初始化]", "[删除风险-清理]",
                      "[删除风险-错误处理]", "[删除风险-副作用]", "[删除风险-布局]")

CARRYOVER_OUTCOMES = ("still_present", "fixed", "false_positive")
# 上一轮结论复核：每轮最多带入的条数（risk 优先）。
CARRYOVER_MAX_ITEMS = 20


def _norm_issue(text):
    """Normalize an issue label so the same problem matches across pushes."""
    return " ".join(str(text or "").split()).lower()


def _carryover_key(file, issue):
    return (file or "", _norm_issue(issue))


def _deletion_only_hunks(packet):
    """(file, hunk) keys whose hunk has removed lines but no added lines."""
    keys = set()
    for f in packet.files:
        for i, h in enumerate(f.hunks, start=1):
            if h.removed_lines() and not h.added_lines():
                keys.add((f.path, i))
    return keys


def _no_hunk_files(packet):
    """Files present in the diff with no hunks (binary assets etc).

    git emits no hunks for binary files, so the model sees the file
    header in the diff text and may list it in clean as file#1; that
    is not an error, just a file with nothing to judge.
    """
    return {f.path for f in packet.files if not f.hunks}
SCOPES = ("introduced", "triggered", "expanded", "preexisting_unaffected", "out_of_scope")

DEFAULT_MAX_SPOT_CHECKS = 10
DEFAULT_TIMEOUT = 120
DEFAULT_MAX_SECONDS = 600
# Seconds kept back from the time budget for the final, tool-free
# submission call: exploration stops at max_seconds - reserve, so a
# model that keeps calling tools still gets one chance to hand in verdicts.
FINAL_RESERVE_SECONDS = 60
# Hunks per final-submission chunk. One verdict is ~300 chars of JSON;
# asking for 124 at once (~35k output tokens) cannot finish inside the
# 120s request timeout (MallApp !5377, twice). Large passes submit in
# chunks of this many hunks, halving a chunk when its call fails.
DEFAULT_FINAL_CHUNK_SIZE = 10
MAX_TOOL_RESULT_CHARS = 12000
# Cap for one recorded final-submission raw output. Final verdict JSON
# is normally a few thousand chars per chunk; the cap only guards
# against a runaway reply bloating the run artifacts.
MAX_RAW_OUTPUT_CHARS = 200_000

# suoxie (2026-11-13 probe) validates this schema in strict shape: EVERY
# object must carry "additionalProperties": false AND "required" listing
# EVERY property — the nested hunk_ref object missed both and the whole
# schema was rejected with HTTP 400 invalid_json_schema (cal-5: 66 hunks
# undetermined). Union types like ["integer", "null"] are fine.
VERDICT_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "hunk_ref": {
                        "type": "object",
                        "properties": {
                            "file": {"type": "string"},
                            "hunk": {"type": "integer"},
                            "header": {"type": "string"},
                            "page": {"type": ["integer", "null"]},
                        },
                        "required": ["file", "hunk", "header", "page"],
                        "additionalProperties": False,
                    },
                    "report_item_refs": {"type": "array", "items": {"type": "string"}},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "scope": {"type": "string", "enum": list(SCOPES)},
                    "reason": {"type": "string"},
                    "issue": {"type": "string"},
                    "missing": {"type": ["string", "null"]},
                },
                "required": ["id", "hunk_ref", "report_item_refs", "verdict",
                             "scope", "reason", "issue", "missing"],
                "additionalProperties": False,
            },
        },
        # Hunks the model judges clean are listed here as "file#n"
        # instead of one not_risk verdict each; the reviewer expands
        # them back into not_risk verdicts. Always present (possibly
        # empty) so the strict schema shape holds.
        "clean": {"type": "array", "items": {"type": "string"}},
        # Recheck outcomes for the previous round's conclusions
        # (still_present / fixed / false_positive), one entry per
        # carried item. Always present (possibly empty).
        "carryover": {"type": "array",
                      "items": {"type": "object",
                                "properties": {
                                    "file": {"type": "string"},
                                    "issue": {"type": "string"},
                                    "outcome": {"type": "string",
                                                "enum": list(CARRYOVER_OUTCOMES)},
                                    "note": {"type": "string"},
                                },
                                "required": ["file", "issue", "outcome", "note"],
                                "additionalProperties": False}},
    },
    "required": ["verdicts", "clean", "carryover"],
    "additionalProperties": False,
}

TOOLS = [
    {"type": "function",
     "function": {
         "name": "spot_check",
         "description": "定点核对：读文件、rg 搜索文件内容，或 exists 查文件是否存在。必须锚定一个未知清单条目 id（如 U-001）、一个 hunk（如 hunk:src/chat.ts:1）或一个本轮可见的报告条目（如 R-001，核对该条目指向的代码位置）。每 MR 最多 N 次（见系统提示）。不许调图、不许调搜索做收集。",
         "parameters": {"type": "object",
                        "properties": {
                            "anchor": {"type": "string",
                                      "description": "未知清单条目 id（如 U-001）、hunk 锚点（如 hunk:src/chat.ts:1）或报告条目 id（如 R-001）"},
                            "kind": {"type": "string", "enum": ["read", "rg", "exists"],
                                    "description": "read=读文件，rg=搜索文件内容，exists=查文件是否存在（图片等资源存在性用这个）"},
                            "path": {"type": "string",
                                    "description": "仓库内相对路径（read/exists 必填，read 锚 R-xxx 时可省、默认读该条目文件；rg 可选，缺省为全仓，锚 R-xxx 时缺省只搜该条目文件）"},
                            "pattern": {"type": "string",
                                       "description": "rg 的搜索模式（kind=rg 时必填）"},
                            "start_line": {"type": "integer",
                                         "description": "read 的起始行（1-based，可选）"},
                            "end_line": {"type": "integer",
                                       "description": "read 的结束行（可选）"},
                        },
                        "required": ["anchor", "kind"], "additionalProperties": False}}},
]

_SYSTEM_PROMPT = """你是 MR 代码评审员。你评审的是一个 GitLab 合并请求（MR）的本次变更，只做判断，不做收集。

# 你的任务
输入是本次变更的 diff、一份程序算好的影响报告（事实清单，已按 hunk 附在 diff 后面）、MR 描述、仓库规则。逐 hunk、逐项判断：本次变更是否引入、触发或扩大了真实的逻辑与技术风险。只输出判断，不做调查。

# 重点判这三类
1. 意图：这段逻辑是不是作者想要的行为（静态只能给出事实，判不判是缺陷要看意图）。
2. 时序与竞态：stale 闭包、effect 顺序、重复刷新、竞态。
3. 跨文件交互的语义：A 改动和 B 行为拼在一起是不是会坏。
这三类是重点举例，不是白名单：三类之外的真实风险也要报。调用链、数据流枚举，都是报告里的事实，你只引用，不重新算。

# 纯删除 hunk 的判定范围
只有删除行、没有新增行的 hunk（纯删除 hunk），只判以下「删除引发」的风险，其余一律判无风险（列进 clean）：
1. 守卫/校验被删：条件判断、权限校验、空值校验被删，后续代码失去保护。
2. 初始化/默认行为被删：默认值、默认选中、初始状态设置被删且没有替代逻辑。
3. 清理逻辑被删：removeEventListener、clearTimeout、unsubscribe、资源释放被删，可能泄漏或残留。
4. 错误处理被删：try/catch、fallback、重试被删，异常失去兜底。
5. 副作用被删：埋点、状态同步、通知被删，可能造成数据不一致。
6. 布局结构被删：决定内容位置、尺寸、是否可见的布局属性被删（宽高、对齐方式、flex 方向、overflow 等），可能导致内容错位、塌陷或不可见。颜色、字号、间距、圆角等纯视觉样式被删不属于此类，进 clean。
删除的风险如果有承接它的新代码 hunk（同一逻辑在别处重写或搬移），把结论报在新代码 hunk 上，不要在删除 hunk 上重复报；只有找不到承接的新代码时，才报在删除 hunk 上。报在删除 hunk 上时，reason 必须以类别标签开头，六选一：[删除风险-守卫]、[删除风险-初始化]、[删除风险-清理]、[删除风险-错误处理]、[删除风险-副作用]、[删除风险-布局]；没标或标错会被程序降级为待确认。有新增行的 hunk 不受此限制，按正常范围判。

# 上一轮结论复核
用户消息里如有「上一轮结论」一节，那是同一 MR 上一轮评审留下的 risk 与待确认，每条只给文件、问题、结论依据和旧评审快照，不给旧行号（行号会随推送变化）。对每条必须在新 diff 或新快照上核对（可走 spot_check）：还在，就按新 hunk 位置重新报 risk，并在交卷的 carryover 里记 still_present；已修好记 fixed；核对后发现上一轮判错了记 false_positive；没把握的不要猜，记到 carryover 的 note 里、也不要重报。上一轮结论不是证据：重报的问题必须有本轮的新证据（新报告条目引用或 spot_check 核对），凭记忆照抄会被程序丢弃。没有上一轮结论时本节为空，不用管。

# verdict 定义
- risk：本次变更引入/触发/扩大的真实风险。
- not_risk：不是风险（行为符合意图、无实际影响、或已有防护）。
- undetermined：判不了。必须写 missing：缺什么事实才能判。

# scope 定义
- introduced：本次变更引入的问题。
- triggered：本次变更触发了既存问题（以前不跑这条路，现在跑了）。
- expanded：本次变更扩大了既存问题的影响面。
- preexisting_unaffected：既存问题，本次变更不受影响。
- out_of_scope：与本次变更无关。
规则：verdict=risk 时 scope 只能是 introduced/triggered/expanded；out_of_scope 或 preexisting_unaffected 不能是 risk。

# 证据规则（硬性）
- 每条判断必须引用报告条目编号（R-xxx）和 diff hunk（文件 + hunk 编号）。证据已按 hunk 附在 # 证据（按 hunk）里，直接引用。没有证据条目的 hunk 也要判：直接凭 diff 本身判，没有可引用的条目时 report_item_refs 写空数组，不要因此漏判。判 risk 时要么引用证据条目，要么在 reason 里明说凭 diff 本身判断；不要为了凑引用随便填无关条目。
- 只引用报告里有的条目编号；不许引用报告里没有的东西；不许凭空编造文件、行号、调用关系。
- 报告条目 confidence=heuristic 的是启发式事实，引用它判 risk 要谨慎；判不了就写 undetermined + missing。
- 未知清单（U-xxx）里的是程序算不出来的东西：不要假装它不存在；判断每个未知重不重要，重要的写进 verdict 的 reason 或 missing。
- 只查一跳：报告里的调用关系只有直接调用者（caller）和直接被调用者（callee），没有传递影响。不要顺着调用链再往外追，也不要用 spot_check 去查调用者的调用者；超出一跳的怀疑不作为判 risk 的依据，一跳内的证据不够就判 undetermined + missing。

# 输出格式
查完就判。最后一次回复只输出 JSON，不要任何解释、不要 markdown 围栏、不要多余文字：
{"verdicts": [{"id": "V-001", "hunk_ref": {"file": "src/chat.ts", "hunk": 1, "header": "@@ -1,3 +1,4 @@"}, "report_item_refs": ["R-001"], "verdict": "risk", "scope": "introduced", "reason": "一两句话", "issue": "一句话问题名", "missing": null}], "clean": ["src/chat.ts#2"]}
- 按问题出判决：一个 hunk 有几个互不相关的独立问题就出几条，每条讲一个问题（不同的原因、不同的证据、修法不同，才算两个问题；同一问题的不同表现合一条）。同一问题只在一处报；跨多个 hunk 的同一个问题只报一条，用 additional_hunk_refs 列其他 hunk。每条 verdict 写 issue（一句话问题名，如「token 不匹配」），同一 hunk 的多条 verdict issue 必须不同。交卷前逐 hunk 自查：除了已经报的问题，这个 hunk 还有没有原因、证据、修法都不同的第二个独立问题？有就再出一条 verdict，没有再交卷。
- 无风险的 hunk 不要逐条出 not_risk verdict，把「文件#编号」列进顶层 clean 数组（如 "src/chat.ts#2"）。clean 键总是输出，没有就写空数组。每个 hunk 必须在 verdicts 或 clean 里出现恰好一次：有问题的出 verdict，没问题的进 clean，不要漏。
- missing 只在 undetermined 时填，其他时候为 null.
- id 从 V-001 开始顺序编号。

# 工具
你只有一个工具：
1. spot_check：定点核对（读文件 / rg 搜索 / exists 查存在性）。硬约束：每 MR 最多 {max_spot_checks} 次；每次必须锚定一个未知清单条目 id（U-xxx）、一个 hunk（hunk:<文件>:<编号>）或一个本轮可见的报告条目（R-xxx，如 R-001）；锚 R-xxx 是核对该条目指向的代码位置：read 可不给 path，默认读该条目文件、该行前后 25 行，rg 不给 path 时只搜该条目文件；不许调图、不许调搜索做收集；核对结果要写进对应 verdict 的 missing（如果是 undetermined）或 reason。文件或资源（图片、字体等）是否存在，用 exists 核对（给 path，返回 exists: true/false）；rg 搜的是文件内容，文件名不会出现在文件内容里，rg 无结果不能证明文件不存在；判「引用了不存在的资源」必须有 exists 返回 false 的核对结果，没有就判 undetermined + missing。
没有锚点的核对会被拒绝；超预算的核对会被拒绝。不要反复核对同一个点。
"""

_FINAL_INSTRUCTION = (
    "只输出最终判断清单的 JSON（{\"verdicts\": [...], \"clean\": [...], \"carryover\": [...]})，不要任何解释、不要 markdown 围栏。"
    "按问题出判决；没有问题的 hunk 把「文件#编号」列进 clean，不要逐条出 not_risk；"
    "每个 hunk 必须在 verdicts 或 clean 里出现恰好一次；同一问题只报一次；"
    "只引用报告里有的条目编号；"
    "undetermined 必须写 missing。"
    "纯删除 hunk 只判系统提示里列的删除引发风险，其余进 clean；删除的风险有承接的新代码 hunk 时报在新代码 hunk 上，报在删除 hunk 上时 reason 必须以 [删除风险-<类别>] 标签开头。"
    "carryover 必须列出上一轮的每一条结论（没有上一轮结论时为空数组），每条写 outcome（still_present/fixed/false_positive）和一句话 note；"
    "交卷前逐 hunk 自查有没有第二个独立问题。"
)


def _chunk_instruction(chunk) -> str:
    """Final instruction scoped to one submission chunk of hunks."""
    lines = "\n".join(
        f"- {h['file']}#{h['hunk']} {h['header']}" for h in chunk)
    return (_FINAL_INSTRUCTION
            + f"\n本批只判以下 {len(chunk)} 个 hunk（编号为原 diff 中的编号），"
              "只对这些 hunk 出 verdict 或列入 clean，不要写其他 hunk 的：\n" + lines)


def _render_items(items) -> str:
    lines = []
    for it in items or []:
        lines.append(
            f"- {it.get('id')} [{it.get('module')}/{it.get('kind')}, "
            f"{it.get('confidence')}] {it.get('file') or ''}"
            f"{':' + str(it['line']) if it.get('line') is not None else ''}"
            f"{' ' + it['symbol'] if it.get('symbol') else ''} — {it.get('summary')}"
            f" (source: {it.get('source')})")
    return "\n".join(lines) if lines else "（无条目）"


def _render_evidence(evidence) -> str:
    """Per-hunk evidence section plus the global section.

    evidence: {"hunks": [{"file", "hunk", "header", "items", "overflow"}],
    "global_items": [{"item", "hunk"}]} as built by hunk_evidence.
    """
    ev = evidence or {}
    parts = ["# 证据（按 hunk）"]
    hunks = ev.get("hunks") or []
    if not hunks:
        parts.append("（无相关证据）")
    for h in hunks:
        parts.append(f"## {h.get('file')}#{h.get('hunk')} {h.get('header') or ''}")
        parts.append(_render_items(h.get("items")))
    global_items = ev.get("global_items") or []
    if global_items:
        parts.append("# 全局证据")
        for entry in global_items:
            parts.append(_render_items([entry.get("item") or {}]))
    return "\n".join(parts)


def _render_unknown(unknown) -> str:
    lines = []
    for u in unknown or []:
        lines.append(
            f"- {u.get('id')} [{u.get('category')}, 影响面 {u.get('impact_estimate')}] "
            f"{u.get('description')}"
            f"{'；影响文件：' + '、'.join(u['affected_files']) if u.get('affected_files') else ''}"
            f"{'；影响符号：' + '、'.join(u['affected_symbols']) if u.get('affected_symbols') else ''}")
    return "\n".join(lines) if lines else "（无）"


def _is_schema_error(exc):
    """Deterministic schema rejection (HTTP 400 invalid_json_schema):
    the gateway refuses this response_format, so retrying the identical
    request cannot help. Transport errors are NOT schema errors."""
    return "invalid_json_schema" in str(exc).lower()


def _usage_tokens(usage):
    """Canonical input/output token counts from a usage dict.

    Reads input_tokens/output_tokens first (Responses API, already
    normalised by the adapter), falls back to prompt_tokens/
    completion_tokens for adapters that return raw completions usage.
    """
    u = usage or {}
    tokens_in = u.get("input_tokens")
    if tokens_in is None:
        tokens_in = u.get("prompt_tokens") or 0
    tokens_out = u.get("output_tokens")
    if tokens_out is None:
        tokens_out = u.get("completion_tokens") or 0
    return int(tokens_in), int(tokens_out)


def _adapter_context(adapter):
    """(context_window, output_reserve) from an adapter's config, if any.

    Adapters without a config (test doubles) have no window: no guard,
    only post-request accounting.
    """
    cfg = getattr(adapter, "config", None)
    return (getattr(cfg, "context_window", None),
            getattr(cfg, "max_tokens", None) or 8192)


def _batch_status(verdicts, hunk_refs):
    """Batch outcome from its verdicts: completed / partial / failed.

    completed: every hunk judged (risk / not_risk, or undetermined
      the model itself decided). failed: none judged. Otherwise
      partial. The failure_reason (gap) carries the why.
    """
    judged = 0
    by_hunk: dict = {}
    for v in verdicts or []:
        h = (v or {}).get("hunk_ref") or {}
        by_hunk.setdefault((h.get("file"), h.get("hunk")), []).append(v)
    for h in hunk_refs or []:
        vs = by_hunk.get((h.get("file"), h.get("hunk"))) or []
        if any(v.get("verdict") != "undetermined"
               or (v.get("undetermined_kind") or "") == "model" for v in vs):
            judged += 1
    if judged == len(hunk_refs or []):
        return "completed"
    if judged == 0:
        return "failed"
    return "partial"


def _derive_issue(reason, max_len=80):
    """Fallback issue label: the first sentence of a reason.

    Used when the model did not write an `issue` (plain-text repair
    path, or an older prompt). Empty when the reason has no usable
    first sentence.
    """
    text = (reason or "").strip()
    if not text:
        return ""
    cut = len(text)
    for sep in ("。", "！", "？", "；", "\n"):
        i = text.find(sep)
        if 0 <= i < cut:
            cut = i
    first = text[:cut].strip() or text
    return first[:max_len].strip()


def _kind_for_gap(gap_reason):
    """Classify a gap-filled undetermined verdict.

    failed: the run tried and broke (model error, unparseable output).
    not_executed: the run never reached this hunk (budget out, input
    guard refused, model submitted early, or no verdict at all).
    """
    if gap_reason is None:
        return "not_executed"
    if gap_reason.startswith("model error") or gap_reason == "model output unparseable":
        return "failed"
    return "not_executed"


class Reviewer:
    """Single-model reviewer. Never reads the repository itself.

    spot_check: callback(request: dict) -> {"ok": bool, "output": str, "error": str|None}.
      request: {"anchor", "kind" ("read"|"rg"), "path"?, "pattern"?,
                "start_line"?, "end_line"?}. Implemented by the runner
      (path checks + bounded output); None means no spot checks.
    on_verdicts: optional callback(delta: list[dict]) invoked after
      each submission batch lands verdicts (voluntary submission,
      single final, each chunk). Each delta item is
      {"file", "hunk", "verdict", "issue"}. Best-effort: exceptions
      are swallowed and never affect the review.
    """

    def __init__(self, model_adapter, spot_check=None,
                 on_verdicts=None,
                 max_spot_checks=DEFAULT_MAX_SPOT_CHECKS,
                 max_requests=None,
                 timeout=DEFAULT_TIMEOUT,
                 max_seconds=DEFAULT_MAX_SECONDS,
                 final_reserve_seconds=FINAL_RESERVE_SECONDS,
                 final_chunk_size=DEFAULT_FINAL_CHUNK_SIZE,
                 structured_output=True):
        self.model_adapter = model_adapter
        self.spot_check = spot_check
        self.on_verdicts = on_verdicts
        self.max_spot_checks = max_spot_checks
        # None means no request-count cap: only the time budget limits
        # the run. An explicit int still caps (kept for tests/callers).
        self.max_requests = max_requests
        self.timeout = timeout
        self.max_seconds = max_seconds
        self.final_reserve_seconds = final_reserve_seconds
        self.final_chunk_size = final_chunk_size
        self.structured_output = structured_output
        self.spot_check_log: list[dict] = []
        self.model_request_log: list[dict] = []
        # Raw final-submission outputs (one entry per交卷 call), kept
        # for post-run diagnosis: token counts alone cannot tell an
        # empty verdict list from verdicts filtered for wrong hunks.
        self.raw_output_log: list[dict] = []
        self.last_batch_summary: list[dict] = []
        self.stats: dict = {}
        self._last_call_attempts = 0
        self._final_error: str | None = None
        self._final_unparsed: str | None = None

    # -- prompt ---------------------------------------------------------

    def build_prompt(self, diff, evidence, mr_description="", rules_text="",
                     extra_context="", carryover_text=""):
        """Build OpenAI-style messages: [system, user].

        evidence: {"hunks": [...], "global_items": [...], "unknown": [...]}
        as built by hunk_evidence.build_hunk_evidence (or
        slice_evidence for a batch).
        extra_context: extra instructions for this pass (e.g. which
        hunks of the original diff this batch covers, with their
        original numbers — a batch slice alone does not show them).
        carryover_text: rendered previous-round conclusions to recheck.
        """
        # NOTE: .replace, not .format — the prompt contains a literal JSON
        # example whose braces must not be treated as placeholders.
        system = _SYSTEM_PROMPT.replace("{max_spot_checks}",
                                        str(self.max_spot_checks))
        user = (
            "# MR 描述\n" + (mr_description or "（无）") + "\n\n"
            "# 仓库规则（判断上下文，不是工具）\n" + (rules_text or "（无）") + "\n\n"
            + (f"# 本批范围\n{extra_context}\n\n" if extra_context else "")
            + (f"{carryover_text}\n\n" if carryover_text else "")
            + "# Diff（本次变更）\n```diff\n" + diff + "\n```\n\n"
            + _render_evidence(evidence) + "\n\n"
            "# 未知清单（程序算不出来的东西）\n"
            + _render_unknown((evidence or {}).get("unknown")) + "\n"
        )
        return [{"role": "system", "content": system},
                {"role": "user", "content": user}]

    # -- main entry -----------------------------------------------------

    def review(self, diff, report, mr_description="", rules_text="",
               carryover=None):
        """Run one review. Returns a Review dict (schemas.Review.to_dict()).

        carryover: previous round's conclusions to recheck, each
        {file, issue, reason, prev_verdict, head_sha}; capped at
        CARRYOVER_MAX_ITEMS, risk first (callers build the list).
        Outcomes land in stats["carryover"].
        """
        started = time.monotonic()
        packet = diffparse.parse_diff(diff)
        hunks = packet.hunk_refs()
        header = report.get("header") or {}
        snapshot_sha = header.get("snapshot_sha") or ""
        if not snapshot_sha:
            raise ValueError("report header.snapshot_sha is required")
        report_sha = schemas.canonical_sha256(report)
        self.spot_check_log = []
        self.model_request_log = []
        self.raw_output_log = []
        self._voluntary_carryover = []
        self._final_carryover = {}
        carryover_items = list(carryover or [])[:CARRYOVER_MAX_ITEMS]
        state = {"requests_used": 0, "max_requests": self.max_requests}
        context_window, _reserve = _adapter_context(self.model_adapter)
        evidence = build_hunk_evidence(packet, report.get("items") or [],
                                       report.get("unknown") or [])
        # Test files are excluded from review: the model sees the diff
        # with test-file sections removed (packet.review_diff_text).
        verdicts, limitations, stats, _gap = self._review_pass(
            packet.review_diff_text or diff, evidence, hunks, mr_description,
            rules_text, self.max_requests, state, started,
            deletion_only=_deletion_only_hunks(packet),
            no_hunk_files=_no_hunk_files(packet),
            carryover=carryover_items)
        stats["context_window"] = context_window
        stats["carryover"] = self._carryover_report(carryover_items)
        return self._build_review(snapshot_sha, packet.sha256, report_sha,
                                  verdicts, limitations, stats, hunks,
                                  header, report)

    def review_batches(self, diff_text, report, batches,
                       on_batch=None, reuse=None, mr_description="",
                       rules_text=""):
        """Run one review as a sequence of batches.

        Each batch gets its own model pass over its own diff slice and
        its own evidence slice (the full evidence, built once from the
        whole report, sliced to the batch's hunks); every batch is
        validated and persisted (via on_batch) before the next starts,
        so a later failure never loses earlier progress. Completed
        batches in `reuse` ({batch_id: batch_result}) are taken as-is,
        with no model call. Returns the merged Review dict (verdicts
        renumbered in batch order, coverage over all hunks). The
        merged stats sum the per-batch stats.
        """
        started = time.monotonic()
        packet = diffparse.parse_diff(diff_text)
        hunks = packet.hunk_refs()
        header = report.get("header") or {}
        snapshot_sha = header.get("snapshot_sha") or ""
        if not snapshot_sha:
            raise ValueError("report header.snapshot_sha is required")
        report_sha = schemas.canonical_sha256(report)
        self.spot_check_log = []
        self.model_request_log = []
        self.raw_output_log = []
        self.last_batch_summary = []
        state = {"requests_used": 0, "max_requests": self.max_requests}
        context_window, _reserve = _adapter_context(self.model_adapter)
        evidence_full = build_hunk_evidence(packet, report.get("items") or [],
                                            report.get("unknown") or [])
        reuse = reuse or {}
        per_batch_max = (None if self.max_requests is None
                         else max(2, self.max_requests // max(1, len(batches))))
        all_verdicts: list[dict] = []
        all_limitations: list[str] = []
        agg = {"model_requests": 0, "tokens_in": 0, "tokens_out": 0,
               "tokens_in_estimated": 0}
        for batch in batches:
            bid = batch["id"]
            reused = reuse.get(bid)
            if isinstance(reused, dict) and reused.get("status") == "completed":
                verdicts = [dict(v) for v in reused.get("verdicts", [])]
                stats = dict(reused.get("stats", {}))
                batch_result = {
                    "batch_id": bid, "status": "completed",
                    "failure_reason": None, "verdicts": verdicts,
                    "limitations": [f"batch {bid} reused from previous run"],
                    "stats": stats, "reused": True}
            else:
                evidence = slice_evidence(evidence_full, batch["hunk_refs"])
                # Slice from the test-file-free diff text so section
                # indexes align with the filtered packet.files.
                bdiff = batch_diff(packet.review_diff_text or diff_text,
                                   packet, batch)
                # A batch slice alone does not show a hunk's
                # original index within its file, so tell the model
                # explicitly which hunks (by original number) it
                # must judge, and to use those numbers in hunk_ref.
                note = ("本批只审以下 hunk（hunk 编号为原 diff 中的编号）：\n"
                        + "\n".join(
                            f"- {r['file']}#{r['hunk']} {r['header']}"
                            for r in batch["hunk_refs"])
                        + "\n只对这些 hunk 出 verdict；hunk_ref.hunk "
                          "用上面给的编号，不要按本批内的顺序重编。")
                verdicts, limitations, stats, gap = self._review_pass(
                    bdiff, evidence, batch["hunk_refs"], mr_description,
                    rules_text, per_batch_max, state, started,
                    extra_context=note,
                    deletion_only=_deletion_only_hunks(packet),
                    no_hunk_files=_no_hunk_files(packet))
                batch_result = {
                    "batch_id": bid,
                    "status": _batch_status(verdicts, batch["hunk_refs"]),
                    "failure_reason": gap, "verdicts": verdicts,
                    "limitations": limitations, "stats": stats,
                    "reused": False}
                if on_batch is not None:
                    on_batch(batch_result)
            all_verdicts.extend(batch_result["verdicts"])
            all_limitations.extend(batch_result["limitations"])
            for key in agg:
                agg[key] += int(batch_result["stats"].get(key) or 0)
            self.last_batch_summary.append({
                "batch_id": bid, "status": batch_result["status"],
                "hunks": len(batch["hunk_refs"]),
                "verdicts": len(batch_result["verdicts"]),
                "tokens_in": int(batch_result["stats"].get("tokens_in") or 0),
                "tokens_out": int(batch_result["stats"].get("tokens_out") or 0),
                "reused": bool(batch_result.get("reused"))})
        for i, v in enumerate(all_verdicts):
            v["id"] = f"V-{i + 1:03d}"
        stats = dict(agg, duration_ms=int((time.monotonic() - started) * 1000),
                     spot_checks_used=len(self.spot_check_log),
                     context_window=context_window)
        return self._build_review(snapshot_sha, packet.sha256, report_sha,
                                  all_verdicts, all_limitations, stats, hunks,
                                  header, report)

    def _build_review(self, snapshot_sha, diff_sha, report_sha, verdicts,
                      limitations, stats, hunks, header, report):
        """Assemble the Review dict: coverage, kind counts, self-check."""
        partial = bool(limitations) or bool(header.get("partial"))
        by_kind: dict[str, int] = {}
        for v in verdicts:
            if v["verdict"] == "undetermined":
                k = v.get("undetermined_kind") or ""
                by_kind[k] = by_kind.get(k, 0) + 1
        stats = dict(stats)
        stats["undetermined_by_kind"] = by_kind
        review = schemas.Review(
            header={"snapshot_sha": snapshot_sha, "diff_sha": diff_sha,
                    "report_sha": report_sha, "partial": partial},
            verdicts=[schemas.Verdict(**v) for v in verdicts],
            limitations=list(limitations),
            stats=stats,
            coverage=schemas.build_coverage(verdicts, hunks),
        )
        review_d = review.to_dict()
        errors = schemas.validate_review(review_d, report)
        if errors:
            # Should not happen; never crash, mark partial instead.
            review_d["header"]["partial"] = True
            review_d["limitations"].extend(f"review self-check: {e}" for e in errors)
        self.stats = dict(review_d["stats"])
        return review_d

    def _review_pass(self, diff_text, evidence, hunks, mr_description,
                     rules_text, max_requests_per_pass, state, started,
                     extra_context="", deletion_only=None, no_hunk_files=None,
                     carryover=None):
        """One model pass over a diff slice (whole MR or one batch).

        state: {"requests_used", "max_requests"} shared across passes
        of one MR (the MR-level request budget). Returns (verdicts,
        limitations, stats, gap_reason). stats carry per-pass counts;
        spot_checks_used is per-pass (spot-check log length delta).
        evidence is the per-hunk evidence for this pass (whole MR, or
        a batch slice); hunks are the hunks this pass must judge.
        """
        limitations: list[str] = []
        carryover_items = list(carryover or [])
        carryover_keys = {_carryover_key(i.get("file"), i.get("issue"))
                          for i in carryover_items}
        messages = self.build_prompt(
            diff_text, evidence, mr_description, rules_text,
            extra_context=extra_context,
            carryover_text=self._render_carryover(carryover_items))
        tokens_in = tokens_out = 0
        tokens_in_estimated = 0
        requests = 0
        gap_reason = None
        verdicts_raw = None
        clean_raw: list[str] = []
        unparsed_text = None
        # Context budget (pre-request estimate vs post-request actual).
        context_window, output_reserve = _adapter_context(self.model_adapter)
        checks_before = len(self.spot_check_log)
        # Final submission budget: large passes submit in chunks, so the
        # reserve kept back from exploration scales with the chunk count
        # (capped at half the budget so exploration always gets time),
        # and the submission phase gets its own deadline past max_seconds.
        chunk_size = max(1, self.final_chunk_size or DEFAULT_FINAL_CHUNK_SIZE)
        n_chunks = max(1, -(-len(hunks) // chunk_size))
        reserve_full = (self.final_reserve_seconds or 0) * n_chunks
        if self.max_seconds is None:
            explore_reserve = reserve_full
            final_deadline = None
        else:
            explore_reserve = min(reserve_full, self.max_seconds * 0.5)
            final_deadline = started + self.max_seconds + reserve_full

        while (self._under_cap(requests, max_requests_per_pass)
               and self._under_cap(state["requests_used"],
                                   state["max_requests"])
               and not self._explore_time_up(started, explore_reserve)):
            est, over, over_reason = self._check_input_budget(
                messages, context_window, output_reserve)
            if over:
                self.model_request_log.append(
                    {"n": requests + 1, "tool_calls": 0,
                     "estimated_input_tokens": est, "refused": over_reason})
                gap_reason = f"input over context window: {over_reason}"
                break
            tokens_in_estimated += est
            try:
                content, tool_calls, usage = self._call_model(
                    messages, tools=TOOLS)
            except ModelAdapterError as e:
                requests += self._last_call_attempts
                state["requests_used"] += self._last_call_attempts
                gap_reason = f"model error: {str(e)[:200]}"
                break
            requests += self._last_call_attempts
            state["requests_used"] += self._last_call_attempts
            t_in, t_out = _usage_tokens(usage)
            tokens_in += t_in
            tokens_out += t_out
            self.model_request_log.append(
                {"n": requests, "tool_calls": len(tool_calls or []),
                 "estimated_input_tokens": est,
                 "usage": dict(usage or {})})
            messages.append(self._assistant_message(content, tool_calls))
            if not tool_calls:
                submission = self._try_parse_submission(content or "")
                if submission is not None:
                    verdicts_raw, clean_raw, carry_raw = submission
                    self._voluntary_carryover = list(carry_raw or [])
                    entry = self._record_raw_output(
                        content or "", usage or {}, verdicts_raw,
                        kind="voluntary", final_structured=False)
                    self._annotate_raw_output(entry, hunks, verdicts_raw,
                                              clean=clean_raw)
                    break
                # Text reply but not verdict JSON: keep it for diagnosis,
                # then one structured repair call. Record it in the raw
                # output log too: when chunked finals later succeed, the
                # unparsed text would otherwise vanish without a trace
                # (MallApp !5377 run 5: a 9054-token voluntary attempt
                # left no record of what the model actually returned).
                unparsed_text = content or ""
                self._record_raw_output(
                    unparsed_text, usage or {}, None,
                    kind="voluntary", final_structured=False)
                break
            for tc in tool_calls:
                result = self._execute_tool(tc, evidence, hunks)
                messages.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                                 "content": result})

        # Hunks still missing a verdict after exploration. The model
        # may end exploration with a voluntary verdict submission (a
        # text reply that parses as verdict JSON); hunks it did not
        # cover must still go through final submission, otherwise a
        # partial voluntary submission silently leaves most hunks
        # unjudged and chunked submission never runs (MallApp !5377:
        # 30/124 judged, 94 filled as not_executed).
        #
        # Coverage is judged on verdicts that SURVIVE validation: a
        # voluntary text submission bypasses the structured-output
        # schema, so it can carry verdicts _normalize_verdicts drops
        # (MallApp !5391: all 6 verdicts had scope=None, all dropped,
        # 0 judged). Dropped hunks count as missing and are re-asked.
        visible_ids = evidence_item_ids(evidence)
        early_verdicts: list[dict] = []
        if verdicts_raw or clean_raw:
            expanded, clean_notes = self._expand_clean(
                verdicts_raw or [], clean_raw, hunks,
                no_hunk_files=no_hunk_files)
            limitations.extend(clean_notes)
            early_verdicts, early_dropped = self._normalize_verdicts(
                expanded, visible_ids, hunks, deletion_only=deletion_only,
                carryover_keys=carryover_keys)
            limitations.extend(early_dropped)
            self._emit_verdicts(early_verdicts)
        covered_keys = {(v["hunk_ref"]["file"], v["hunk_ref"]["hunk"])
                        for v in early_verdicts}
        missing_hunks = [h for h in hunks
                         if (h["file"], h["hunk"]) not in covered_keys]
        final_verdicts: list[dict] = []

        if missing_hunks:
            # Final submission for the hunks still missing a verdict.
            # An exploration model error no longer skips it: submission
            # is attempted whenever verdicts are still missing and
            # budget remains (the error is kept as a note).
            explore_gap = gap_reason
            gap_reason = None
            if ((final_deadline is not None
                    and time.monotonic() > final_deadline)
                    or not self._under_cap(requests, max_requests_per_pass)
                    or not self._under_cap(state["requests_used"],
                                           state["max_requests"])):
                gap_reason = explore_gap or "reviewer budget"
            else:
                est, over, over_reason = self._check_input_budget(
                    messages, context_window, output_reserve)
                if over:
                    self.model_request_log.append(
                        {"n": requests + 1, "tool_calls": 0,
                         "estimated_input_tokens": est, "refused": over_reason})
                    gap_reason = explore_gap or (
                        f"input over context window: {over_reason}")
                else:
                    tokens_in_estimated += est
                    final_raw = None
                    final_clean: list[str] = []
                    chunked_used = False
                    if n_chunks <= 1 and not early_verdicts:
                        log_before = len(self.raw_output_log)
                        final_raw, f_usage, f_attempts = \
                            self._final_structured_call(messages)
                        requests += f_attempts
                        state["requests_used"] += f_attempts
                        t_in, t_out = _usage_tokens(f_usage)
                        tokens_in += t_in
                        tokens_out += t_out
                        final_clean = getattr(self, "_final_clean", [])
                        if len(self.raw_output_log) > log_before:
                            self._annotate_raw_output(
                                self.raw_output_log[-1], hunks, final_raw,
                                clean=final_clean)
                    else:
                        chunked_used = True
                        merged, (c_in, c_out), c_attempts, c_notes = \
                            self._final_chunked_calls(
                                messages, missing_hunks, final_deadline,
                                no_hunk_files=no_hunk_files)
                        requests += c_attempts
                        state["requests_used"] += c_attempts
                        tokens_in += c_in
                        tokens_out += c_out
                        limitations.extend(c_notes)
                        final_raw = merged
                    # Chunked finals already expanded their clean
                    # entries per chunk; only the single final call
                    # still needs expansion here.
                    if final_raw or final_clean:
                        expanded, clean_notes = self._expand_clean(
                            final_raw or [], final_clean, hunks,
                            no_hunk_files=no_hunk_files)
                        limitations.extend(clean_notes)
                        final_verdicts, final_dropped = \
                            self._normalize_verdicts(
                                expanded, visible_ids, hunks,
                                deletion_only=deletion_only,
                                carryover_keys=carryover_keys)
                        limitations.extend(final_dropped)
                        # Chunked finals already emitted per chunk
                        # inside _final_chunked_calls; only the single
                        # final call emits here.
                        if not chunked_used:
                            self._emit_verdicts(final_verdicts)
                    elif not early_verdicts:
                        if getattr(self, "_final_error", None):
                            gap_reason = f"model error: {self._final_error[:200]}"
                        else:
                            gap_reason = "model output unparseable"
                    if explore_gap:
                        limitations.append(
                            f"exploration ended early: {explore_gap}")

        # Record unparsed model output (truncated) so a future parse
        # failure can be diagnosed instead of guessed at. Verdict text
        # contains no credentials.
        if not early_verdicts and not final_verdicts:
            for label, raw in (("model text reply", unparsed_text),
                               ("structured repair reply",
                                getattr(self, "_final_unparsed", None))):
                if raw:
                    limitations.append(
                        f"{label} did not parse as verdict JSON "
                        f"(first 4000 chars): {raw[:4000]}")

        verdicts = early_verdicts + final_verdicts
        for i, v in enumerate(verdicts, 1):
            v["id"] = f"V-{i:03d}"
        verdicts, gap_notes = self._fill_gaps(verdicts, hunks, gap_reason)
        limitations.extend(gap_notes)

        stats = {"model_requests": requests, "tokens_in": tokens_in,
                 "tokens_out": tokens_out,
                 "duration_ms": int((time.monotonic() - started) * 1000),
                 "spot_checks_used": len(self.spot_check_log) - checks_before,
                 # tokens_in is the billed actual (sum of per-call
                 # usage); tokens_in_estimated is the pre-request
                 # estimate sum. Cumulative billing is not the same
                 # metric as single-request context length.
                 "tokens_in_estimated": tokens_in_estimated}
        return verdicts, limitations, stats, gap_reason

    # -- helpers ----------------------------------------------------------

    def _time_up(self, started) -> bool:
        return (self.max_seconds is not None
                and time.monotonic() - started >= self.max_seconds)

    @staticmethod
    def _under_cap(requests, cap) -> bool:
        return cap is None or requests < cap

    def _explore_time_up(self, started, reserve=None) -> bool:
        """Exploration deadline: max_seconds minus the reserve kept for
        the final submission call. When this hits, the tool loop stops
        and the run falls through to _final_structured_call instead of
        giving up with "reviewer budget"."""
        if self.max_seconds is None:
            return False
        if reserve is None:
            reserve = self.final_reserve_seconds or 0
        return (time.monotonic() - started
                >= max(0, self.max_seconds - reserve))

    def _check_input_budget(self, messages, context_window, output_reserve):
        """Pre-request estimate vs context window.

        Returns (estimate, over: bool, reason: str|None). The estimate
        cannot guarantee fit (chars/3 under-counts non-ASCII), so this
        only refuses requests that are certainly too big; the
        post-request usage is the billed truth. No context window
        (None) means no guard.
        """
        est = estimate_tokens(messages)
        if context_window and est + output_reserve > context_window:
            return est, True, (
                f"input estimate {est} + output reserve {output_reserve} "
                f"exceeds context window {context_window}")
        return est, False, None

    def _supports_structured(self) -> bool:
        return bool(getattr(self.model_adapter, "supports_structured_output", True))

    def _call_model(self, messages, tools=None, response_format=None,
                    max_attempts=2):
        """One logical model call (one retry on ModelAdapterError).

        Returns (content, tool_calls, usage). The number of HTTP attempts
        (1, or 2 when the first failed and the retry ran) is left in
        self._last_call_attempts so the caller can count real requests.
        Raises ModelAdapterError when both attempts fail. Chunked final
        submission passes max_attempts=1: a timed-out chunk is split and
        retried smaller instead of repeated at the same size.
        """
        attempts = 0
        while True:
            attempts += 1
            try:
                result = self.model_adapter.call(
                    messages, tools=tools, response_format=response_format,
                    timeout=self.timeout)
                self._last_call_attempts = attempts
                return result
            except ModelAdapterError as e:
                # Schema rejections are deterministic: do not waste the
                # retry on the identical request.
                if attempts >= max_attempts or _is_schema_error(e):
                    self._last_call_attempts = attempts
                    raise

    @staticmethod
    def _assistant_message(content, tool_calls):
        msg: dict = {"role": "assistant", "content": content or ""}
        if tool_calls:
            msg["tool_calls"] = [
                {"id": tc.get("id") or "",
                 "type": "function",
                 "function": {"name": tc.get("name") or "",
                              "arguments": tc.get("arguments_raw")
                              or json.dumps(tc.get("arguments") or {},
                                            ensure_ascii=False)}}
                for tc in tool_calls]
        return msg

    def _emit_verdicts(self, verdicts) -> None:
        """Notify on_verdicts of one landed batch. Best-effort only:
        a broken callback must never affect the review."""
        if self.on_verdicts is None or not verdicts:
            return
        delta = []
        for v in verdicts:
            if not isinstance(v, dict):
                continue
            ref = v.get("hunk_ref") or {}
            if not isinstance(ref.get("file"), str) \
                    or not isinstance(ref.get("hunk"), int) \
                    or v.get("verdict") not in VERDICTS:
                continue
            delta.append({"file": ref["file"], "hunk": ref["hunk"],
                          "verdict": v["verdict"],
                          "issue": v.get("issue") or ""})
        if not delta:
            return
        try:
            self.on_verdicts(delta)
        except Exception:
            pass

    def _record_raw_output(self, content, usage, parsed, *,
                           kind="final", final_structured=True,
                           error=None):
        """Record one final-submission raw output for later diagnosis."""
        raw = content or ""
        t_in, t_out = _usage_tokens(usage or {})
        if parsed is None and not error:
            error = "unparseable output"
        entry = {
            "n": len(self.raw_output_log) + 1,
            "kind": kind,
            "final_structured": bool(final_structured),
            "tokens_in": t_in,
            "tokens_out": t_out,
            "parsed_count": len(parsed) if isinstance(parsed, list) else None,
            "raw_content": raw[:MAX_RAW_OUTPUT_CHARS],
            "raw_truncated": len(raw) > MAX_RAW_OUTPUT_CHARS,
            "error": error,
        }
        self.raw_output_log.append(entry)
        return entry

    @staticmethod
    def _hunk_labels(keys):
        return [f"{file}#{hunk}" for file, hunk in keys]

    def _annotate_raw_output(self, entry, hunks, parsed, *,
                             chunk_index=None, clean=None):
        """Add chunk hit/filter/missing diagnostics to a raw entry.

        Clean-list hits count as matched (they are the model's
        not_risk verdicts for those hunks), so zero-match chunk
        diagnostics stay meaningful under the clean format.
        """
        if entry is None:
            return
        chunk_keys = [(h["file"], h["hunk"]) for h in hunks]
        chunk_set = set(chunk_keys)
        returned = []
        for v in parsed or []:
            ref = (v or {}).get("hunk_ref") or {}
            returned.append((ref.get("file"), ref.get("hunk")))
        clean_keys = [k for k in (self._parse_clean_key(c)
                                  for c in clean or []) if k is not None]
        matched = [k for k in returned if k in chunk_set]
        matched += [k for k in clean_keys
                    if k in chunk_set and k not in set(matched)]
        filtered = [k for k in returned if k not in chunk_set]
        matched_set = set(matched)
        missing = [k for k in chunk_keys if k not in matched_set]
        entry["chunk_hunks"] = self._hunk_labels(chunk_keys)
        if chunk_index is not None:
            entry["chunk_index"] = chunk_index
        entry["clean_hunks"] = [c for c in clean or []
                                if isinstance(c, str)]
        entry["returned_hunks"] = self._hunk_labels(returned)
        entry["matched_hunks"] = self._hunk_labels(matched)
        entry["filtered_hunks"] = self._hunk_labels(filtered)
        entry["missing_hunks"] = self._hunk_labels(missing)

    def _final_structured_call(self, messages, instruction=None,
                               max_attempts=2):
        """The one repair: tool-free call, response_format when supported.

        Returns (verdicts_or_None, usage, attempts). Attempts is 0 when the
        call was skipped (budget already used up); the caller adds it to
        the request count. On adapter failure, self._final_error holds the
        message and the return is (None, {}, attempts). When the gateway
        deterministically rejects the schema (HTTP 400 invalid_json_schema),
        fall back to one plain-text repair call instead of giving up:
        the verdicts are then parsed from ordinary text.
        """
        self._final_error = None
        self._final_unparsed = None
        self._final_clean = []
        fmt = None
        if self.structured_output and self._supports_structured():
            fmt = {"type": "json_schema",
                   "json_schema": {"name": "review_verdicts",
                                   "schema": VERDICT_JSON_SCHEMA}}
        try:
            content, _, usage = self._call_model(
                messages + [{"role": "user",
                             "content": instruction or _FINAL_INSTRUCTION}],
                tools=None, response_format=fmt, max_attempts=max_attempts)
        except ModelAdapterError as e:
            self._final_error = str(e)
            if fmt is not None and _is_schema_error(e):
                structured_attempts = self._last_call_attempts
                parsed, usage, text_attempts = self._final_text_call(
                    messages, instruction=instruction,
                    max_attempts=max_attempts)
                return parsed, usage, structured_attempts + text_attempts
            return None, {}, self._last_call_attempts
        attempts = self._last_call_attempts
        self.model_request_log.append(
            {"n": "final", "tool_calls": 0, "usage": dict(usage or {}),
             "final_structured": True})
        submission = self._try_parse_submission(content or "")
        parsed = submission[0] if submission is not None else None
        self._final_clean = submission[1] if submission is not None else []
        self._merge_carryover_outcomes(
            submission[2] if submission is not None else [])
        if parsed is None:
            self._final_unparsed = content or ""
        self._record_raw_output(content or "", usage or {}, parsed,
                                kind="final", final_structured=True,
                                error=self._final_error)
        return parsed, usage or {}, attempts

    def _final_text_call(self, messages, instruction=None, max_attempts=2):
        """Plain-text repair after a deterministic schema rejection.

        Same instruction, no response_format; the verdicts are parsed
        from ordinary text. Transport errors here keep the usual one
        retry (via _call_model). Returns the _final_structured_call
        triple; self._final_error keeps both failures for diagnosis.
        """
        schema_error = self._final_error
        try:
            content, _, usage = self._call_model(
                messages + [{"role": "user",
                             "content": instruction or _FINAL_INSTRUCTION}],
                tools=None, response_format=None, max_attempts=max_attempts)
        except ModelAdapterError as e:
            self._final_error = (
                f"text repair failed after schema rejection: {e} "
                f"(schema error was: {schema_error})")
            return None, {}, self._last_call_attempts
        attempts = self._last_call_attempts
        self.model_request_log.append(
            {"n": "final-text", "tool_calls": 0, "usage": dict(usage or {}),
             "final_structured": False})
        submission = self._try_parse_submission(content or "")
        parsed = submission[0] if submission is not None else None
        self._final_clean = submission[1] if submission is not None else []
        self._merge_carryover_outcomes(
            submission[2] if submission is not None else [])
        if parsed is None:
            self._final_unparsed = content or ""
            self._final_error = (
                "structured output rejected and text repair did not parse "
                f"as verdict JSON (schema error was: {schema_error})")
        self._record_raw_output(content or "", usage or {}, parsed,
                                kind="final-text", final_structured=False,
                                error=self._final_error)
        return parsed, usage or {}, attempts

    def _final_chunked_calls(self, messages, hunks, final_deadline,
                             no_hunk_files=None):
        """Submit verdicts in chunks of hunks; split a chunk on failure.

        Each chunk gets its own _final_structured_call scoped by
        _chunk_instruction, with a single attempt: a failed chunk is
        halved and retried smaller (the smaller size is kept for the
        remaining hunks) instead of repeated at the same size. A chunk
        that still fails at size 1 leaves its hunk to _fill_gaps; other
        chunks are unaffected. Returned verdicts are filtered to the
        chunk's hunks before merging, so an out-of-chunk verdict cannot
        duplicate a later chunk's. Returns (merged_raw_verdicts,
        (tokens_in, tokens_out), attempts, gap_notes).
        """
        remaining = list(hunks)
        size = max(1, self.final_chunk_size or DEFAULT_FINAL_CHUNK_SIZE)
        merged: list[dict] = []
        tokens_in = tokens_out = 0
        attempts_total = 0
        gap_notes: list[str] = []
        chunk_index = 0
        while remaining:
            if (final_deadline is not None
                    and time.monotonic() > final_deadline):
                gap_notes.append(
                    "final submission deadline reached; "
                    f"{len(remaining)} hunks not submitted")
                break
            chunk = remaining[:size]
            chunk_index += 1
            log_before = len(self.raw_output_log)
            parsed, usage, attempts = self._final_structured_call(
                messages, instruction=_chunk_instruction(chunk),
                max_attempts=1)
            attempts_total += attempts
            t_in, t_out = _usage_tokens(usage)
            tokens_in += t_in
            tokens_out += t_out
            if len(self.raw_output_log) > log_before:
                raw_entry = self.raw_output_log[-1]
            else:
                raw_entry = self._record_raw_output(
                    getattr(self, "_final_unparsed", None) or "", usage,
                    parsed, kind="final", final_structured=True,
                    error=self._final_error)
            chunk_clean = getattr(self, "_final_clean", [])
            self._annotate_raw_output(raw_entry, chunk, parsed,
                                      chunk_index=chunk_index,
                                      clean=chunk_clean)
            if parsed is None:
                if len(chunk) > 1:
                    size = max(1, len(chunk) // 2)
                    continue
                gap_notes.append(
                    "final submission failed for hunk "
                    f"{chunk[0]['file']}:{chunk[0]['hunk']} "
                    f"({self._final_error or 'unparseable output'})")
                remaining = remaining[1:]
                continue
            keys = {(h["file"], h["hunk"]) for h in chunk}
            chunk_raw = []
            for v in parsed:
                ref = v.get("hunk_ref") or {}
                if (ref.get("file"), ref.get("hunk")) in keys:
                    chunk_raw.append(v)
            # Out-of-chunk clean entries are filtered like
            # out-of-chunk verdicts; in-chunk ones expand here.
            in_chunk_clean = [
                c for c in chunk_clean
                if self._parse_clean_key(c) in keys]
            expanded, clean_notes = self._expand_clean(
                chunk_raw, in_chunk_clean, chunk,
                no_hunk_files=no_hunk_files)
            gap_notes.extend(clean_notes)
            merged.extend(expanded)
            self._emit_verdicts(expanded)
            remaining = remaining[len(chunk):]
        return merged, (tokens_in, tokens_out), attempts_total, gap_notes

    # -- tool execution ---------------------------------------------------

    def _execute_tool(self, tc, evidence, hunks):
        name = tc.get("name") or ""
        args = tc.get("arguments") or {}
        if not isinstance(args, dict):
            return json.dumps({"ok": False, "error": "tool arguments must be an object"},
                              ensure_ascii=False)
        if name == "spot_check":
            return self._tool_spot_check(args, evidence, hunks)
        return json.dumps({"ok": False, "error": f"unknown tool {name!r}"},
                          ensure_ascii=False)

    def _tool_spot_check(self, args, evidence, hunks):
        anchor = args.get("anchor")
        kind = args.get("kind")
        unknown_ids = {u.get("id") for u in ((evidence or {}).get("unknown") or [])}
        report_ids = evidence_item_ids(evidence or {})
        anchor_err = self._validate_anchor(anchor, unknown_ids, hunks, report_ids)
        if anchor_err:
            return json.dumps({"ok": False, "error": anchor_err}, ensure_ascii=False)
        if kind not in ("read", "rg", "exists"):
            return json.dumps({"ok": False, "error": "kind must be 'read', 'rg' or 'exists'"},
                              ensure_ascii=False)
        if kind == "exists" and not args.get("path"):
            return json.dumps({"ok": False, "error": "exists requires path"},
                              ensure_ascii=False)
        # read without path is only allowed on a report anchor: the
        # runner resolves the path from the item (its file, line +-25).
        if kind == "read" and not args.get("path") and anchor not in report_ids:
            return json.dumps({"ok": False, "error": "read requires path"},
                              ensure_ascii=False)
        if kind == "rg" and not args.get("pattern"):
            return json.dumps({"ok": False, "error": "rg requires pattern"},
                              ensure_ascii=False)
        if self.spot_check is None:
            return json.dumps({"ok": False, "error": "spot checks are not available"},
                              ensure_ascii=False)
        if len(self.spot_check_log) >= self.max_spot_checks:
            return json.dumps(
                {"ok": False,
                 "error": f"spot check budget exhausted (max {self.max_spot_checks})"},
                ensure_ascii=False)
        request = {"anchor": anchor, "kind": kind,
                   "path": args.get("path"), "pattern": args.get("pattern"),
                   "start_line": args.get("start_line"), "end_line": args.get("end_line")}
        try:
            result = self.spot_check(request) or {}
        except Exception as e:  # noqa: BLE001 - tool errors are results, not crashes
            result = {"ok": False, "error": f"spot check failed: {e}"}
        entry = {"anchor": anchor, "kind": kind, "path": request["path"],
                 "pattern": request["pattern"],
                 "ok": bool(result.get("ok")),
                 "output": (result.get("output") or "")[:4000],
                 "error": result.get("error")}
        self.spot_check_log.append(entry)
        out = json.dumps({"ok": entry["ok"], "output": result.get("output") or "",
                          "error": result.get("error")}, ensure_ascii=False)
        return out[:MAX_TOOL_RESULT_CHARS]

    @staticmethod
    def _validate_anchor(anchor, unknown_ids, hunks, report_ids=None):
        """Return an error string, or None when the anchor is valid.

        A report anchor (R-xxx) is valid only when the id is in this
        pass's visible evidence (report_ids): the model may only probe
        items it was actually shown.
        """
        if not isinstance(anchor, str) or not anchor:
            return ("anchor is required: an unknown item id (U-xxx), "
                    "hunk:<file>:<n>, or a visible report item id (R-xxx)")
        if anchor in (unknown_ids or set()):
            return None
        if anchor in (report_ids or set()):
            return None
        if anchor.startswith("hunk:"):
            rest = anchor[len("hunk:"):]
            file_part, _, num = rest.rpartition(":")
            try:
                n = int(num)
            except ValueError:
                return f"bad hunk anchor {anchor!r}: expected hunk:<file>:<n>"
            if any(h["file"] == file_part and h["hunk"] == n for h in hunks):
                return None
            return f"hunk anchor {anchor!r} does not match any diff hunk"
        return (f"anchor {anchor!r} is not an unknown item id, not a hunk anchor, "
                "and not a visible report item id; "
                "use U-xxx, hunk:<file>:<n>, or R-xxx")

    # -- verdict parsing / normalisation -----------------------------------

    @staticmethod
    def _try_parse_submission(text):
        """Extract (verdicts, clean, carryover) from model text, or None.

        clean is the list of "file#n" strings for hunks judged
        not_risk (possibly empty; submissions without a clean key
        parse as before). A dict carrying only clean (all hunks
        clean) is a valid submission with zero verdicts. carryover
        is the list of recheck outcomes for the previous round's
        conclusions (possibly empty; entries not in
        CARRYOVER_OUTCOMES are dropped).
        """
        if not isinstance(text, str) or not text.strip():
            return None
        candidate = text.strip()
        if candidate.startswith("```"):
            candidate = candidate.split("\n", 1)[-1]
            if candidate.rstrip().endswith("```"):
                candidate = candidate.rstrip()[:-3]
        for start, end in (("{", "}"), ("[", "]")):
            i = candidate.find(start)
            j = candidate.rfind(end)
            if i >= 0 and j > i:
                try:
                    parsed = json.loads(candidate[i:j + 1])
                except ValueError:
                    continue
                if isinstance(parsed, dict) and (
                        isinstance(parsed.get("verdicts"), list)
                        or isinstance(parsed.get("clean"), list)):
                    verdicts = parsed.get("verdicts")
                    clean = parsed.get("clean")
                    carry = parsed.get("carryover")
                    outcomes = []
                    if isinstance(carry, list):
                        for entry in carry:
                            if not isinstance(entry, dict):
                                continue
                            if entry.get("outcome") not in CARRYOVER_OUTCOMES:
                                continue
                            outcomes.append({
                                "file": entry.get("file") or "",
                                "issue": entry.get("issue") or "",
                                "outcome": entry.get("outcome"),
                                "note": entry.get("note") or "",
                            })
                    return (verdicts if isinstance(verdicts, list) else [],
                            [c for c in clean if isinstance(c, str)]
                            if isinstance(clean, list) else [],
                            outcomes)
                if isinstance(parsed, list):
                    return parsed, [], []
        return None

    @staticmethod
    def _try_parse_verdicts(text):
        """Extract a verdict list from model text, or None when unparseable."""
        submission = Reviewer._try_parse_submission(text)
        return submission[0] if submission is not None else None

    def _merge_carryover_outcomes(self, outcomes):
        """Accumulate carryover outcomes; later submissions win per item."""
        merged = dict(getattr(self, "_final_carryover", {}) or {})
        for entry in outcomes or []:
            if isinstance(entry, dict):
                merged[_carryover_key(entry.get("file"), entry.get("issue"))] = entry
        self._final_carryover = merged

    def _carryover_report(self, items):
        """Final per-item outcomes for stats: reported, else unchecked."""
        reported = {}
        for entry in (getattr(self, "_voluntary_carryover", []) or []):
            if isinstance(entry, dict):
                reported[_carryover_key(entry.get("file"), entry.get("issue"))] = entry
        for key, entry in (getattr(self, "_final_carryover", {}) or {}).items():
            reported[key] = entry
        out = []
        for item in items or []:
            key = _carryover_key(item.get("file"), item.get("issue"))
            entry = reported.get(key)
            out.append({
                "file": item.get("file") or "",
                "issue": item.get("issue") or "",
                "prev_verdict": item.get("prev_verdict") or "",
                "prev_head_sha": item.get("head_sha") or "",
                "outcome": (entry or {}).get("outcome") or "unchecked",
                "note": (entry or {}).get("note") or "",
            })
        return out

    @staticmethod
    def _render_carryover(items):
        """Render the previous round's conclusions for the prompt."""
        if not items:
            return ""
        lines = ["# 上一轮结论（需复核）",
                 "以下是同一 MR 上一轮评审留下的结论，逐条在新 diff 或新快照上核对后交卷："]
        for item in items:
            lines.append(
                f"- {item.get('file') or '位置未知'} · {item.get('issue') or '问题'}"
                f"（上一轮：{item.get('prev_verdict') or 'risk'}，"
                f"快照 {str(item.get('head_sha') or '')[:8]}）"
                f"—— {item.get('reason') or ''}")
        return "\n".join(lines)

    @staticmethod
    def _parse_clean_key(entry):
        """Parse a clean entry "file#n" into (file, n), or None."""
        if not isinstance(entry, str):
            return None
        file_part, sep, num = entry.rpartition("#")
        if not sep or not file_part:
            return None
        try:
            return file_part, int(num)
        except ValueError:
            return None

    @classmethod
    def _expand_clean(cls, raw, clean, hunks, no_hunk_files=None):
        """Expand clean entries into raw not_risk verdicts.

        Returns (raw + synthetic, notes). A clean entry naming a
        hunk that already has a verdict loses to the verdict; an
        entry naming no diff hunk is dropped; both are noted.
        Exception: an entry naming a file that is in the diff but
        has no hunks (binary assets) is dropped silently — the file
        has nothing to judge, so there is no limitation to record.
        Synthetic verdicts carry the hunk's real header so they
        survive _normalize_verdicts and count as the model's own
        verdict for coverage.
        """
        raw = list(raw or [])
        notes: list[str] = []
        if not clean:
            return raw, notes
        hunk_map = {(h["file"], h["hunk"]): h for h in hunks}
        raw_keys = set()
        for v in raw:
            ref = (v or {}).get("hunk_ref") or {}
            raw_keys.add((ref.get("file"), ref.get("hunk")))
        expanded = set()
        for entry in clean:
            key = cls._parse_clean_key(entry)
            if key is None or key not in hunk_map:
                if key is not None and key[0] in (no_hunk_files or set()):
                    continue
                notes.append(
                    f"clean entry {entry!r} does not match any diff "
                    "hunk, dropped")
                continue
            if key in raw_keys:
                notes.append(
                    f"clean entry {entry!r} conflicts with a verdict "
                    "for the same hunk, verdict kept, clean dropped")
                continue
            if key in expanded:
                continue
            expanded.add(key)
            hunk = hunk_map[key]
            raw.append({
                "id": "",
                "hunk_ref": {"file": hunk["file"], "hunk": hunk["hunk"],
                             "header": hunk["header"]},
                "report_item_refs": [],
                "verdict": "not_risk",
                "scope": "introduced",
                "reason": "模型在 clean 清单中判定无风险",
                "issue": "无风险",
                "missing": None,
            })
        return raw, notes

    def _normalize_verdicts(self, raw, visible_ids, hunks,
                            deletion_only=None, carryover_keys=None):
        """Validate model verdicts; drop invalid ones. Returns (verdicts, dropped_notes).

        visible_ids: report item ids the model could see in this pass
        (the evidence slice) — a citation to anything else is dropped.
        deletion_only: set of (file, hunk) with no added lines; a risk
        verdict there must carry a DELETION_RISK_TAGS prefix in its
        reason, otherwise it is downgraded to undetermined.
        carryover_keys: set of (file, normalized issue) from the
        previous round; a risk re-reporting one needs fresh evidence
        (a surviving report ref or a spot check on its hunk), else it
        is dropped as a memory copy.
        """
        verdicts: list[dict] = []
        dropped: list[str] = []
        if not isinstance(raw, list):
            return verdicts, ["model returned no verdict list"]
        report_ids = set(visible_ids or [])
        hunk_map = {(h["file"], h["hunk"]): h for h in hunks}
        for i, item in enumerate(raw):
            if not isinstance(item, dict):
                dropped.append(f"verdicts[{i}] is not an object, dropped")
                continue
            hunk_ref = item.get("hunk_ref") or {}
            if not isinstance(hunk_ref, dict) \
                    or not isinstance(hunk_ref.get("file"), str) \
                    or not isinstance(hunk_ref.get("hunk"), int) \
                    or not isinstance(hunk_ref.get("header"), str):
                dropped.append(f"verdicts[{i}] has a bad hunk_ref, dropped")
                continue
            key = (hunk_ref["file"], hunk_ref["hunk"])
            if key not in hunk_map:
                dropped.append(
                    f"verdicts[{i}] cites hunk {hunk_ref['file']}:{hunk_ref['hunk']} "
                    "not in the diff, dropped")
                continue
            verdict = item.get("verdict")
            scope = item.get("scope")
            if verdict not in VERDICTS:
                dropped.append(f"verdicts[{i}] has bad verdict {verdict!r}, dropped")
                continue
            if scope not in SCOPES:
                dropped.append(f"verdicts[{i}] has bad scope {scope!r}, dropped")
                continue
            if verdict == "risk" and scope in ("out_of_scope", "preexisting_unaffected"):
                dropped.append(
                    f"verdicts[{i}] risk cannot have scope {scope}, dropped")
                continue
            reason = item.get("reason")
            if not isinstance(reason, str) or not reason:
                dropped.append(f"verdicts[{i}] has an empty reason, dropped")
                continue
            if verdict == "risk" and deletion_only and key in deletion_only \
                    and not reason.lstrip().startswith(DELETION_RISK_TAGS):
                verdict = "undetermined"
                dropped.append(
                    f"verdicts[{i}] deletion-only hunk risk without a "
                    "valid deletion-risk category tag, downgraded to "
                    "undetermined")
            issue = item.get("issue")
            if not isinstance(issue, str) or not issue.strip():
                issue = _derive_issue(reason)
                if not issue:
                    dropped.append(
                        f"verdicts[{i}] has no issue label, kept without one")
            else:
                issue = issue.strip()[:80]
            refs = item.get("report_item_refs") or []
            if not isinstance(refs, list):
                dropped.append(
                    f"verdicts[{i}] report_item_refs is not a list, "
                    "treated as empty")
                refs = []
            refs = [r for r in refs if isinstance(r, str)]
            kept_refs = [r for r in refs if r in report_ids]
            dropped_refs = [r for r in refs if r not in report_ids]
            if dropped_refs:
                dropped.append(
                    f"verdicts[{i}] cites unknown report items {dropped_refs}, refs removed")
            # A verdict whose citations are all bogus is kept with the
            # refs stripped (2026-11-23: dropping the whole verdict
            # for one mistyped id loses real findings, same failure
            # class as !5391's scope=None wipeout). Risk verdicts
            # left without any surviving ref are noted so a human
            # can see they rest on the diff alone.
            if verdict == "risk" and not kept_refs:
                dropped.append(
                    f"verdicts[{i}] risk without surviving evidence "
                    "refs, kept")
            # A carried-over risk re-reported without fresh evidence
            # (no surviving ref, no spot check on its hunk) is a
            # memory copy, not a recheck: drop it.
            if verdict == "risk" and carryover_keys and (
                    _carryover_key(hunk_ref.get("file"), issue)
                    in carryover_keys) and not kept_refs:
                checked = any(
                    (e.get("anchor") or "").startswith("hunk:")
                    and hunk_ref.get("file") in (e.get("anchor") or "")
                    and (e.get("anchor") or "").endswith(f":{key[1]}")
                    for e in self.spot_check_log)
                if not checked:
                    dropped.append(
                        f"verdicts[{i}] carried-over risk re-reported "
                        "without new evidence, dropped")
                    continue
            missing = item.get("missing")
            if verdict == "undetermined":
                if not isinstance(missing, str) or not missing:
                    missing = self._default_missing(key)
            else:
                missing = None
            verdicts.append({
                "id": f"V-{len(verdicts) + 1:03d}",
                "hunk_ref": {"file": hunk_ref["file"], "hunk": hunk_ref["hunk"],
                             "header": hunk_ref["header"],
                             "page": hunk_ref.get("page", hunk_map[key].get("page"))},
                "report_item_refs": kept_refs,
                "verdict": verdict, "scope": scope,
                "reason": reason, "issue": issue, "missing": missing,
                "undetermined_kind": "model" if verdict == "undetermined" else "",
            })
        verdicts = self._drop_redundant_not_risk(verdicts, dropped)
        for i, v in enumerate(verdicts):
            v["id"] = f"V-{i + 1:03d}"
        return verdicts, dropped

    @staticmethod
    def _drop_redundant_not_risk(verdicts, dropped):
        """Drop not_risk verdicts a hunk cannot keep.

        A hunk with a risk verdict cannot also claim not_risk, and a
        hunk needs at most one not_risk. Dropped verdicts are noted
        in `dropped` (they surface as limitations). Returns the kept
        verdicts, in input order.
        """
        risk_hunks = {(v["hunk_ref"]["file"], v["hunk_ref"]["hunk"])
                      for v in verdicts if v["verdict"] == "risk"}
        seen_not_risk = set()
        kept = []
        for v in verdicts:
            key = (v["hunk_ref"]["file"], v["hunk_ref"]["hunk"])
            if v["verdict"] == "not_risk":
                if key in risk_hunks:
                    dropped.append(
                        f"{v['id']} dropped: hunk {key[0]}:{key[1]} "
                        "already has a risk verdict")
                    continue
                if key in seen_not_risk:
                    dropped.append(
                        f"{v['id']} dropped: duplicate not_risk for hunk "
                        f"{key[0]}:{key[1]}")
                    continue
                seen_not_risk.add(key)
            kept.append(v)
        return kept

    def _default_missing(self, hunk_key):
        """Fill missing for an undetermined verdict: prefer the spot-check
        outcome for this hunk, else a plain statement."""
        for entry in reversed(self.spot_check_log):
            anchor = entry.get("anchor") or ""
            if anchor.startswith("hunk:") and anchor.endswith(f":{hunk_key[1]}") \
                    and hunk_key[0] in anchor:
                out = (entry.get("output") or "")[:200]
                return f"spot check {anchor}: {out}" if out else f"spot check {anchor}"
        return "undetermined by model"

    def _fill_gaps(self, verdicts, hunks, gap_reason):
        """One undetermined verdict per hunk the model did not judge."""
        covered = {(v["hunk_ref"]["file"], v["hunk_ref"]["hunk"]) for v in verdicts}
        notes: list[str] = []
        for h in hunks:
            key = (h["file"], h["hunk"])
            if key in covered:
                continue
            missing = gap_reason or "no verdict from model"
            verdicts.append({
                "id": f"V-{len(verdicts) + 1:03d}",
                "hunk_ref": {"file": h["file"], "hunk": h["hunk"],
                             "header": h["header"], "page": h.get("page")},
                "report_item_refs": [], "verdict": "undetermined",
                "scope": "introduced", "reason": "模型未对该 hunk 给出判断",
                "missing": missing,
                "undetermined_kind": _kind_for_gap(gap_reason),
            })
            notes.append(f"hunk {h['file']}:{h['hunk']} unjudged ({missing})")
        return verdicts, notes
