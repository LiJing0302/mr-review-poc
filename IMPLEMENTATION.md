# 理想方案实现说明（review-4）

协议：`review-4-fact-engine`，schema 版本 `4.0.0`。
架构文档：`ARCHITECTURE-IDEAL-20261113.md`。
本文件是实现层面的说明：模块布局、接口、关键决策、测试策略、落地顺序。

## 0. 与现有实现的关系

- **复用（基础设施，非被推翻的架构）：**`planner_input.prepare()`（diff 解析与分页）、`runtime.write_json`/`digest`/`now`（原子写、摘要、时间）。这些是纯函数，与多 agent 架构无关。
- **不复用（被推翻的机制）：**`multi_exploration.py`（多 agent 探索）、`task_evidence.py`（EvidenceStore）、`verify_review.py`（worker 校验）、`exploration_protocol.py`、`extensions/*`（Pi 扩展与 MCP 接线）、`clue_aggregation.py`/`risk_aggregation.py`（worker 聚合）。新包 `review4/` 不 import 它们。
- **替换：**`review.py` 的入口由 `review4/run.py` 替代（新 CLI，见 §5）；`review_eval.py` 由 `review4/eval.py` 替代（两层评测，见 §4）；`review.json` 的 schema 变了（见 §2），工作台需在 Phase 4 适配新 schema。
- **模型调用不经过 Pi。**评审员由运行器直接调模型 API 做 tool loop（见 §3）。Pi 是开发工具，不是流水线组件。模型接入（网关、凭据、models.json 配置格式）不变。

## 1. 模块布局

```
review4/
  __init__.py          # 协议名、版本
  schemas.py           # ImpactReport / Review / RunRecord（dataclass + 校验）
  diffparse.py         # diff 解析 + hunk 台账（wrap planner_input.prepare）
  snapshot.py          # worktree 冻结 + 预检
  fact_engine.py       # FactEngine.retrieve()：唯一检索入口
  modules/
    __init__.py        # 模块注册表
    base.py            # ModuleResult、ModuleContext、共享解析
    ast_changes.py     # 模块 1：AST 变更清单
    typecheck.py       # 模块 2：tsc 类型断裂点
    lint.py            # 模块 3：ESLint 改动行（Phase 3）
    impact_graph.py    # 模块 4：影响图（CodeGraph CLI）
    state_flow.py      # 模块 5：状态读写清单（Phase 3）
    routes_keys.py     # 模块 7：路由表与字符串键对照（Phase 3）
    build_facts.py     # 模块 8：模块与构建事实（Phase 3）
    test_mapping.py    # 模块 9：测试映射（codegraph affected）
  rules/
    __init__.py
    engine.py          # 规则引擎（加载三级作用域规则，跑 ast-grep）
    builtin/           # 起始规则集（从 agent_definitions 与 MallApp 约定提炼）
  report.py            # 报告生成：排序、token 预算装包、分页、未知清单
  model_adapter.py     # 读 models.json；openai-completions + openai-responses；mock 模式
  reviewer.py          # 评审员：prompt + tool loop + 定点核对 + 预算
  assembler.py         # 去重、引用校验、归属校验、完整性检查、写 review.json
  eval.py              # 两层评测：事实召回 + 判断准确率；图准确率；放行门
  trigger.py           # 触发器：CLI（--repo/--base/--head/--diff）；jihulab 拉 MR 是后续项
  runner.py            # 运行器：按顺序调各段、执行预算、写 run.json
  registry.py          # 运行登记：每运行一个目录 + status.json（dashboard 数据源）
  gate.py              # 人工审批关卡：prompt bundle + decision 轮询（评审单元模型）
  serve.py             # 本地 dashboard 服务（stdlib http.server + JSON API）
  mrcreate.py          # dashboard 创建评审：SHA 提取校验 + git 算 base/head
  dashboard_ui/        # dashboard 单页 UI（中文、浅色扁平、零外部依赖）
  run.py               # CLI 入口：review4 run ...
tests/
  test_review4_*.py    # unittest，python3 -m unittest discover -s tests -p "test_review4_*.py"
  fixtures/
    tiny_repo/         # 合成 TS 夹具仓库（Fact Engine 测试用；含 package.json、tsconfig、若干源文件与测试）
    mr_5174_review_cases.json  # 扩展版：每 case 加 facts[]（草稿，待人工确认）与 expected_verdict（草稿）
```

## 2. 数据契约（见 review4/schemas.py）

- **ImpactReport**：header（snapshot_sha、diff_sha、base_sha、head_sha、engine_version、module_versions、generated_at、partial）；items[]（id、module、kind、file、line、symbol、summary、source、confidence[confirmed/heuristic]、cost_tokens）；unknown[]（id、category、description、affected_files、affected_symbols、impact_estimate[low/medium/high]）；limitations[]；stats（每模块 status/ms/items）。
- **Review**（review.json）：header（snapshot_sha、diff_sha、report_sha、partial）；verdicts[]（id、hunk_ref{file,hunk,header,page}、report_item_refs[]、verdict[risk/not_risk/undetermined]、scope[introduced/triggered/expanded/preexisting_unaffected/out_of_scope]、reason、missing）；limitations[]；stats（model_requests、tokens_in/out、duration_ms、spot_checks_used）。
- **RunRecord**（run.json）：run_id、started_at、ended_at、snapshot、stages[]（name/status/ms）、fact_queries[]（module/query/rows/ms）、model_requests[]、spot_checks[]、verification{}。跑完冻结。
- **模块接口：**`ModuleResult(module, status[done/skipped/failed/unknown], items[], unknown[], ms, error)`；`ModuleContext(snapshot_dir, diff, shared, rules, config, log)`。`shared` 是只建一次的 AST/符号表。
- **事实匹配（评测用）：**标注的事实是 pattern（module、file、symbol、kind）；评测检查报告里是否存在匹配的 item。pattern 由人工精修，见 §4。

## 3. 关键决策（与 v3/现有实现不同的地方）

1. **评审员不经过 Pi。**运行器直接调模型 API 做 tool loop。理由：评审员只要 1 个工具（定点核对的读文件/rg），且预算执行与核对代执行必须由运行器控制；经 Pi 要多一层扩展与 MCP 接线，且 Pi 的工具面不受运行器硬约束。模型接入（网关、凭据、models.json）不变。
2. **评审员的工具面只有 1 个。**定点核对（读文件/rg，≤10 次，必须锚定未知清单条目或 hunk，不许调图、不许调搜索）。证据事先按 hunk 附好，不再分页取页（2026-11-17，见 §12）。其余一切由事实引擎算好。
3. **报告 token 预算起始值 30k，估计方法 chars/3（保守），可校准。**超预算只记账打 over_budget、不截断；2026-11-17 起报告不再分页。
4. **Phase 1 只做 5 个模块**（AST 清单、tsc、影响图、测试映射、未知清单扫描）；其余模块以“skipped（Phase 3）”状态占位，报告如实列出，不假装已算。
5. **图查询走 CodeGraph CLI，不走 MCP。**`query/callers/callees/impact/affected --json`。MCP 是给模型用的接口，事实引擎是程序。
6. **规则引擎用 ast-grep。**规则是结构模式 + 简单断言，三级作用域，全局 → 团队 → 仓库，仓库覆盖团队，团队覆盖全局。
7. **评测的事实匹配是 pattern 匹配，不是字符串匹配。**不许用字符串包含去判“事实在不在”，那是旧 eval 明确不做的事。

## 4. 评测（Phase 0 先行）

- **标注 schema（扩展版 fixture）：**每 case 有 `facts[]`（每 fact：id、module、file、symbol、kind、description）与 `expected_verdict`（verdict + scope，草稿）。`expected`（自然语言期望）保留，作为人工阅读的依据。
- **事实召回 = 报告里匹配到的 facts / 标注 facts 总数。**匹配按 pattern（module、file、symbol、kind）。二值，不许模糊匹配。
- **判断准确率 = 评审员 verdict 与 expected_verdict 一致的 cases / 已判断的 cases。**`undetermined` 单独计，不算对也不算错。
- **图准确率（Phase 4）：**对编译器生成的调用图（tsc/编译器 API 或 scip）量精确率/召回率。
- **放行门（Phase 4）：**事实引擎或评审员的任何改动，先在标注集上 A/B 对照，改善须超过 95% bootstrap 区间，否则不合入。
- **!5174 的 facts 是草稿。**真实 diff 在用户本机 runs/ 里，本机没有；facts 从 `expected` 文本提炼，标为 draft，待用户对照真实 diff 确认。评测代码本身是完整的，跑起来就有数；数的可信度取决于标注质量。

## 5. 触发与部署

- **触发器（Phase 4）：**`review4 run --repo <path> --base <sha> --head <sha> [--diff <file>] [--mr-description <file>] --provider <p> --model <m> --output-dir <dir>`。`--diff` 给定则直接用它，不跑 git diff。jihulab API 拉 MR（取 base/head SHA 与描述）是后续项，需 jihulab 凭据，本机没有，不在本期做。
- **部署（Phase 4）：**Dockerfile（python:3.12-slim + node；装 codegraph、typescript、eslint、ast-grep）。容器内只读仓库、无外网（模型调用走宿主网关或容器内网关配置）。本机能验证 Dockerfile 语法与镜像构建（若有 docker），不能验证服务器部署。
- **工作台：**Phase 4 适配新 review.json（verdicts 渲染）。本期不改 dashboard。

## 6. 测试策略

- **unittest（stdlib），不引入新依赖。**核心包只用 Python 标准库；外部工具（tsc、eslint、codegraph、ast-grep、git）走 subprocess。
- **夹具仓库 `tests/fixtures/tiny_repo/`：**合成 TS 仓库（组件、store、路由、测试各一两个文件 + package.json + tsconfig + eslint 配置），是 git 仓库（供快照测试用）。Fact Engine 的模块测试都跑它。
- **模型测试用 mock provider：**沿用 test_pipeline.py 的模式（本地 HTTP server 模拟 provider），不调真实 API（本机无 key）。
- **每模块有测试；每阶段有验收（见 ARCHITECTURE-IDEAL §11）。**
- **本机可验证：**schema 校验、diff 解析、报告生成、组装校验、评测计算、规则引擎、触发器 CLI（用夹具仓库）、Fact Engine 模块（用夹具仓库 + 本机装的 tsc/eslint/codegraph/ast-grep）。
- **需 Mac 验证（本机没有）：**Pi 不相关（已不用）；真实 MallApp 仓库上的运行；真实模型（DeepSeek/Qwen/gpt）的评审员输出；!5174/!5262 复现（diff 在用户本机 runs/）；容器部署到服务器。


## 7. 落地顺序（与 ARCHITECTURE-IDEAL §11 一致）

- Phase 0：评测适配器 + !5174 标注（草稿 facts）→ 验收：一次漏报能定位到“报告缺事实”还是“判错了”。
- Phase 1：事实引擎最小可用（5 模块 + 报告生成）→ 验收：!5174 上事实召回可算；报告有界；召回 <70% 停下重想。
- Phase 2：评审员 + 组装校验 + !5262 复现 → 验收：无关问题判 out_of_scope；逐 hunk 覆盖可查。
- Phase 3：规则引擎 + 剩余模块 + 排序信号回放校准 → 验收：排序信号有数字。
- Phase 4：图准确率基准 + 放行门 + 触发器 CLI + 容器部署 + 工作台适配 → 验收：隔离（模型无仓库访问权限）与触发器可用。

## 8. 集成接线（2026-11-13 已落地）

- **规则引擎接入事实引擎**：`FactEngine.retrieve()` 在注册表模块跑完后调
  `run_rules_module(worktree, changed_files, rules_dir)`，结果记为 `rules`
  模块（stats 有 `rules`，items 参与统一 R-xxx 编号与排序；`rules` 不是
  Phase 1 模块，不影响 `partial`；失败/跳过记入 limitations）。项目规则
  目录默认 `<快照>/.review/rules`（存在时），否则只用内置规则。
- **Runner 支持两种快照**：默认仍是 git archive 的 manifest dict（兼容旧
  测试）；`real_snapshot_fn` 用 `review4.snapshot.create_snapshot` 建真实
  worktree，返回 Snapshot 对象，Runner 转 manifest 记 run.json，跑完调
  `remove_snapshot` 清理（worktree 注册不残留）。引擎收到的是 Snapshot
  对象，旧 fake 仍收到 dict。
