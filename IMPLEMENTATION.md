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
    contracts.py       # 模块 6：契约证据（2026-11-14 已实现，见 §10 末）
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

1. **评审员不经过 Pi。**运行器直接调模型 API 做 tool loop。理由：评审员只要 2 个工具（`get_report_page`、定点核对的读文件/rg），且预算执行与核对代执行必须由运行器控制；经 Pi 要多一层扩展与 MCP 接线，且 Pi 的工具面不受运行器硬约束。模型接入（网关、凭据、models.json）不变。
2. **评审员的工具面只有 2 个。**`get_report_page`（取报告分页，选择，不是收集）与定点核对（读文件/rg，≤10 次，必须锚定未知清单条目或 undetermined 判断，不许调图、不许调搜索）。其余一切由事实引擎算好。
3. **报告 token 预算起始值 30k，估计方法 chars/3（保守），可校准。**超预算分页，取页计入评审员预算。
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
- **评审员按次接线**：Runner 在评审员阶段前按本次 report/snapshot 设置
  `reviewer.get_page`（`report.get_report_page`，每页 20 条）和
  `reviewer.spot_check`（`run_spot_check`：路径禁出快照，read/rg 输出各
  截断 4000 字符，rg 最多 50 行；rg 不可用时回落 grep）。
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
        `reviewer.get_page` 按批重绑（`page_resolver`）；无
        resolver 时分页仍走全局报告。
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
