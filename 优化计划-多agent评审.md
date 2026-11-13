# mr-review-poc 多 Agent 代码评审优化计划（供 codex 评估）

> 本计划由三部分证据叠加而成：
> 1. **实际运行轨迹**：`runs/dashboard/runs/3c8de1e53dd54a74`（MR !5174，MallApp，qwen3.8-flash/dashscope/thinking off，并发 3，32 任务）。
> 2. **代码结构**：`multi_exploration.py`、`exploration_protocol.py`、`planner_input.py`、`agent_catalog.py`、`extensions/task-exploration.js`、`extensions/dispatch-exploration.js`。
> 3. **外部调研**（muse 整理，已分口径）：
>    - SWE-PRBench（350 PR 实证：8 模型仅凭 diff 检出 15–31% 人类问题，且 diff→diff+文件→全上下文单调变差）
>    - Adversarial Review（二值表决 F1 0.457；强制"不同意须引用代码证据"后 0.533）
>    - Cursor Bugbot（8 并行 pass + validator 回退到单个 fully agentic agent）
>    - agentusecases（多智能体 token 成本约单 agent 15 倍）
>    - MergeWatch（每 agent ≤2 轮、≤256KB；聚合去重"同一行同一根因"）
>    - Meta RADAR（风险分流漏斗）、Greptile（图索引先行）、Claude Find→Verify→Rank、Ellipsis 过滤流水线

---

## 背景：四项已证实的问题（来自 !5174 轨迹）

| 问题 | 运行证据 |
|---|---|
| A. Agent 1 派发过细且重叠 | 32 任务仅 5 完成；T2/T14/T15/T17/T21/T33 同 `ChatPanel.tsx`，T14/T21 同查 login→pendingSend，T3/T19/T20 同 worklets Bundle Mode，T4/T23/T30 同 `apiChatMessages.ts` |
| B. 子 Agent 长循环 / 越界取码 | T5 路由链：98 模型请求、97 工具调用（94 次 bash），AIChatPage grep 11 次、gestureEnabled 10 次，越界 ios/android/community/tests，**从未调 finish_exploration**，也从不优先用图索引 |
| C. 输出协议过重，整份重写 | T2 的 `finish_exploration` 提交 3 次：①拒"unmet 须记 limited"②拒 Schema（缺 `version/what_changed`、未知字段 `change_basis/what_affected_placeholder`）③才 accepted |
| D. 环境限制未提前告知 + 只读靠指令 | 固定 worktree 无 `node_modules`，T1/T3/T6 各自失败才记 limited；T8 的 28 次 bash 中 15 次 `cd /Users/lijing/haier/MallApp` 读原仓库 |

---

## 优化计划（按 P0→P1→P2，含证据锚点）

### P0-1 运行环境预检 + 共享限制注入
- **问题**：D。node_modules 缺失等环境事实，每个子 Agent 都要自己 bash 试探才得知，且不同任务重复自证（T1/T3/T6）。
- **改动**：`review.py` 启动创建 worktree 后做一次性环境预检，写入共享上下文，并注入**每个** worker prompt：
  - `dependency_source`：node_modules 是否存在、依赖版本是否可读
  - `index_available`：CodeGraph/Codebase Memory 索引是否就绪
  - `test_config` / `typecheck_config`：是否存在 jest/tsc 配置
  - `build_executed`：本次运行是否执行了构建
  - `allowed_checks`：本次允许的检查类型
  - `known_limits`：已知限制清单
  - 预检**只报事实**，不预先断言"因此所有依赖问题无法判断"——锁文件/配置/仓库代码仍可能闭合部分问题（呼应 codex 的边界提醒）。
- **注入点**：`multi_exploration.py` 的 `worker()`（约 255–263 行 prompt 组装处）+ `exploration_protocol.WORKER_SYSTEM`。
- **验证**：mock/小 diff 运行，断言 T1/T3/T6 类任务首轮即见 node_modules 限制、不再重复 bash 试探；记录"依赖源码不可读"首次出现轮次从 N 降到 1。
- **证据锚点**：Meta RADAR（风险分流漏斗）、Greptile（图索引先行）、codex 上一条（预检只报事实不预判）。