- **评审员按次接线**：Runner 在评审员阶段前按本次 snapshot 设置
  `reviewer.spot_check`（`run_spot_check`：路径禁出快照，read/rg 输出各
  截断 4000 字符，rg 最多 50 行；rg 不可用时回落 grep）。取页接线已删
  除（2026-11-17，证据按 hunk 预附，见 §12）。
- **Assembler 传 hunk 台账**：Runner 把 `packet.hunk_refs()` 传给
  `assembler.assemble(report, review, hunk_refs)`（不支持该参数的旧 fake
  仍按两参调用），完整性检查真正跑起来；`Assembler` 对象包装见
  `review4/assembler.py`。
- **触发器自动构建真实组件**：`run_review()` 未注入组件时调
  `build_components(provider, model, models_config, rules_dir)` 生成
  FactEngine + ModelAdapter/Reviewer + Assembler + 真实快照；CLI 新增
  `--models-config`（默认 `examples/models.json`）、`--rules-dir`。
  注入 fake 时不读 models 配置。
- **与 main 同步**：分支基点为 main 当前 HEAD（2026-11-13 09:48 CST
  `9584ded`，在拉取基点 `8c45edf` 之后的新提交，主要改了
  planner_input/runtime/review_eval）；本地已同步这三个文件及新增的
  `model_capabilities.json`，review4 全量测试在其上通过。`planner_input`
  新版给 hunk 加了 `id`、给 packet 加了 `limitations`，`prepare()` 返回
  是超集，`diffparse` 不受影响。

## 9. 临时目录：大盘 scratch（2026-11-13 Qodo 先导教训）

- **问题**：`tempfile` 默认走 `/tmp`，本沙箱 `/tmp` 是 512MB tmpfs；
  cal-2 的快照 worktree + 其内 codegraph 索引（`.codegraph/codegraph.db`）
  把它写满，`impact_graph` 报 `database or disk is full`。
- **修法**（`review4/scratch.py`，唯一决策点）：快照 worktree
  （`snapshot.create_snapshot`）、Runner 的 snapshot tempdir、ast_changes
  的 base 文件副本、以及运行期间子进程的 `TMPDIR`，全部钉到
  `scratch_root()`：默认 `~/.cache/review4/scratch`（本机 /home 有 135G
  空闲），环境变量 `REVIEW4_SCRATCH_DIR` 可覆盖。Runner 在开跑前用
  `require_scratch_space()`（默认至少 1GB 空闲）快速失败并给出可操作的
  报错，跑完恢复调用方的 `TMPDIR`；scratch 目录与开跑时空闲字节记入
  run.json 的 `verification.scratch`。
- **不改**：`benchmark/qodo/run_one_pr.py` 的仓库构建目录本就在
  `benchmark/qodo/runs/`（大盘），无需动；codegraph 索引位置不变（仍在
  快照内），只是快照本身换了地方。
## 10. 管理平台：运行登记 + 人工审批关卡 + 本地 dashboard（2026-11-13）

背景：大 MR 上评审员会失败（1450 hunk 提前交卷、121 hunk 全部 120 秒
超时），事实引擎正常。用户要能看到正在运行的项目、流水线各节点，
并在进 AI review 前人工确认 prompt 与上下文。Hunk 分批是另一个
todo，本节不做分批。

- **运行登记（`review4/registry.py`）**：每次运行在 runs 根目录
  （默认 `~/.cache/review4/runs/<run_id>/`，环境变量
  `REVIEW4_RUNS_DIR` 可覆盖）下建自己的目录；Runner 在每个阶段
  开始/结束、diff 解析后更新 `status.json`（run_id、base/head、
  当前阶段、各阶段状态与耗时、hunk 总数与文件数、每 hunk 的文件与
  大小、评审单元）。`--output-dir` 的三个产物写法不变。登记是纯
  观测：Runner 里所有登记调用都是 best-effort，写失败不影响评审。
- **评审单元（unit）**：关卡的数据模型按评审单元设计。今天一个运
  行只有一个单元（`unit-1`，kind `full` = 整个 MR）；Hunk 分批后每
  个 batch 也是一个单元（kind `batch`），各自有自己的 hunk 清单与
  审批目录，registry/gate/serve 不用改形状。
- **人工审批关卡（`review4/gate.py`，`--require-approval`）**：开启
  后，Runner 在评审员阶段前停下：用评审员自己的 `build_prompt`
  生成要发给 AI 的完整 prompt bundle，写到
  `<run_dir>/gate/<unit_id>/prompt_bundle.json`（内容：instructions
  全文、diff、报告第 1 页条目、未知清单、hunk 清单与大小、各部分
  字符数/token 估算、模型与 provider、工具定义），`status.json` =
  waiting_approval，然后每 2 秒轮询 `decision.json`。approved 继续
  跑评审员；rejected 干净结束（返回 `(None, run_record)`，写
  report.json + run.json，不写 review.json、不调模型，登记状态为
  rejected）；无限等待，Ctrl-C 可中断。写盘前 `scrub_bundle` 会把
  适配器 key 等密钥材料从 bundle 副本里涂黑并记数（prompt 本来就
  不含 key）。
- **本地 dashboard（`review4/serve.py` + `review4/dashboard_ui/index.html`）**：
  只用标准库 `http.server`，绑 `127.0.0.1`，默认端口 8766。
  UI 是单页中文浅色扁平页面，零构建、零外部 CDN（离线可用），3 秒
  自动刷新。运行列表（运行中/等待审批/已完成/失败/已拒绝）；单个
  运行的流水线视图：快照 → diff → 事实引擎 → hunk 块（列出各 hunk
  与大小）→ 审批关卡 → AI 评审 → 组装，各节点显示状态与耗时；审批
  视图展示 prompt 全文与各部分 token 数/大小，附批准/拒绝按钮。
  JSON API：`GET /api/runs`、`GET /api/runs/<id>`、
  `GET /api/runs/<id>/gate`、`POST /api/runs/<id>/gate/approve|reject`、
  `GET /api/runs/<id>/log`（runner.log 最近 200 行）。
- **创建评审入口（`review4/mrcreate.py` + `POST /api/runs`）**：dashboard
  列表页的“新建评审”表单只要一个 merge SHA（把 “merge xxx into
  xxxx …” 整句粘进来也行，取第一个 40 位十六进制串），后端用 git
  自动算 base/head：head = `<merge>^2`，base =
  `merge-base <merge>^1 <merge>^2`（已确认的已合入 MR 取法）；该提交
  不是合并提交时返回明确错误并提示改用 base+head 模式（表单并列提
  供）。创建后后端以后台子进程启动评审（`sys.executable -m review4.run
  run … --run-id <run_id>`，stdout/stderr 写到该 run 目录的
  `runner.log`），接口立即返回 run_id；运行先以“starting”（启动中）
  预登记在 registry 里（`create_run` 遇已存在记录时合并 meta、不覆
  盖状态；Runner 启动后把状态翻为 running），产物 report.json /
  review.json / run.json 写到该 run 自己的登记目录下、每运行独立，
  CLI 的 `--output-dir` 行为不变。仓库默认 `/Users/lijing/haier/MallApp`，
  serve 启动参数 `--repo` 可改（表单显示、可改）；provider/model 表单
  可改，默认 suoxie / gpt-6.1-terra。子进程异常退出且状态仍为 starting
  时，dashboard 的 watcher 线程把该运行标为失败（见 runner.log）。
- **审批关卡可开可关**：创建表单上的开关“人工审批（进 AI review 前
  暂停确认）”，默认开。开时启动命令带 `--require-approval`（走已有
  gate 流程）；关时不带，一路跑完。开关状态记在 status.json 的
  `require_approval` 里，运行详情展示（开启/关闭），流水线里的审批
  关卡节点也据此显示“将启用”或“已关闭”。
- **AI 评审结论可视化（`GET /api/runs/<id>/review`）**：详情页“AI
  评审结论”区块读 review.json：汇总卡片（风险 / 无风险 / 未判定三
  个数，risk>0 时红色醒目）、limitations 非空时在顶部单独提示（前
  3 条展开、其余折叠；模型超时致未判定一眼可见）、verdict 清单默认
  按 risk → 未判定 → 无风险排序、可按 verdict 筛选（全部 / 风险 /
  无风险 / 未判定），每条显示文件 + hunk header、verdict 徽标、
  reason、missing（未判定原因）与引用的报告条目 id；附 stats（模型
  调用次数、耗时、定点核对次数）。列表页每行显示结论计数（“1 风险 ·
  3 通过 · 0 未判定”，无结论显示“—”）。接口读不到 review.json 时
  返回 available=false（200，不报错）；CLI 运行的 review.json 若在
  status.json 记录的 --output-dir 里，也能读到。评审员判断逻辑、
  事实引擎、gate、创建入口均未动。
- **测试**：`tests/test_review4_registry.py`（10 个）、
  `tests/test_review4_gate.py`（14 个，含关卡批准/拒绝的 Runner 端
  到端）、`tests/test_review4_serve.py`（6 个，线程内起服务 +
  http.client）、`tests/test_review4_create.py`（SHA 解析与提取、
  base/head 推导、创建接口、关卡开关透传）、
  `tests/test_review4_review_api.py`（review 接口：有结论、无
  review.json、损坏的 review.json、CLI output-dir 回退、列表结论
  计数；fixture review.json，无模型调用）。全量 234 个通过（基线
  227 + 新增 7）。
- **Mac 上跑**（python3.12）：
  - 测试：`python3.12 -m pytest tests/test_review4_*.py -q`
    （无 pytest 时用 `python3.12 -m unittest discover -s tests -p "test_review4_*.py"`，
    测试本身是 stdlib unittest 风格，零新增依赖）
  - dashboard：`python3.12 -m review4.serve --port 8766`，打开
    http://127.0.0.1:8766（`--repo` 可改默认仓库；另需在启动 serve
    的 shell 里 export 好模型 key，例如 SUOXIE_API_KEY，子进程会继承）
  - 在 dashboard 上新建评审：列表页“新建评审”粘贴 merge SHA（整句
    也行），仓库/provider/model 可改，人工审批开关默认开；点“创建评
    审”后运行出现在列表里（先“启动中”），审批开时到关卡会停下等你点
    批准；产物 report.json / review.json / run.json 写到该运行自己的
    登记目录下。带关卡的评审：在评审命令上加 `--require-approval`，例如
    `python3.12 -m review4.run run --repo /Users/lijing/haier/MallApp --base <base> --head <head> --provider suoxie --model gpt-6.1-terra --output-dir /Users/lijing/review4-out --require-approval`
    （运行时 dashboard 里会出现等待审批的运行，点批准后继续）
- **已知限制**：关卡只拦评审员阶段这一处；事实引擎跑完才到关卡，
  引擎本身的耗时省不掉。`--require-approval` 下运行会一直等到有人
  在 dashboard 点批准/拒绝（或 Ctrl-C）；不要对无人值守的批量任务
  开这个选项。Dashboard 只绑本机回环地址，不做鉴权，不要把它暴露
  到公网。创建入口现在会校验已知 provider（内置与自定义）的 key：
  没设时直接返回中文 400，不建运行；只有未知 provider 仍直通，评审
  子进程启动后很快失败，watcher 把运行标为失败，runner.log 里有明
  确报错。serve 重启不会杀掉已在跑的评审子进程（子进程继续跑，登记状态照
  常更新）。

- **模型切换（2026-11-13，`review4/custom_models.py` + serve `/api/models`）**：
  创建表单上的 provider/model 文本框改成下拉选择，列出 models.json
  里的内置 provider（provider 名 + 模型名，分“内置 / 自定义”两组），
  默认 suoxie / gpt-6.1-terra；下拉末尾是“＋ 自定义模型…”。
  选它后表单展开 base_url、模型名、接口类型（completions / responses，
  默认 completions）、key（password 输入框）与“或环境变量名”两个输入。
  - **key 安全红线**：key 只保存在 serve 进程内存里（provider_id →
    key 的字典），绝不写盘、绝不写日志、绝不进 repo、绝不进 prompt
    bundle、绝不出现在任何接口返回值里。自定义模型的非密钥配置
    （provider 名、base_url、模型名、接口类型、环境变量名）持久化到
    runs 根目录的父级 `custom_models.json`（默认
    `~/.cache/review4/custom_models.json`，`--runs-dir` 覆盖时跟着走），
    provider id 由模型名派生为 `custom-<slug>`，冲突加 `-2`/`-3`。
    服务重启后自定义模型列表还在，但内存 key 丢了，要重新输入（或走
    环境变量）。
  - **key 的两种来源**：填 key 走内存；填环境变量名则启动评审时从
    serve 进程的环境里读该变量。两者都没给，添加/创建时返回中文 400。
    评审子进程启动时 key 只通过子进程环境变量传过去（`env_extra`），
    不写命令行参数、不写配置文件。
  - **配置合并**：用自定义模型创建评审时，后端生成合并后的 models 配
    置（models.json 内容 + 该自定义 provider，apiKey 只写环境变量引用
    如 `$REVIEW4_CUSTOM_KEY_<provider_id>`），写到该 run 自己的登记
    目录 `models.json`（临时文件，不进仓库），启动命令加
    `--models-config` 指向它。已有 provider 走原有 models.json，不变。
    未知 provider 仍直通（runner 之后再失败）。内置 provider 的 key
    检查与覆盖后合并配置见下一条“内置模型编辑”。
  - **模型管理**：dashboard 上“模型”区域列出全部 provider（内置 +
    自定义，含接口、base_url、key 状态）；自定义的可删除（删配置，内
    存里的 key 一并清掉），内置的不能删（400）。key 丢了的自定义模型
    在创建评审时会出现补填 key 的输入框（走创建接口的 inline key）。
  - **gate bundle**：trigger 的 `model_info` 补了 `base_url`（从真实
    reviewer 的 adapter config 取），bundle 里只显示 provider 名、
    base_url、模型名，绝不含 key。
  - **测试**：`tests/test_review4_custom_models.py`（27 个：store 层
    14 个——key 内存存储/重启丢失/删除清除、配置合并只含 $VAR 引用、
    校验、provider id 派生与冲突；接口层 11 个——模型列表/添加/删除、
    创建接口用自定义模型时启动命令含 `--models-config` 且不含 key、
    key 只出现在子进程环境里、环境变量来源、重启后 inline key、未知
    provider 直通、API 永不回显 key；trigger/gate 层 2 个——
    build_components 的 base_url、gate bundle 显示 base_url 不含 key）。
    全量 261 个通过（基线 234 + 新增 27）。
  - **已知限制**：自定义模型目前一个 provider 只能挂一个模型；要加
    第二个同 base_url 的模型会得到另一个 `custom-<slug>` provider。
    环境变量来源要求变量在启动 serve 的 shell 里已 export（dashboard
    上只填变量名，不替你设值）。删除自定义模型不影响已在跑的评审子
    进程（它手里已有合并配置与环境 key）。
- **内置模型编辑（2026-11-13，`review4/custom_models.py` 覆盖记录 + serve
  `PUT /api/models/<provider>` / `POST /api/models/<provider>/reset`）**：
  模型列表每一行（内置的也有）都有“编辑”按钮，表单预填当前生效值
  （base_url、模型名、接口类型、key、环境变量名），每项旁标内置默认
  值、被覆盖过的项打“已覆盖”标记；key 是 password 输入框，空着表示
  不改。编辑内置 provider 时非密钥字段以“覆盖记录”存到同一个
  `custom_models.json` 的 `overrides` 区（只存与内置默认值不同的字段），
  **绝不改写 examples/models.json 或仓库里的任何文件**；编辑自定义模型
  时直接改它自己的存储记录。`GET /api/models` 返回每个 provider 的生
  效值、哪些字段被覆盖过、内置默认值、key 状态。被编辑过的内置行有
  “恢复默认”按钮：清掉覆盖记录和内存 key，回到 models.json 原值。
  key 照旧只进 serve 进程内存（优先级：内存 key > 环境变量，名字取
  覆盖记录或 models.json 默认）；服务重启后内存 key 丢失，创建评审时
  出现补填 key 的输入框（内置模型也一样）。创建评审时内置 provider
  也要过 key 检查：没有可用 key 返回中文 400，不再让 runner 之后再
  失败；被覆盖过的内置 provider 走与自定义模型相同的合并配置机制
  （合并配置写到 run 登记目录，apiKey 只写 `$REVIEW4_CUSTOM_KEY_<id>`
  这类引用，key 只通过子进程环境变量传），没被覆盖过的走原有
  models.json。模型条目改动时保留原有模型项的 maxTokens /
  contextWindow 等附加字段，新增模型 id 得到普通条目。
  - **测试**：`tests/test_review4_model_edit.py`（27 个：store 层 12
    个——覆盖合并、模型条目字段保留、只存与默认值不同的字段、恢复默
    认、内置 key 内存存储与重启丢失、环境变量来源、合并配置只含 $VAR
    引用、自定义编辑；接口层 15 个——列表生效值与覆盖标记、编辑内置/
    自定义、恢复默认、创建时内置无 key 报错/有 key 直通/覆盖后走合并
    配置、API 永不回显 key、首页含编辑 UI）。受影响的旧测试
    （custom_models、serve、create、review_api、trigger）共 105 个通
    过；按用户要求没跑集成测试和全量测试。改动中修过 3 处实现 bug：
    一次编辑辅助函数吃掉了 `load_base_config` 的定义行、一次覆盖记录
    写回漏了、一次 `updated_at` 导致空覆盖记录删不掉；另把旧 create
    测试改成自带假 SUOXIE_API_KEY（新 key 检查是任务要求的预期行为）。
- **思考模式开关（2026-11-16，dashscope qwen 模型）**：`examples/models.json`
  里三个 qwen 模型默认 `"samplingParams": {"enable_thinking": false}`（默认
  关闭）；适配器本来就会把 samplingParams 顶层合并进 completions 请求体
  （`_call_completions` 的 setdefault），不用改适配器。实测依据：通用域名上
  带 `stream:false` + `max_tokens` 的体 + `enable_thinking:false` 返回 200、
  usage 只有 text_tokens、无 reasoning_tokens、服务端 954ms；之前不带
  stream/max_tokens 的体全被拒（"Required body invalid"），二分证明是体里缺
  这两个字段、不是代理/HTTP 版本问题。控制台模型编辑里加了“思考模式”复选框
  （只对声明了 `samplingParams.enable_thinking` 的模型显示，即 dashscope 三
  个 qwen）；开关是 provider 级覆盖字段 `"thinking"`，只写进
  `custom_models.json` 的 overrides、与默认值相同自动剪掉、“恢复默认”清掉，
  只对声明了该开关的模型生效；模型列表里每个适用模型后标“思考开/关”。
  - **测试**：新增 11 个（`test_review4_model_edit.py` 9 个：store 层 5 个——
    默认关/只作用于适用模型/改回默认剪掉/无开关拒绝/持久化与恢复默认，接口
    层 4 个——列表显示默认关、开关开再关剪掉、suoxie 拒绝、创建评审时合并配
    置带到子进程；`test_review4_model_adapter.py` 2 个——解析默认关、请求体
    带 `enable_thinking:false`）。全量 479 个通过（基线 468 + 新增 11）。