### P0-2 子 Agent 上下文预算（文件数 / 轮次 / 工具数上限）
- **问题**：B。T5 用 94 次 bash 无限取码；SWE-PRBench 证明"越取上下文越降检出"，且 agentusecases 提示 token 成本 15×。
- **改动**：给每个子任务设**可配置、可观测**的执行边界，触界时**保留部分结果 + 明确标受限**（绝不伪装成"完整/无问题"）：
  - `max_tool_calls`：单任务工具调用上限（参考 MergeWatch ≤2 轮、≤256KB）
  - `max_context_files`：每任务最多读取 N 个 diff 外文件
  - `max_search_rounds`：同一符号连续 grep 检索的轮次上限
  - `no_progress_stop`：连续 N 次查询未获得新证据时提醒收束
  - 现已有 900s 时间预算 + 80% warning（`task-exploration.js` warningMs），本项补齐工具/上下文维度。
- **注入点**：`extensions/task-exploration.js`（`warning` 定时器旁加预算计数器）+ `multi_exploration.py`（把上限写入 `MR_TASK_*` env）+ 启动参数。
- **验证**：用 T5 轨迹回放，断言工具调用从 97 收敛到预算内，且结论保留已查事实 + 未闭合范围。
- **证据锚点**：SWE-PRBench（全上下文降检出）、MergeWatch（≤2 轮/256KB）、agentusecases（15× 成本）、Cursor Bugbot（agentic 循环有上限收益）。

### P0-3 保守去重：粒度=同一待查问题，不是同文件
- **问题**：A。现 `possible_duplicate_task_ids` 只是提示（`multi_exploration.py` 约 310–312 行），只按 direction+diff 引用重叠计算，无约束。
- **改动**：把 `possible_duplicate_task_ids` 从"提示"升级为运行器侧三段判定，但**绝不静默拦截**：
  - **明确相同**（同一待查问题/同一线索 ID）→ 复用已有任务 / 并入聚合影响链，不重复派发
  - **可能相关**（共享文件/符号/证据但问题不同）→ 提示可能重复，允许派发或加入同一工作单元，**保留**
  - **无法判断** → 保留，不静默删除
  - **判定粒度是"同一待查问题"，绝不用"同文件/同风险"合并**（同 `useChatController.ts` 的"页面卸载丢失 / SSE 不重置 / 会话切换写错"是三个问题，不可合并）。
- **注入点**：`multi_exploration.py` 派发 handler（300–319 行）+ `task_errors`（62–101 行）。
- **验证**：!5174 固定快照对照历史结果，重点断言 useChatController / ChatPanel 的同文件多风险**未被误并**；明确相同者未重复派发。
- **证据锚点**：MergeWatch（同一行同一根因去重）、Claude Verify（逐条核对）、codex 上一条（同文件不同问题不可合并）。

### P1-1 结果按条提交，运行器组装
- **问题**：C。worker 输出是一份大对象（`summary`+`findings[]`+`resolution` 三态+`unconfirmed_risks`+`questions`+`clue_results`），且 `worker_errors`（`exploration_protocol.py` 116–142 行）做**整份级自洽校验**：`unmet→limited`、`confirmed→有 finding`、`ruled_out→无 finding`、`evidence_ids 必须对上已交付证据`。任一条错即整份重写。
- **改动**：子 Agent **按条提交**事实/发现/未闭合项；每条只要求该条必要字段；运行器补任务 ID、来源、方向、最终报告结构；某条格式错只反馈该条，不要求重写其余。
  ```
  Agent 调用：record_finding({位置, 事实, 可能影响, 不确定项})
  运行器：生成 ID、关联任务/线索、保存证据原文、返回"已记录 F-03"
  ```
  - **写盘是手段，不是核心**。核心是降低单次提交的内容与校验范围（对齐 codex 的纠正）。
  - 保留"疑似重复不静默删、预算到期标受限、异议须带代码证据"边界（Adversarial Review）。
- **注入点**：`extensions/task-exploration.js` 的 `finish_exploration`（92–99 行）改造 / 新增 `record_finding` 工具；`exploration_protocol.schema()` 与 `worker_errors` 同步改为按条校验。
- **验证**：用 T2 轨迹回放，断言提交次数从 3 降到 1，且单条字段错不触发整份重写。
- **证据锚点**：Claude Find→Verify→Rank、Ellipsis 过滤流水线、codex 上一条（按条提交）。