- **评审员预算改超时控制（2026-11-16）**：起因是 qwen3.8-flash 跑 cal-1
  关思考后 98 秒跑完但还是 0 分——29 条 verdict 全是 undetermined
  （not_executed），"model returned no verdict list"：8 次请求全用来翻报
  告，到预算耗尽也没交卷。改动：`Reviewer(max_requests=None)` 默认不设
  请求次数上限，唯一预算是时间 `max_seconds`（默认 600 秒）；探索在
  `max_seconds - final_reserve_seconds`（默认 60 秒）处停下，剩下时间
  专门跑最后一次无工具的结构化交卷调用，时间彻底用完才判“预算耗尽”。
  传显式 `max_requests` 仍按老路走（测试用）。bench 驱动
  （`run_one_pr.py`）去掉 `max_requests=8`，只留 `max_seconds=600`；
  `RunnerBudget.max_model_requests` 默认改 None（事后超限检查也不再按
  次数算）。控制台 bench 表每行评审耗时后加“· N次请求”（`bench.py`
  的 `list_prs` 从 meta.json 取 `model_requests`）；运行详情页本来就
  显示“模型调用 N 次”，不用改。
  - **测试**：新增 2 个（`test_review4_reviewer.py`：默认不设上限——翻 9
    页第 10 次交卷能完成、显式 `max_requests=2` 仍耗尽；探索到 deadline
    强制走最后一次交卷调用）；`test_review4_trigger.py` 的预算超限测试
    改传显式 `RunnerBudget(max_model_requests=40)`，并断言默认预算下
    45 次请求不再报超限。

  - **Benchmark 管理（2026-11-14，cal.com 评估进 dashboard）**：
    新模块 `review4/bench.py`（`BenchRunner`）+ serve 端点 + dashboard
    “Benchmark（cal.com 评估）”区，只做 cal.com #1–16（Ghost 13 个不
    在这次范围）。列表每行：PR 号（链到 GitHub）、GT 问题数、状态、评
    审耗时（meta.json 的 `review_s`）、risk 数、判分（judge.json 的
    TP/FP/FN 与 P/R/F1）、最近一次运行的模型。状态聚合（运行中优先）：
    judge.json 且 pilot_results 里有该 PR → 已判分；有 review.json 无
    judge.json → 已评审；meta.json 的 stage 是 failed 或有 error → 失
    败；后台子进程在跑 → 进行中；其余 → 未跑。顶部汇总：已判分 X/16、
    总 TP/FP/FN、总 P/R/F1（取 pilot_results.json 的 total）。
    - **触发**：每行“运行”按钮（后台跑 run_one_pr.py 全量评审再
      judge_pilot.py 判分，不阻塞请求）；“全部运行”按 PR 号顺序逐个
      跑，默认勾选“跳过已判分”；同时只能跑一个 benchmark 任务，运行中
      再点返回 409 并提示正在跑。失败的 PR 是“重试”按钮：有
      report.json 时只重试评审员（`--retry-reviewer`）再判分，没有时
      全量重跑。评审子进程非零退出且没写 meta 时，bench 侧把
      stage=failed + error 落盘进 meta.json（否则状态会悄悄变回未
      跑）；判分失败不影响已评审的结果。
    - **模型复用**：Benchmark 区的模型下拉与创建评审表单同一套数据
      （`GET /api/models`，内置/自定义分组 + “＋ 自定义模型…”），默认
      suoxie / gpt-6.1-terra；选自定义模型时先走与创建评审相同的注册
      流程；选了内存里没 key 的模型时出现同样的补填 key 区（password
      输入框或环境变量名）。启动子进程的 key 与合并配置走与
      `POST /api/runs` 完全相同的机制（`custom_models.prepare_spawn`，
      两处共用）：key 只经子进程环境变量传，合并配置写该 PR 的 runs
      目录且 apiKey 只写 `$VAR` 引用；内置模型无 key 时先报中文 400
      不启动。
    - **按模型隔离的 benchmark 数据（2026-11-14，用户要求换模型重跑
      对比）**：以前所有模型共用 `runs/cal-<N>/` + `pilot_results.json`，
      换模型重跑会冲掉旧模型的数据、总分还会把两个模型的结果混在一起
      算。现每个模型一套独立目录与总分文件：suoxie / gpt-6.1-terra
      是 legacy 模型，沿用历史布局（`runs/cal-<N>/` +
      `pilot_results.json`，旧数据原地不动、不迁移）；其他模型走
      `runs/<model-key>/cal-<N>/` + `pilot_results_<model-key>.json`，
      `model_key` 是 `slug(provider)__slug(model)`（如
      `dashscope__qwen3-8-flash`），目录里另有 `model.json` 记
      provider/model。`run_one_pr.py` 新增 `--runs-dir`（默认
      `benchmark/qodo/runs`，CLI 直接跑行为不变；种子 tarball 扫描
      改为本模型目录 + 兄弟模型目录 + 历史目录，哪个模型先下过包都能
      复用），`judge_pilot.py` 新增 `--runs-dir` 与 `--pilot-results`，
      总分文件里另记 provider/model。`skip_judged` 按本模型的总分判，
      不会把别处已判分的 PR 跳过。`GET /api/bench` 与
      `GET /api/bench/<n>/log` 接 `?provider=&model=` 选择查看的模型
      （缺省服务器默认模型），返回体另带 `model`（当前查看的模型）与
      `models`（已有数据的模型列表，供筛选下拉用）。dashboard 的
      Benchmark 区新增“查看模型”下拉（只切换显示的记录，不影响运行
      用哪个模型；开跑后视图自动切到刚启动的模型），并顺手修了旧毛病：
      模型下拉每次刷新都回默认选择——现刷新后保持用户已选的模型（按
      provider/model 匹配，找不到才回默认；创建表单与 Benchmark 共用
      此修复）。测试：bench 新增 8 个（model key、模型列表、按模型
      隔离的列表/日志、子进程拿到 `--runs-dir`/`--pilot-results`、
      skip_judged 按模型算、端点按模型筛选），run_one_pr 新增 2 个
      （`--runs-dir` 落盘位置、种子扫描跨模型目录），judge 新增 2 个
      （`judge_pr` 读模型目录、main 写模型总分文件且不碰历史布局）。
    - **进度与耗时**：进行中的行显示当前阶段 + 已用时间（3 秒轮询）。
      阶段从 bench.log 的阶段行推断：run_one_pr.py 打“repo built”之
      前是“仓库准备”，之后到评审结束是“事实引擎 / AI 评审”（引擎与评
      审员之间 run_review 不打印，报告只在最后一起写盘，分不开），判
      分子进程单独是“判分”。每行有“日志”按钮，看
      `runs/cal-<N>/bench.log` 最近 200 行（与 `/api/runs/<id>/log`
      同款）。
    - **新增接口**：`GET /api/bench`（列表+汇总+当前任务）、
      `POST /api/bench/<n>/run`（`{provider, model, key, key_env_var,
      retry}`，202 返回任务）、`POST /api/bench/run-all`
      （`{provider, model, key, key_env_var, skip_judged}`）、
      `GET /api/bench/<n>/log`。`serve.py` 的 `--qodo-dir` 可覆盖
      benchmark 数据目录（默认 `<repo>/benchmark/qodo`）。
    - **下载地址可换镜像（2026-11-14 用户要求）**：Mac 直连
      codeload.github.com 只有约 4KB/s，换代理节点还是慢。现先试镜像
      站 `mirror.ghproxy.com`（把完整上游地址拼在后面），不行自动回落
      到 codeload；`REVIEW4_TARBALL_MIRROR` 环境变量可换别的镜像前缀，
      设空则只用 codeload。日志会写这次走的是哪个地址和速度，方便判断
      是镜像慢还是代理慢。注意：沙箱这边四个公开镜像站全不通/被拒
      （只有 codeload 能下，20MB/s），沙箱测不了镜像速度，须在 Mac 上
      实测。测试：tarball 测试加 3 个（共 10 个，含回落与全失败）。
    - **重跑前先存档上一轮结果（2026-11-14 用户报 bug）**：重跑一个
      PR 会把上一轮的结果冲掉——bench.log 每次开跑截断重写、meta.json
      每次跑都重写（失败也写）、report/review/judge.json 新跑到哪步
      覆盖到哪步。现每次开跑前先把上一轮的 meta/report/review/run/
      judge.json + bench.log 拷一份到 `runs/cal-<N>/history/<时间>/`，
      原文件不动（dashboard 继续读最新的一份）。仓库 + tarball 缓存
      和 pr.json/gt.json/pr.diff/models.json 不参与存档。实现在
      `runtime.archive_previous_run()`，dashboard 在 bench.py、命令行
      在 run_one_pr.py main() 开头各调一次。测试：新增 4 个（runtime）+
      1 个（bench 端到端，预置旧文件后开跑、断言进了 history/）。顺手修
      了一个被存档暴露出来的旧测试竞态：test_run_single_then_busy_409
      假定后台线程在两次 HTTP 请求间已 spawn，存档的磁盘 I/O 让它 4/5
      失败，改成等 spawn 出现再取 calls[0]。
    - **存档去重（2026-11-14 同日）**：dashboard 跑一次会存档两次——
      bench.py 存一次，拉起的子进程 run_one_pr.py main() 又存一次，
      第二个存档里的 bench.log 还是空的（子进程启动时已把日志截断）。
      现 bench 调子进程时传 `--no-archive`，子进程跳过自己的存档；
      命令行直接跑时照常存档。测试：新增 2 个（--no-archive 开/关两
      路）+ bench 端到端断言 review 子进程 argv 里有该 flag。
    - **共用仓库（2026-11-14 用户决定）**：新 PR 不再各下 257MB 包。
      `benchmark/qodo/shared/cal.com.git` 是共用裸仓库（blobless
      clone，只有提交+目录结构约 33MB），origin 走镜像的 git 地址
      （`REVIEW4_TARBALL_MIRROR` 前缀 + github 地址，设空则直连；
      ls-remote 已验证 gh-proxy.com 支持 git 协议）。每个 PR 从它建
      linked worktree、apply diff、提交 head。建库后用已有的 tarball
      做种子（解开提交、push 进共用仓库，种子树等于真实 base 树时才
      算完全命中），之后的新 PR 只取与种子不同的文件内容。复用校验
      兼容两种形态：旧 tarball  build（恰好 base+head 两个提交）与
      共用 worktree（HEAD 是 head 提交、它爹是真实 base）。任一步
      失败都回落到 tarball 流程；tarball 建完后也把对象 push 进共用
      仓库，惠及下一个 PR。测试：新增 14 个（本地小仓库 + file://，
      不走网络：origin 候选、两种复用形态、blobless 确无 blob、
      端到端共用构建、种子前后 blob 有无、缺 base 回落、删 worktree
      清元数据、建库+种子）。两个测试教训：本地 upload-pack 默认
      不认 filter（需开 `uploadpack.allowFilter`）；`cat-file -e`
      会触发懒加载，断言 blob 缺席须加 `GIT_NO_LAZY_FETCH=1`。
    - **下载速度进日志（2026-11-14 用户要求）**：克隆共用仓库和
      worktree 检出取 blob 时原本全程静默，只能干等。现两处都加了
      心跳线程：每 15 秒看共用仓库 `objects/pack/tmp_pack_*` 长了
      多少，打一行 `… X MB in Ys (Z KB/s)`，与 tarball 下载的心跳
      同款格式；没取到字节时不打。测试：新增 3 个（无 pack 目录为
      0、只计 tmp_pack_*、模拟增长出速度行）。
    - **包和仓库都留着（2026-11-14 用户决定）**：原来每次跑完
      `cleanup_repo` 删掉 repo + base.tar.gz，重跑必重新下 257MB 的包。
      现只清解压临时目录和 `.part` 文件，repo + tarball 留在
      `runs/cal-<N>/` 里供重跑复用（16 个 PR 全留约 4GB 包 + 各一份
      repo）。复用有校验：包走 `_tarball_ok`（截断包重下），仓库走新
      的 `_repo_fully_built`——必须正好是 `base <base_sha>` +
      `head <head_sha>` 两个提交且工作树干净（忽略未跟踪文件，node_modules
      软链不算脏）。旧的复用检查（`.git` 存在 + rev-parse 通）不够：
      在 `git apply` 和 head 提交之间被打断的半成品仓库也能通过，
      复用分支读 HEAD~1/HEAD 会拿到错的 SHA 去评审。测试：新增 7 个
      （`tests/test_review4_repo_reuse.py`）。
    - **日志能看到在哪一步（2026-11-14 用户要求）**：之前 PR meta 行之后
      到“repo built”之间完全静默，下载卡住时看不出在哪一步。现每段都
      打一行：`downloading diff…`、`downloading tarball…
      (proxy=on/off, curl timeout 900s)`、下载中心跳每 15 秒一行
      （已下 MB + 用时 + KB/s）、`tarball X MB downloaded in …s`、
      `extracting tarball…`、`building repo (git init/add/commit, git
      apply)…`、`ensuring tools…`、`running review (fact engine +
      reviewer; ~7-12 min, quiet until done)…`。proxy=on/off 直接说明
      这次下载走没走代理（Mac 上直连 codeload 只有约 4KB/s，走代理才
      下得动）。测试：tarball 测试加 1 个（共 7 个），bench 23 个照常
      通过；心跳用模拟慢下载实测过（15 秒一行）。
    - **tarball 下载加固（2026-11-14 Mac 实测教训）**：第一次下载中途断
      了，只下了 6.3MB（总共 257MB），下次跑时脚本只看文件存在就直接
      拿去解压，报 `EOFError: Compressed file ended before the
      end-of-stream marker`。现下载先写 `base.tar.gz.part`、curl 成功后
      再校验完整性（整流解压读成员表，截断包通不过）才原子改名；已存在
      的旧包先校验、坏包删掉重下；curl 加 `--retry 2
      --retry-all-errors`；`extractall` 加 `filter="data"`（消 Python
      3.14 的 DeprecationWarning）。测试：新增 6 个
      （`tests/test_review4_tarball.py`）。
    - **实现中修掉的旧 bug（创建评审也受益）**：内置 provider 用内
      存 key、但没有覆盖记录时，旧创建流程不产生合并配置——子进程
      env 里只有 `REVIEW4_CUSTOM_KEY_SUOXIE`，而 base 配置的 apiKey
      是 `$SUOXIE_API_KEY`（未设置），适配器会报 "environment
      variable SUOXIE_API_KEY is not set"，评审子进程启动即失败。
      旧测试 `test_create_run_builtin_inline_key` 只断言了 spawn 的
      argv/env，钉住了这个坏行为。修复：`merged_config` 的内置分
      支在“无覆盖但有内存 key”时也合并（apiKey 指到内存 key 变量），
      `prepare_spawn` 相应地在“有覆盖或内存 key”时都生成合并配置；
      两个旧测试已改成断言新行为，另加
      `test_merged_config_builtin_memory_key_without_override`。
      环境变量来源的内置模型不受影响（仍走 base models.json，不
      生成合并配置）。
    - **测试**：新增 `tests/test_review4_bench.py`（23 个：真实数据列
      表与汇总、状态优先级含 cal-2 的 stale error、阶段推断、日志、
      fake 子进程启动断言——argv 含 --provider/--model/--models-config
      且不含 key、key 只在子进程 env、重试 --retry-reviewer、忙时
      409、跳过已判分、失败落盘 meta、接口层 202/400/404/500）。
      受影响的测试（bench、model_edit、custom_models、create、serve、
      review_api）共 114 个通过。按用户要求没跑集成测试和全量测试。
      另做过一次真实 serve 冒烟：`GET /api/bench` 返回 16 行，汇总
      与 pilot_results 一致（已判分 5/16，总 TP=3、FP=10、FN=34），
      cal-6 未跑、无 bench.log 时 404、非法 PR 号 400。
    - **已知限制**：一次只能跑一个 benchmark 任务（batch 期间单跑
      也会被 409 挡住）；阶段只能分三段（引擎与评审员合并且）；全部
      运行约 2.5–3 小时，期间 dashboard 必须一直开着（服务重启会丢
      “进行中”状态，但已写盘的结果不受影响，重启后可继续跑剩下的）；
      Ghost 13 个 PR 未接入；UI 里 bench 下拉在每次模型列表刷新后
      回到默认选择。
    - **契约模块 v1（2026-11-14，用户拍板）**：`review4/modules/contracts.py`，
      第一个真正落地的 Phase 3 模块（其余 lint/state_flow/routes_keys/
      build_facts 仍是占位）。只收集证据、不判断：两个检测器都只看
      diff + 快照文本。A：删排序（`contract_order`）——按文件算
      `.sort()` 净损失，定位到最内层符号（类包方法时取方法不取类），
      附同文件仍排序的兄弟符号与按命名约定找到的测试中断言顺序的
      行；B：冲突布尔默认值（`contract_default`）——同一字段在
      diff 内 `?? true` 与 `?? false` 并存（新增行之间或新增 vs
      删除），或 diff 里只有一个值时用 rg 在仓库其余文件（含 md/mdx）
      里找另一边（只查 diff 里出现且名字 ≥8 字符的字段，最多 5 个
      字段、各 10 命中；无 rg 时跳过并记 details）。两类条目均为
      confidence=heuristic（改动本身是确认的，契约存在是推断），
      排序进第 3 档（与 default_modified 同级，`report.py` 的 `_rank`
      与 §4.5 列表已同步）。接线：`modules/__init__.py` 注册为
      `depends_on=["ast_changes"]` 的真模块；`fact_engine.py` 的
      `PHASE1_MODULES` 加 contracts（失败会标 partial，但模块本身
      降级很彻底——缺 ast_changes 数据时 skipped、缺 rg 时只跳过仓库
      搜索），`PHASE3_MODULES` 去掉 contracts。测试：新增
      `tests/test_review4_contracts.py`（10 个：端到端夹具仓库删排序
      含兄弟+测试证据、diff 内冲突默认值、base→head 改默认值、无误报
      计数、模块 done 且不在 limitations 里、纯函数 `_bool_defaults`
      含三元表达式不误判、rg 缺失降级）。已知限制：A 按文件净算，
      排序跨文件搬走仍会在丢的那边报（兄弟/测试证据通常能让评审员
      看出来是搬走不是删掉）；B 只认 true/false 字面量，枚举或命名
      常量默认值看不见。
    - **契约模块移除（2026-11-15，用户决定，方案 A：整个拿掉）**：用户
      认为契约层不应该存在（检测器把“可疑”包装成事实递给评审员，
      分界被打破；每类漏报加一个检测器是枚举式增长；名字大于实质；
      V-041 缺的是调用方证据不是 sort 信号，P1 证据包能补）。删除：
      `review4/modules/contracts.py` 与 `tests/test_review4_contracts.py`；
      `modules/__init__.py` 去注册；`fact_engine.py` 的 `PHASE1_MODULES`
      去掉 contracts；`report.py` 的 `_rank` 去掉 contract_order/
      contract_default 第 3 档分支，§4.5 列表里的两项同步去掉；
      `tests/fixtures/mr_5174_review_cases.json` 去掉 4 条 contracts
      事实（17→13 条），`tests/test_review4_eval.py` 的计数同步改成
      (13, 5)、recall 5/13、missing_fact 8；`tests/test_review4_fact_engine.py`
      改断言 contracts 不在 stats 里。`tests/test_review4_eval.py` 里一条
      合成 fixture 数据仍用 "contracts" 作模块标签（纯属标签，不依赖
      模块）。全量套件 410 个全过（删除前 419）。影响：cal-11 的 V-008
      可能翻回，逻辑 TP 26→25、F1 约 0.658→0.641，待重跑验证；缺陷
      清单 12、13 两项从 ✅ 改为 ❌/◐。
    - **Judge 语义配对（2026-11-14，用户拍板）**：`benchmark/qodo/judge_pilot.py`
      的 `candidate_pairs` 在原位置配对之外加语义配对：同文件 +
      共享特征代码标识符（长度 ≥6，如 bookingUrl），或 GT 没有
      file_path 时与任意 risk 结论共享特征标识符即配对。理由：
      评审员理由是中文、GT 是英文，difflib 比率跨语言没用，代码
      标识符能跨过语言鸿沟；judge 模型仍逐对判 YES/NO，配对放宽
      只扩大候选集、不改变结论。直接捞回 cal-5 #1（bookingUrl 从
      未赋值，GT 锚在缺失行 451–460，三个 risk 落在 177/945/1433
      行，位置配对全漏）与 cal-7 #3（GT file_path 为 null）。每对
      在 judge.json 里记 `match: location|semantic`，dry-run 也打印。
      测试：`tests/test_review4_judge.py` 加 5 个（cal-5 三个 risk
      全语义配对、不跨文件、cal-7 无位置 GT 配对、位置配对仍工作、
      无共享标识符不配对）。注意：语义配对只影响判分（judge），
      不改变评审本身；要刷新分数只需重跑 judge，不用重跑评审。
      另：`--dry-run` 本来会无条件覆盖写 judge.json（写没分数的
      试运行版，丢判分明细），2026-11-14 已修成 dry-run 不写文件
      （`main()` 里写盘包在 `if not dry_run:` 里），测试
      `DryRunDoesNotWriteTests` 覆盖（临时 QODO 目录 + 抓 stdout
      断言无 judge.json 且配对仍列出）。

    - **四件顺手修的小项（2026-11-14，用户拍板修 3、4、1、2）**：
      - **3. meta.json 成功后清旧 error**：`run_one_pr.py` 成功落盘
        前 `meta.pop("error", None)`（meta.json 会被重跑重读，旧
        error 不清会盖住成功结果；Mac cal-1/cal-2 实测留着 curl
        rc=35 / gh api EOF）。测试：`tests/test_review4_run_one_pr.py`
        的 `ClearStaleErrorTests` 用桩 `run_review` 跑通 `main()`，
        断言成功后 meta.json 无 error、stage 为 review_done。
      - **4. pr-meta 重试**：新增 `_fetch_pr_meta(n)`：网络类失败
        （EOF/timeout/连接错误/5xx）重试 3 次、每次隔 5 秒，只在
        404/401/403 时立即抛（重试帮不上忙）。cal-2 的 gh api EOF
        就是这类抖动。测试：同文件 `FetchPrMetaTests`（EOF 两次后
        成功、超时重试、404 与 401 只调一次、三次全败抛错）。
      - **1. 规则引擎只扫新增行**：`run_rules` /
        `run_rules_module` 加可选 `added_lines`（文件 → 新增行号
        集合）；命中只保留落在新增行内的。FactEngine 从 diff 包算
        出 map 传进去；不传时行为不变（老调用方与旧测试不受影响）。
        2026-11-13 布局 MR 的 10 个 no-new-any 全是旧账，就是这
        个过滤器要修的。测试：`tests/test_review4_rules.py` 的
        `TestAddedLinesFilter`（只留新增行命中、不传时全留、文件
        不在 map 里时无命中）。
      - **2. 高频符号 impact 限流**：`impact_graph.py` 每符号最多
        留 5 条 impact（`MAX_IMPACT_PER_SYMBOL`），多的只计数，并
        给每个被限流的符号加一条 summary item（"N further impact
        sites omitted"），总数不丢。直接 caller/callee 边不限流。
        2026-11-13 布局 MR：753 条里 713 条是 `styles`。测试：
        `tests/test_review4_impact_graph.py`（8 条 → 5+1 汇总、
        3 条全留、恰好 5 条无汇总、限流按符号各自算）。
        （2026-11-16 已随 impact 查询一起删除，见下条。）
      - **3. 按定义身份查调用者（2026-11-16）**：`impact_graph.py` 不再按裸名取并集。
        `codegraph callers/callees <名字>` 返回 `ambiguous: true` + 按定义分组的
        `definitions`（每组带定义的文件、行号、id）；模块先用 `query` 返回的节点对上本次改动的
        文件（同文件多个同名定义时再按行号），只取该定义那组的边；对不上时回落到并集，不丢证据。
        选定结果记在 `result.details["definition_selection"]`。验证：沙箱装 codegraph 1.6.2，
        两个文件各定义一个 `handler` 的最小仓库实测，callers 确实按定义分组（impact 同样
        分组，实测时一并确认，但 impact 查询已删除，见下条）。
        测试：`tests/test_review4_impact_graph.py` 新增 `DefinitionPinningTests`
        （双文件只报改动那边的、文件对不上回落并集、同文件按行号区分、单定义照常）。
      - **4. 只查一跳（2026-11-16，用户决定）**：`impact_graph.py` 删掉 `impact`（传递）查询，
        只留 caller/callee；`MAX_IMPACT_PER_SYMBOL` 限流、汇总 item、`_edge_confidence`
        随之删除。验证：三层链子最小仓库实测，impact 默认深度就是两跳（`--depth 2` 与默认
        输出相同，`--depth 1` 只剩直接调用者，`--depth 3` 才带进三跳节点），即事实引擎
        本来就没查二跳以外，超两跳的追查只可能来自模型自己。评审员系统提示（`reviewer.py`
        的证据规则）加一跳边界：报告里只有直接调用关系，不要顺着调用链再往外追，也不要用
        spot_check 查调用者的调用者；超出一跳的怀疑不作为判 risk 的依据。测试：
        `tests/test_review4_impact_graph.py` 删掉 `ImpactCapTests`，`DefinitionPinningTests`
        去掉 impact 断言并加"无 impact 条目"断言。
        （2026-11-16 当天补：`query` 默认只回 10 条，通用名定义数远超 10 个导致回落并集；
        加 `QUERY_LIMIT = 1000`（`--limit 1000`）后 cal-3 重跑验证，impact_graph 总数
        804→163，handler 446→24、update 128→22、loadModule 86→5，53/59 符号对上定义；
        剩余 6 个回落（prismaClient、organizer、evt、recurringEventId、result，多为变量/参数，
        暂不处理）。新增测试断言 query 带 --limit 1000，全量 482 全过。）

    - **P0 第一步（2026-11-15，Codex 第二轮拍板后开工，未推送）**：
      先修 token 计量、失败状态、judge 错误统计，再做批次持久化
      与覆盖模型。
      - **token 计量**：`model_adapter.normalize_usage` 把 responses
        的 `input_tokens` 与 completions 的 `prompt_tokens` 归一化为
        规范键（`input_tokens`/`output_tokens`，原始键保留），
        `ModelAdapter.call` 与 `MockAdapter.call` 都在返回前归一化；
        此前评审员只读 `prompt_tokens`，suoxie（Responses API）每
        次用量记 0、30k 预算从未触发。评审员另读规范键、回落旧键
        （`reviewer._usage_tokens`）。新增 `estimate_tokens`
        （chars/3，与 report 同一估算器）：请求发出前估算，估计 +
        输出预留超 `context_window` 时拒绝发送（hunk 记
        not_executed，不花 token）；预估与实际分开记
        （`tokens_in_estimated` vs `tokens_in`，累计计费与单次
        上下文长度不是同一指标）。测试：
        `tests/test_review4_model_adapter.py` 的
        `TestNormalizeUsage`/`TestEstimateTokens`、
        `tests/test_review4_reviewer.py` 的 `TestTokenMetering`
        （Responses 用量回归、输入守卫拒绝 0 次调用）。
      - **失败状态**：`schemas.Verdict` 新增 `undetermined_kind`
        （"" = 不适用/旧数据；undetermined 时为 model /
        not_executed / failed；验证容忍旧数据的 ""）。
        模型主动判的 undetermined 记 model，`_fill_gaps` 按
        gap_reason 分类（model error / 输出无法解析 → failed，
        其余 → not_executed）；review stats 新增
        `undetermined_by_kind` 与 `context_window`。测试：同文件
        `TestUndeterminedKind`。
      - **judge 错误单列**：`score_from_pairs` 里 judgement 为
        unparseable/judge_error 的配对不再计入 TP/FP/FN，单独报
        `judge_errors` / `unscored_issues` / `unscored_verdicts`
        （只有报错的配对的 issue 才算 unscored；带 NO 配对的仍
        计 FN；只有报错配对的 risk 不计 FP）。`main()` 的逐 PR
        打印与 total 汇总都带上这三项。测试：
        `tests/test_review4_judge.py` 的
        `TestJudgeErrorsNotScored`。
    - **P0 第二步：批次持久化 + 覆盖模型（2026-11-15，未推送）**：
      数据模型见 `~/workspace/research_notes/p0-p1-design-20261115.md`
      §1（本步已落地；P1 接口在 §2，仍是草稿）。
      - **分批（`review4/batches.py`，新）**：`plan_batches(packet)`
        按文件分组、diff 顺序、批次 id B-001… 稳定可恢复；每批
        ≤20 hunk 且 diff 文本 ≤60000 字符（约 20k tokens，20 是
        初始实验参数）；单文件超限按顺序切；单个超大 hunk 单独
        成批、永不切 hunk。`batch_diff` 按原文本逐字切片（文件头
        + 选中 hunk）；`batch_report_view` 只留本批文件的条目，
        未知清单全量、header token 总数按过滤后重算。
      - **评审员（`reviewer.py`）**：`review()` 的循环抽成
        `_review_pass`（单次模型 pass：整 MR 或一批）；新增
        `review_batches`：每批独立 pass（本批 diff + 本批报告
        视图）、每批经 `on_batch` 持久化后再跑下一批；`reuse`
        里状态 completed 的批次直接取 verdict、不调模型；
        请求预算按 MR 共享（`state`），每批上限
        max(2, max_requests // 批数）。**hunk 编号问题**：批次
        切片本身看不出 hunk 在原文件里的序号，`review_batches`
        在提示词里加"本批范围"段逐条列出原编号，模型按此编号
        出 hunk_ref。汇总时 verdict 重新编号、coverage 用
        `schemas.build_coverage` 建、stats 按批求和。
      - **覆盖（`schemas.py`）**：`Review.coverage` 逐 hunk
        {hunk_ref, status}，status = judged / not_executed /
        failed（model 主动 undetermined 算 judged；不存 verdict
        id，组装器重编号无需 remap）。`Verdict` 加可选
        `additional_hunk_refs`（跨 hunk 问题，评审员本步不填）。
        `RunRecord.batches` 记每批摘要（进 run.json）。
      - **持久化与续跑（`runner.py`）**：`review_with_batches`
        是 Runner 与 `run_one_pr.py --retry-reviewer` 共用的唯一
        入口；一批 → 走老路 `review()`；多批 → `review_batches`，
        批次文件写 `output_dir/batches/<id>.json`（原子写），重
        跑时 completed 的批次复用、只重跑失败/partial 的批次。
        `run.json` 含 `record.batches` 摘要。
        `reviewer.review_batches` 内证据从全量证据按批切片
        （`slice_evidence`）；不再有 page_resolver。
      - **组装器**：`assemble` 在 hunk_refs 已给且 coverage
        存在时，按保留下来的 verdicts 重建 coverage——被丢弃的
        verdict 不再让它的 hunk 冒充 judged。
      - **顺手修**：`report.item_token_cost` 对 dict 条目也认
        `cost_tokens`（之前只认 dataclass 对象，dict 一律按
        文本重估；batch 视图的 header 总数因此算错）。
      - **未做的事**：请求预算仍是 MR 级 20 次——73 批的
        1450 hunk MR 仍会在预算耗尽后把剩余批次记
        not_executed（可恢复、可重试，但"全部完成"需要先定
        目标预算，见设计草稿 §4）；证据包、R/U/hunk 锚点、
        预算按单元规模挂钩是 P1，P0 验收后做。
      - 测试：新增 `tests/test_review4_batches.py`（分批、
        切片、报告视图、持久化+续跑）、`TestReviewBatches`
        （合并、coverage、复用零调用）、schemas 三态
        coverage、`test_build_coverage`、assembler 的
        coverage 跟随丢弃、report 的 dict cost_tokens。
        全量套件（不含 integration）**419 个全过**（2026-11-15，
        319 秒；此前 403 个）。注：重跑前的一次全量曾出现 2 个
        bench 线程测试失败（`test_busy_rejected`、
        `test_start_single_builtin_env_key`），单独重跑 5 次全过、
        全量重跑后 419 全过，判定为负载下线程等待超时抖动，与
        本次改动无关（bench 不调本次改动的模块）。

## 11. Phase 0+1：缺陷覆盖补齐（2026-11-15，未推）

背景：按 `research_notes/defect-coverage-multi-lang-20261115.md`（§1
范围、§2–§4 设计、§5 顺序）实现 Phase 0（语言适配层）与 Phase 1
（TS 缺陷覆盖 14 项）。用户 2026-11-15 批准开工；Phase 2（试点语言）
与 Phase 3 不做。契约模块已按用户决定 A 整个拿掉，本节不涉及契约；
`LangSpec` 没有 `contract_detectors` 字段，缺陷清单 12/13 不在范围。
本地工作副本，未推送（推送仍需用户拍板）。

### Phase 0：LangSpec 注册表（TS，零行为变化）

- **新增 `review4/langspec.py`**：`LangSpec` frozen dataclass，字段
  id、name、extensions、ast_helper、typecheck_config、graph、
  test_suffixes、test_dirs、rule_languages、unknown_patterns、
  build_files、lint_via、i18n_call_patterns。`TYPESCRIPT` 规格：
  扩展名 `.ts/.tsx`、ast_helper `ts_ast`、typecheck 走 `tsconfig.json`、
  test 后缀 4 种（`.test/.spec` × `.ts/.tsx`）、test 目录 `__tests__`、
  规则语言 `TypeScript/Tsx`、unknown 模式为原 8 条正则原样迁移、
  build 文件 `tsconfig.json/metro.config.js/babel.config.js/package.json`、
  lint 经 `tsc`、i18n 调用模式 `i18n.t('...')` 与独立 `t('...')`
  （带 `(?<![\w$.])` 守卫）。API：`REGISTRY`、`register_spec`（重复
  id 或抢占扩展名时抛错）、`spec_for_id`、`spec_for_path`（最长扩展名
  优先）、`specs_for_files`、`unsupported_files`。
- **接线**：`fact_engine.py` 的 `_UNKNOWN_PATTERNS` 删除，unknown
  扫描按文件所属 spec 取模式，无 spec 的文件跳过，`retrieve()` 报告
  unsupported 文件 limitation；`ast_changes.py` 的 `_is_ts` 改为
  spec 判定（`ast_helper == "ts_ast"`，排除 `.d.ts`）；`typecheck.py`
  的 tsconfig 名与 `-p` 参数取自 spec；`test_mapping.py` 的过滤与
  `_convention_tests` 取自 spec 后缀/目录；`rules/engine.py` 的
  `DEFAULT_LANGUAGES` 取自 `TYPESCRIPT.rule_languages`。
- **偏差**：`test_mapping` 的 `__tests__/` 候选从仅 `.test.*` 放宽到
  4 种后缀（有意放宽）。

### Phase 1：14 项逐项状态

| 项 | 内容 | 状态 | 实现 |
|----|------|------|------|
| 4 | 未使用变量/死代码 | ✅ 完成 | 新模块 `lint`（见下） |
| 10 | import 循环 | ✅ 完成 | 新模块 `import_cycles` |
| 11 | 局部变量 | ✅ 完成 | 新模块 `locals`（局部变量部分；动态部分原理上做不了） |
| 29 | 条件/边界 | ✅ 完成（规则） | 恒真/恒假条件、条件内赋值两条规则；自比较故意不做（NaN 检查惯用法）；一般反向条件/off-by-one 仍归评审员 |
| 30 | 异步竞态/闭包/effect 清理 | ◐ 部分 | effect 定时器/监听器无清理两条规则；effect 依赖分析 ast-grep 表达不了，仍归评审员 |
| 31 | 错误处理 | ✅ 完成（规则） | floating promise 规则 |
| 32 | 死循环 | ◐ 部分 | 无限循环 + 无基递归两条规则；递归规则漏掉带类型注解的函数声明与 `let` 箭头函数（ast-grep 模式限制，已记录）；一般停机问题不在范围 |
| 33 | 资源泄漏 | ✅ 完成（规则） | effect 定时器/监听器无清理规则（subscribe 返回值丢弃规则此前已存在） |
| 34 | 重复调用 | ✅ 完成（规则） | 同块内裸调用重复规则（仅同块） |
| 40 | 密钥 | ✅ 完成 | 新模块 `secrets` |
| 41 | 注入 | ✅ 完成（规则） | dangerouslySetInnerHTML + SQL 字符串拼接规则；完整污点追踪不在范围 |
| 42 | 弱加密 | ✅ 完成（规则） | 弱哈希、已废弃 createCipher、弱 Cipheriv 算法三条规则；Math.random 故意排除（意图静态不可知） |
| 43 | 构建配置 | ✅ 完成 | 新模块 `build_facts` |
| 44 | i18n | ✅ 完成 | 新模块 `i18n` |

### 新模块（`review4/modules/`）

- **`lint`（项 4）**：跑 `tsc --noEmit -p <tsconfig>
  --noUnusedLocals --noUnusedParameters --allowUnreachableCode false`；
  只认 TS6133/TS6196/TS6138/TS7027 四个码；只报**新增行**上的诊断；
  kind `unused` / `unreachable`；MAX_ITEMS=20。`typecheck.py` 改为
  从 lint 导入 `LINT_CODES` 并排除这些码，同一未使用变量不报两遍。
- **`import_cycles`（项 10）**：从 `ts_ast.js` 的 imports 取边，辅以
  自身对未改动前沿文件的 BFS 解析；迭代 DFS 着色找环，旋转归一化去
  重；只报本次 MR 新增的边参与的环（import 行在新增行内）；`import
  type` 不计入；上限 MAX_FILES=300、MAX_ROUNDS=10、MAX_CYCLES=10；
  kind `import_cycle`，confidence `confirmed`。
- **`locals`（项 11）**：读共享 symbols 的 `locals`，报在嵌套回调里
  被使用的局部变量（参数 + 直接声明的 var/catch）；kind
  `local_capture`，confidence `confirmed`；summary 区分"只在嵌套回调
  里用"与"函数体内也用"；MAX_ITEMS=30。未使用局部变量不报（lint 的活）。
  动态调用/反射不在范围（unknown_scan 已覆盖）。
- **`secrets`（项 40）**：只扫 diff 新增行。命名模式：AWS access key、
  GitHub token/PAT、Slack token、私钥头、JWT、赋值型 api key（key/
  secret/passwd/password/access_token `[:=]` 后带引号值 ≥8 字符）、
  带账密的连接串；另对 20–200 字符带引号字符串做 Shannon 熵 ≥4.5
  检查 + 随机性启发（排除含 `://`、`/`、空格者，要求大小写/数字中
  至少两类）。命名模式命中处不重复报熵。kind `secret`，confidence
  `heuristic`；summary 用 `_redacted` 脱敏（前 4 + `***` + 后 2，
  ≤8 字符则前 2 + `***` + 后 1），**永不出现完整值**；MAX_ITEMS=20。
  不读快照、不调工具。
- **`build_facts`（项 43）**：确定性解析，**永不执行配置代码**。
  `tsconfig.json`：只报**变化**的 watched `compilerOptions` 键（strict
  系列、jsx、target、module、moduleResolution、allowJs/checkJs、
  skipLibCheck、esModuleInterop 等，base → head，kind
  `build_setting`）；新文件报现有设置；解析失败报一条。
  `package.json`：dependencies/devDependencies 增/删/改版（kind
  `dependency`）、scripts 增/删/改（kind `script`，summary 截断 300
  字符）；解析失败报一条。spec `build_files` 里的 `.js` 配置
  （metro/babel）：只报"文件变了 + 内容不解释、不执行"（kind
  `build_config_changed`）。base 内容经本地 `git show base:path`
  取；MAX_ITEMS=30。
- **`i18n`（项 44）**：两项检查，均只看新增行。(1) 缺 key：新增代码
  里的 `i18n.t('key')` / `t('key')`（spec 的 `i18n_call_patterns`）
  对照快照里找到的 locale JSON（`*.json`，位于 locales/locale/
  lang/i18n/translations/l10n 目录下，最多 50 个；嵌套对象展平成
  点分 key），任一 locale 文件都没有的 key 报 `i18n_missing_key`。
  (2) 硬编码 UI 字符串：`ts_ast.js` 的 strings（JSX 子文本、JSX
  属性字面量、JSX 表达式容器里的字符串字面量，testID 除外）报
  `hardcoded_string`。两项均为 `heuristic`（`t()` 可能不是 i18n
  调用、locale 发现可能漏文件、个别硬编码串无妨）。无 locale 文件
  时缺 key 检查跳过（details 注明），ast_changes 不可用时硬编码
  检查跳过；MAX_ITEMS=30。

### `ts_ast.js` 扩展（项 10/11/44 的共同前提）

- 每文件 `imports`：静态 import、export-from、`require()`、字符串
  字面量的动态 `import()`；字段 module、line、kind、type_only、
  resolved（相对路径解析为绝对路径或 null；裸包名永不解析；尝试
  `.ts/.tsx/.js/.jsx` + `index.*`）。`type_only` 标 `import type` /
  `export type`。
- 每函数/方法 `locals`（箭头/函数表达式作初始化器的变量符号上也有）：
  参数 + 直接 var/catch 声明，各带 `uses: [{line, nested}]`；
  `nested` = 嵌套函数内引用；遮蔽已处理。`ownDeclarationNames`：
  `var` 取整个函数体，`let`/`const`/catch 只取函数体顶层（嵌套块内
  的 `let`/`const` 不遮蔽整个嵌套函数——已记录的过度近似：该块内
  的引用会被错归到外层同名局部变量，罕见）。
- 每文件 `strings`：JSX 子文本、JSX 属性字符串字面量（testID 除外）、
  JSX 表达式容器里的字符串字面量；空白文本、单字符、纯数字、路径/
  URL 已排除。
- 修过一个 bug：TS 5.9 没有 `ts.isParameterDeclaration`，改用
  `ts.isParameter`。
- `ast_changes.py`：`_run_helper` 改为公开 `run_ts_ast`（别名保留）；
  `ctx.shared` 除 symbols 外新增 `imports` 与 `strings`（仅 head）。

### 规则引擎与新规则（项 29–34、41、42）

- **规则引擎改动**（`review4/rules/engine.py`）：`Rule` 加可选字段
  `constraints: dict`（`_validate_rule` 校验必须为 dict，
  `_run_one_rule` 在非空时写进 inline 文档）。`constraints` 是
  ast-grep 规则文档的**顶层**字段（与 `rule:` 并列），不是嵌套在
  `rule:` 下的——ast-grep 0.51.2 实测：嵌套写法报 "Cannot parse
  rule INLINE_RULES"，顶层写法通过。
- **新增 13 条内置规则**（`review4/rules/builtin/`，中文头注释）：
  `tautological-condition`（if/while true/false/1）、
  `assignment-in-condition`（if/while 条件内赋值）、
  `effect-interval-no-cleanup`、`effect-listener-no-cleanup`（调用侧
  匹配：`setInterval` / `addEventListener` 调用 + `inside` 无 return
  的 effect 箭头）、`floating-promise`（fetch / Promise.all 等 +
  axios 调用作表达式语句）、`infinite-loop-no-exit`（while(true/1) /
  for(;;) 且无 break/return/throw）、`recursion-no-base-case`（无注解
  函数声明 + `const` 箭头函数两分支）、`duplicate-call-same-block`
  （同块内两次相同裸调用）、`dangerous-inner-html`（Tsx 专用，静态
  字面量也报）、`sql-string-concat`（`$DB.query($SQL)` + constraints
  限定 SQL 含拼接）、`weak-hash`（createHash md5/sha1）、
  `deprecated-create-cipher`、`weak-cipheriv-algo`（des/rc4）。
- **ast-grep 行为实测结论**（0.51.2，`/tmp` 探针验证）：`has` 只匹配
  直接子节点，调用参数包在 `arguments` 节点里；`inside` 默认
  `stopBy: neighbor`（仅直接父节点），多层祖先要 `stopBy: end`；
  `not: {inside: ...}` 解析失败，`not` 只接受 `regex` 与 `has`；
  同一规则对象内多个原子键是 AND；`$$$REST` 在逗号后要求 2 个以上
  参数；`.tsx` 必须用语言 `Tsx` 扫（TypeScript 扫 JSX 得零命中）；
  函数模式表达不了返回类型注解；重复调用的块序列模式
  `{ $$$BEFORE $F($A); $$$MIDDLE $F($A); $$$AFTER }` 有效，整块
  只命中一次；effect 规则必须匹配内层调用（`const id =
  setInterval(...)` 是 `lexical_declaration` 不是表达式语句），
  且嵌套 handler 箭头无 return 时可能满足 `inside` 检查（已知 FP
  来源）；递归规则调用侧 v3：`$NAME($$$ARGS)` + `inside: return`
  + 外层函数 `not: {has: if}`，三元守卫被排除。

### 报告排序（`review4/report.py` 的 `_rank`）

新 kind 分层：`secret` 与 `type_break` 同级（第 0 层，最优先）；
`import_cycle` 进第 3 层（与 symbol 改动同级）；`local_capture`
进第 4 层（与 impact 同级）；第 6 层内分子序：rule_hit → unused/
unreachable → build_setting/dependency/script/build_config_changed
→ i18n_missing_key/hardcoded_string。原有 0–5 层顺序不变。

### 测试

- 新增测试文件 6 个：`test_review4_langspec.py`（13）、
  `test_review4_import_cycles_locals.py`（11，含临时 git 仓库端到端：
  base 预置旧循环不报、head 新增循环报、`import type` 断环不报）、
  `test_review4_lint.py`（3，临时仓库端到端：base 预置未使用变量不报、
  lint 与 typecheck 不重复）、`test_review4_secrets.py`（6）、
  `test_review4_build_facts.py`（7）、`test_review4_i18n.py`（3，
  临时仓库端到端：locale 文件齐全时缺 key 报、已有 key 不报、硬编码
  字符串报）。
- 改动测试：`test_review4_rules.py`（BUILTIN_IDS 加 13 个 id、
  `TestNewBuiltinRules` 14 个测试、all.ts/all.tsx 全规则联跑逐行断言）、
  `test_review4_fact_engine.py`（Phase 3 占位剩 state_flow/
  routes_keys；Phase 1 全 done 清单加 build_facts、i18n）、
  `test_review4_report.py`（新增 Phase 1 kind 排序测试）。
- **全量套件（不含 integration）：468 个全过**（2026-11-15，
  357.37 秒；任务基线 410 个，净增 58 个新增测试）。逐文件结果：
  langspec 13 过、import_cycles_locals 11 过、rules 42 过（7.87 秒）、
  lint 3 过（37.11 秒）、secrets 6 过（0.15 秒）、build_facts 7 过
  （0.08 秒）、i18n 3 过（12.47 秒）、report + fact_engine 25 过
  （164.06 秒）。
- 测试用密钥常量均为合成/文档示例值（AWS 文档示例 key、
  `"ghp_" + "a"*36`、占位形 Slack token、裸 PEM 头字面量），无真实
  密钥；改动文件 grep 密钥模式无真实命中。

### 与方案的偏差（汇总）

- Phase 0：`test_mapping` 的 `__tests__/` 候选放宽到 4 种后缀。
- 项 30：effect 依赖分析未做（ast-grep 无法跨标识符对照），只做清理规则。
- 项 32：递归规则漏带类型注解的函数声明与 `let` 箭头函数。
- 项 29：自比较故意不做（NaN 检查惯用法）。
- 项 42：Math.random 排除。
- 项 41：`dangerouslySetInnerHTML` 静态字面量也报。
- 项 4：lint 只报新增行；typecheck 排除 lint 的码以免重复。
- 项 40：脱敏按方案（前 4 + 后 2）。
- 项 43：只报变化的设置；JS 配置只注明、不解释不执行。
- 项 34：仅同块内裸调用。
- 规则引擎：新增顶层 `constraints` 支持（项 41/42 需要）。
- `ts_ast.js` 的扩展超出方案最小提及（项 10/11 需要 imports + locals，项 44 需要 strings）。
- §10 已是管理平台小节，本节按任务要求追加为 §11。

### 未做的事（需用户拍板）

- **Phase 2 试点语言未定**（不启动；是否先核实 MallApp 原生代码分布再定，待用户拍板）。
- 契约移除后逻辑 F1 可能从 0.658 回落约 0.017，待 Mac 重跑验证。
- P0 验收（1450/121/29-hunk MR）、三层数据集切分、Ghost bench 接线等此前待办不变。

### 分批停用（2026-11-15，用户决定）

- 分批（P0 第二步）会截断跨批上下文：diff 与报告按文件切开、评审员每批是全新对话、每批请求上限 `20 ÷ 批数`（1450 hunk 的 MR 每批只剩 2 次，连本批报告都读不完）。用户决定暂时不分批，后面再做优化（关联分组、跨批摘要、预算按批大小分）。
- 改动：`review4/runner.py` 的 `review_with_batches` 里多批路径**注释掉**（未删除），`if True:` 恒走经典单遍评审；摘要改为覆盖全 MR 的 hunk（原先只算 `batches[0]`）。`review4/batches.py` 与 `reviewer.review_batches` 保留，待以后恢复。
- 测试：`tests/test_review4_batches.py` 的 `test_persists_and_resumes` 改写为 `test_batching_disabled_single_pass`（21 hunk 单遍 1 次调用、判完 21 个、不写 batch 文件、摘要 hunks=21）。
- 验证：全量套件 468 个全过（346.65 秒，与停用前同数）。

## 12. 按 hunk 取证据（2026-11-17，未推）

- **起因**：报告按优先级分页、每页 20 条，模型只能凭页码翻页找证据。GPT 只看头几页就交卷，千问一页页翻到底、cal-3 上 55 次请求后顶窗口。证据与 diff 是分开的两份东西，模型要自己拼。
- **改动**：证据跟 hunk 走，程序拼第一条消息时把每条报告条目挂到所属 hunk，diff 后面直接附 `# 证据（按 hunk）`。评审员的工具只剩 spot_check，`get_report_page` 整个删掉（`review4/report.py` 的 `get_report_page` 函数保留，仅其直测在用）。
- **新模块 `review4/hunk_evidence.py`**：`build_hunk_evidence(packet, items, unknown)` 返回 {hunks（只含至少 1 条的 hunk，diff 顺序）、global_items（归属不上的条目，hunk=None）、unknown（原样透传）、stats}；`slice_evidence(evidence, hunk_refs)` 供分批路径按批切片；`evidence_item_ids(evidence)` 返回可见 ID 集，供评审员校验引用（防跨批幻觉引用）。
- **归属规则**：① caller/callee 条目按符号→hunk 映射（由 symbol_modified/added/deleted 条目的 file+line 定位，第一个 hunk 赢）；② 其余有 file+line 的条目落进行号范围（新旧任一命中）内的 hunk；③ 只有 file 的条目归该文件的第一个 hunk；④ 其余进全局区。条目不丢不重：attached + global == total。
- **不设每 hunk 上限**（2026-11-17 用户拍板）：第一版是每 hunk 最多 20 条、超了进全局区；cal-3 实测 541 条里只有 6 条归属不上，但上限把 209 条（39%）挤进了全局区，且上限省不了 token（挤出去的条目照样在消息里）。去掉上限后证据全挂 hunk 下，全局区只剩 6 条；首条消息 diff + 证据约 7.9 万 token（估算），12.8 万窗口装得下。超大 MR 的首条消息大小靠模块拆分解决（另案）。
- **评审员改动（`review4/reviewer.py`）**：`TOOLS` 只剩 spot_check；系统提示任务段加「已按 hunk 附在 diff 后面」、证据规则加「直接引用；没有翻页工具，不要找页码」；`build_prompt(diff, evidence, ...)` 新签名，渲染 diff + `_render_evidence` + 未知清单；`_review_pass` 改收 evidence；`review_batches` 每批用 `slice_evidence` 切片；`_validate_anchor` 与 `_normalize_verdicts` 改用可见 ID 集校验。
- **关卡与运行器**：`review4/gate.py` 的 `build_prompt_bundle` 改用 `build_hunk_evidence` + 新 `build_prompt`，parts 里的 `report_page_1` 换成 `evidence` + `global_evidence`，bundle["report"] 改为 {total_items, attached_items, global_items, unknown_items}；`review4/runner.py` 删每 run 的 get_page 接线（只留 spot_check）。
- **测试**：新增 `tests/test_review4_hunk_evidence.py`（8 个：范围命中、删除符号旧范围、caller 经符号映射、无映射回落全局、只有 file 进第一个 hunk、不丢不重、无上限 26 条全挂 hunk 下、slice_evidence）；`tests/test_review4_reviewer.py` 改用 evidence 构造、工具只剩 spot_check、旧工具调了回 "unknown tool" 错误；`tests/test_review4_gate.py` 与 `tests/test_review4_integration.py` 同步更新（工具列表、报告键、模型调用次数 3→2）。
- **验证**：全量套件 491 个全过（基线 482 + 9 新）；cal-3 factonly 报告（541 条）真实数据校验：attached 535、global 6、无丢失无重复、首条消息约 7.9 万 token。
- **方案**：`~/workspace/research_notes/per-hunk-evidence-20261117.md`（含上限去留一节）；评审员 Prompt 摘录已同步（`~/workspace/review4-reviewer-prompt.md`）。

## 13. AI review 可视化（2026-11-17，未推）

- **目标**：实时看到 AI 评审了哪些 hunk、读到哪个报告，最终结果保存下来、跑完可回看。
- **诚实设计**：按 hunk 取证据之后，所有证据都在第一条消息里，所以“哪些报告条目被读到”不按翻页理解，分三层展示：① 静态展示——证据映射（每个 hunk 附带哪些报告条目），引擎跑完就能看；② 真正实时的信号——只有模型请求次数随时间的变化 + 定点核对（spot_check）正在查哪个 hunk/未知项；③ 跑完才有的——每个 hunk 的 verdict 及引用的 R-xxx（模型最后一次交卷才一次性给出，跑完前没有逐条 verdict，不假装有）。界面上用固定文案说清这三层。
- **新模块 `review4/review_progress.py`**：`ReviewProgress`（运行目录下写 `review_progress.json`，原子写、永不抛错；只记 id/计数/短标签，不存 prompt、diff 文本、定点核对输出，防密钥外泄）、`hunk_states()`（每 hunk 一行：待审 / 已探查 / 已判定 + 证据 + verdict + 探查锚点）、`RecordingAdapter`（包 adapter 的 `call()`，每次请求记一条，含耗时/工具名/token 数，失败也记再重抛）、`recording_spot_check`。
- **接线（`review4/runner.py`）**：`_run_inner` 开头建 `ReviewProgress`；引擎跑完后 `set_evidence(build_hunk_evidence(...))`；spot_check 接线包一层记录；评审员阶段前后包 adapter（finally 里还原，没有 `model_adapter` 的 fake reviewer 自动跳过）；审批拒绝 / 组装完成 / 异常分别 `set_final(rejected / completed / failed)`。进展记录是 best-effort：失败绝不打断评审。
- **服务与界面**：`review4/serve.py` 新端点 `GET /api/runs/<id>/progress`（已知 run 恒 200，无文件时 `available=false`；未知 run 404；非法 id 400），返回进展文档 + `hunk_states` 合并后的 hunk 行；`review4/dashboard_ui/index.html` 详情页在 hunk 列表与「AI 评审结论」之间加「评审进展（实时）」卡片，每 3 秒轮询刷新（状态行 + hunk 表 + 全局证据折叠区 + 最近 30 条事件流），沿用浅色扁平样式，证据展开状态跨轮询保留。
- **测试**：新增 `tests/test_review4_review_progress.py`（16 个：进展记录与渲染 helper 单测、hunk 三态推导、两个包装器、runner 端到端真实流水线 + MockAdapter、serve 端点、UI 烟雾检查）。全量套件 507 全过（491 + 16）。
- **已知局限**：轮询是全量拉取（cal-3 量级约 100KB 级，本地可接受；超大 MR 可达 MB 级，后续可做增量拉取）；引擎阶段仍无模块级进度。设计文档：`~/workspace/research_notes/review-visualization-20261117.md`（研究笔记，不在仓库内）。

## 14. 一个 hunk 允许多条 verdict（2026-11-17，未推）

- **起因**：24 个逻辑漏检里 4 个是「报了相邻问题」：一个 hunk 里两个独立问题，模型只能报一个（cal-13 GT#1/GT#3、cal-15 GT#3、cal-16 GT#3）。流水线强制一 hunk 一条，模型再厉害也报不出第二个。
- **核心改动：判决单位从 hunk 改成问题**：一个 hunk 有几个互不相关的独立问题就出几条，每条讲一个问题；没有问题的 hunk 仍出一条 not_risk；同一问题只在一处报；跨多个 hunk 的同一个问题仍是一条，用已有的 `additional_hunk_refs` 列其他 hunk。新不变量：每 hunk 至少一条；同 hunk 有 risk 就不能再有 not_risk；同 hunk 的 not_risk 至多一条；undetermined 可以和 risk 共存。
- **新字段 `issue`**：verdict 加一句话问题名（如「token 不匹配」）。模型侧必填（`VERDICT_JSON_SCHEMA` 里进 properties 也进 required，suoxie 严格模式要求二者齐全）；数据层可选（`Verdict.issue` 默认 `""`，老 review.json 照读）；`_normalize_verdicts` 缺失时从 reason 首句补，补不出记 limitation。
- **评审员（`review4/reviewer.py`）**：系统提示输出格式段「每个 diff hunk 恰好一条 verdict」改成 §4 原文（按问题出判决 + issue 要求），`_FINAL_INSTRUCTION` 同步改；`_normalize_verdicts` 补 issue、去同 hunk 多余的 not_risk（记 limitation）、重编号；`_batch_status` 的 `by_hunk` 字典改聚合（任一条判了即 judged）。`_fill_gaps` 不用改（已按集合判覆盖）。
- **数据层（`review4/schemas.py`）**：`Verdict` 加 `issue: str = ""`；`build_coverage` 改聚合（任一条判了即 judged；全是 undetermined-failed 才 failed；否则 not_executed）；`validate_review` 同 hunk risk+not_risk 并存判错、`issue` 须为字符串。
- **组装（`review4/assembler.py`）**：去重键从 `(hunk, sorted refs)` 改成 `(hunk, 归一化 issue, sorted refs)`，同 hunk 不同问题不再被当重复摘掉。
- **判重（`review4/eval.py`）**：新增 `normalize_issue`（小写、去标点、截断 80 字符）；`_verdicts_duplicate` 改成：两条都有 issue 标签时以标签为准（相同即重复，不同即不同问题，理由相似作后备）；标签缺失时（老数据）沿用旧信号（理由相似或共享引用）。**与方案 §3 的出入**：方案原文是「共享引用不再单独算重复」，但实测 cal-2/cal-3 真实重复的理由相似度只有 0.15–0.63（阈值 0.75），光靠理由抓不到，旧规则一删到底会把真实重复拆散、抬高 FP；同时旧规则按引用一刀切又会合并同 hunk 的不同问题。最终以 issue 标签为区分依据，引用信号只在无标签时保留。
- **进展与界面**：`review4/review_progress.py` 的 `hunk_states()` 每行 `verdict`（单个）改成 `verdicts`（列表，`verdict` 保留首条作兼容），`set_final` 也同步抄 `issue`；`review4/serve.py` 的 `summarize_review` 返回条目里带上 `issue`；`review4/dashboard_ui/index.html` 进展卡片 hunk 表逐条渲染（issue 标题 + badge + reason + refs）。`gate.py` 与 `judge_pilot.py` 的 `candidate_pairs` 不用改（本来就按每条 risk verdict 逐条配对）。
- **测试**：reviewer（同 hunk 两条 risk 保留、risk+not_risk 去 not_risk、重复 not_risk 去重、issue 从 reason 首句补、`_batch_status` 聚合、提示词新文案）；schemas（coverage 聚合、risk+not_risk 判错、多 risk 同 hunk 合法、issue 缺省）；assembler（同 hunk 不同 issue 保留、同 issue 同引用去重）；eval（`normalize_issue`、同 hunk 不同问题不判重复、同 issue 判重复、无标签共享引用仍分组）；review_progress（同 hunk 两条 verdict 都在行里）；serve（`summarize_review` 带 issue）；integration 里「每 hunk 恰好一条」的注释改成「每 hunk 至少一条」。
- **验证**：合成判分验证（`~/workspace/multi_verdict_judge_check.py`，结果 `multi_verdict_judge_check_result.json`）：同一 hunk 两条 risk（不同 issue、共用一条上下文引用 R-001）跑 judge 配对与打分，TP=2、FP=0、FN=0、duplicate_count=0；旧规则会把这对并成一组；同 issue 报两遍仍判为一组。Mac 上待跑：目标三单 cal-13/15/16 + cal-5 护栏，验收线是 4 个里捞回至少 2 个、FP 涨幅 ≤2。
- **方案**：`~/workspace/research_notes/multi-verdict-per-hunk-20261117.md`；评审员 Prompt 摘录已同步（`~/workspace/review4-reviewer-prompt.md`）。

## 15. 证据图谱 + 单条报告追踪（2026-11-18，用户批准，未推）

- **起因**：用户要一张知识图谱式的可视化（贴了 Neo4j 风格的图）：每个 hunk 一个节点、每条事实报告一个节点围着它；AI 审到哪个 hunk、追踪到哪条报告，对应节点高亮。
- **图谱（`review4/dashboard_ui/index.html`，详情页新卡片「证据图谱」，与「评审进展」表格并存）**：Canvas 手写力导向，零新依赖。节点：hunk 大圆（文件短名 + #n）、报告条目 R-xxx 小圆（按 kind 着色：caller 蓝、callee 青、test 绿、secret 红、type_break 橙、symbol 紫、local_capture 粉、import_cycle 黄，kind 不在表里时按 module、再 fallback 灰；未知项 U-xxx 琥珀）、全局证据与未知项各一个 hub 节点。布局：每 hunk 簇按 run id 哈希随机撒点（跨轮询稳定）、报告节点黄金角螺旋环绕自己的 hunk（半径随数量开方增长）、簇内力导向（节点互斥、边牵引）；大簇（>60 条）跳过两两互斥。交互：滚轮缩放、拖动画布平移、拖节点移动、点 hunk/ hub 收起展开、点报告节点看详情、悬停看摘要、双击空白重置视图、筛选（全部 / 正在审 / 已判风险）与全部收起展开。默认报告节点只画小点不贴文字，放大（≥1.1 倍）或条目 ≤80 或悬停/选中/被引用才显示文字。
- **实时与诚实口径**：复用 3 秒轮询的 progress 接口，后端不动。最近一次 spot_check 锚到的 hunk/报告节点发光（只在运行中）；交卷后判决引用的报告节点保持金边亮起，判 risk 的 hunk 红边、已判 hunk 绿底、被探查过的 hunk 蓝边。注意：模型只能锚 hunk 或 R-xxx/U-xxx，没锚过的报告节点不假装被读过。轮询是增量更新：节点位置/缩放/折叠/筛选/选中存在模块变量里跨轮询保留，只同步新增节点与状态，不重建布局；但详情页整块 innerHTML 每 3 秒重建一次，canvas 元素随之重建——重建后立刻按保留的状态同步重画，视觉上不闪不重置；拖图时 tick 跳过本次重建，不打断拖动。
- **R-xxx 锚点（P1 §2.2 落地）**：`reviewer.py` 的 `_validate_anchor` 增加 report_ids 参数——R-xxx 当且仅当该 id 在本轮可见的证据条目里（`evidence_item_ids(evidence)`）才放行；`_tool_spot_check` 里 read 无 path 时仅对合法 R-xxx 锚点放行（其余仍报 "read requires path"）；`_SYSTEM_PROMPT`、工具说明与 anchor 参数说明同步改成三者（U-xxx、hunk、R-xxx），并写明 R-xxx 的默认行为。`runner.py` 的 `run_spot_check` 加 `items_by_id` 参数（默认 None，老调用不受影响）：R-xxx 解析为该条目 + 其来源文件行附近代码——read 默认 path 取条目文件、start/end 取条目行号 ±25（夹紧，4000 字符输出上限不变）；rg 无 path 时搜索范围限定在条目文件内；条目无 file（rg）或无 file/line（read）时返回 ok=False 加明确错误；未知 R-xxx 返回 "unknown report item"；路径禁闭与每 MR 10 次预算一律不动。接线在 `_run_inner` 引擎跑完后：从 `report_dict["items"]` 建 id→条目映射传进 spot_check lambda。`review_progress.py` 不用改（`record_spot_check` 本就原样存 anchor；`hunk_states` 只解析 hunk: 锚点不动，图谱前端自己从 events 里解析 R-xxx 锚点）。
- **测试**：reviewer（合法 R-xxx 放行且 read 可省 path、未知 R-999 拒绝、R-xxx 不在证据里拒绝、hunk 锚点 read 无 path 仍拒绝、validator 可见性直测、提示词含 R-xxx）；integration（run_spot_check 的 R-xxx 读默认窗口行 5–55、rg 只搜条目文件、无位置条目干净错误、未知 id 错误；rg 单文件输出不带文件名，断言按内容写）。新增 9 个。
- **验证**：全量套件 536 个全过（527 + 9）。图谱验证：`node --check` 抽出的内联脚本通过；用沙箱 cal-3 真实 report.json + review.json（旧版大报告：46 hunk、2926 条目）生成真实形状的 progress 文档，node  harness（`/tmp/graph_check.js`，不进仓库）验证 `buildEvidenceGraph`：节点/边数、判决引用全能对上、运行中 R-xxx 与 hunk 锚点各亮一个、空数据不报错、力导向 258 步收敛且二次同步零移动。serve.py 烟雾测试见下。
- **已知局限**：力导向在超大报告（近 3000 节点）下首次收敛约 260 帧（浏览器里是一段不阻塞的入场动画）；图谱只反映 progress 文档里有的东西——没有证据的 hunk 是孤点；R-xxx 锚点只解析条目位置，不验证“引用支持结论”（P1 原文 likewise）。