### P1-2 结论必须带证据（防退化成纯字段）
- **问题**：findings 强制 `trigger/adverse_impact/change_origin/evidence_ids`，但要防止"只填字段不填证据"。
- **改动**：`worker_errors` 校验 `findings` 的 `evidence_ids` 必须引用实际已交付证据（现已做，第 140–141 行），并校验 `trigger/adverse_impact` 非纯模板字符串；`resolution` 三态必须与 evidence 自洽。
- **注入点**：`exploration_protocol.py`。
- **验证**：mock 用例断言"无证据的 finding"被拒、"带证据的 finding"通过。
- **证据锚点**：Adversarial Review（不同意须引用代码证据）。

### P2 预算/受限结果的诚实标记
- **问题**：B 的副产物——预算到期若伪装成"完整"，会误导人工判断。
- **改动**：任何受限/中断任务的结论必须显式带 `status: limited` + `unmet_conditions` + 开放问题，最终 `review.json` 的 `limitations` 明确记录"调查受限"，绝不写成"未发现问题"。
- **注入点**：`multi_exploration.py` 输出组装（424–464 行）。
- **验证**：断言受限任务不产生空 findings 伪装完整。
- **证据锚点**：Meta RADAR 漏斗、Claude（检查状态永不判失败）。

---

## 反例/风险（必须让 codex 评估）

1. **不要为多而多**：Cursor Bugbot 从 8 并行回退到单 agent（agentic 循环收益最大）；agentusecases 提示 15× 成本。→ 每派一个子 Agent，都要能回答"它是否真的需要隔离上下文"。**优化后先跑单 agent 基线对照**。
2. **上下文收紧可能漏检**：SWE-PRBench 证明"全上下文降检出"，但也意味着"收紧上下文"可能漏跨文件关系。→ 预算参数必须先由 !5174 历史调参，**不能拍脑袋设数字**；每档都用同一固定快照 A/B 验证覆盖率不掉。
3. **去重过度会漏检**：同文件不同问题合并即漏检。→ 严格按"同一待查问题"粒度，无法判断一律保留。
4. **按条提交增大交互轮次**：record_finding 逐条调用可能增加往返。→ 平衡点：允许一次批量提交多条，但校验与反馈仍按条。
5. **预检只报事实**：不能预判"依赖问题都不可判断"；锁文件/配置/代码仍可能闭合部分问题。
6. **字段可选化牵协议**：若同时"简化派发字段"，需同步改 `dispatch-exploration.js` 参数与 `task_errors` 校验，避免运行器/模型协议错位。

---

## 建议验证顺序（用同一固定快照，mock → 真实）

1. P0-1 + P0-2 先做（改动集中、证据最硬、立刻消掉 T1/T3/T6 重复自证 与 T5 越界）。
2. mock + 小 diff 验证两项目标指标：node_modules 限制首轮可见、T5 工具调用收敛。
3. !5174 固定快照 A/B：对比收紧前后 coverage 检出，确认不掉。
4. 再进 P0-3（去重）与 P1（按条提交、证据校验），每一步都独立验证。
5. 最后评估单 agent 基线，确认多 Agent 相对单 Agent 的真实增量。

---

## 关键文件与行号（供 codex 快速核对）

- `multi_exploration.py`：派发 handler 300–319、`task_errors` 62–101、`worker()` prompt 组装 248–268、输出组装 424–464
- `exploration_protocol.py`：`WORKER_SYSTEM` 7–19、`schema()` 22–41、`worker_errors` 116–142
- `planner_input.py`：`SYSTEM_PROMPT` 9–13、`prepare()` 16–75
- `agent_catalog.py`：`ROLE_DEFAULTS` 22–31、`COMMON_POLICY` 32
- `extensions/task-exploration.js`：warning 预算 20–27、`finish_exploration` 92–99
- `extensions/dispatch-exploration.js`：`dispatch_exploration` 60–89 参数定义
- 运行证据：`runs/dashboard/runs/3c8de1e53dd54a74/`（exploration-progress.json / agent-task-*.events.jsonl / *.phase.json）