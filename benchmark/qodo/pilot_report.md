# Qodo 基准先导报告（review-4，cal.com）

- 日期：2026-11-13
- 状态：**2/5 个 PR 后提前停止**（按任务纠正第 4 条：修好工具后 cal-2 的
  verdict 仍全部 undetermined，不再磨完 5 个；由用户决定下一步）
- 数据：[pilot_results.json](sandbox://workspace/mr-review-poc-impl/benchmark/qodo/pilot_results.json)；
  每 PR 产物在 `benchmark/qodo/runs/cal-<N>/`（report/review/run.json、diff、gt、meta、judge.json）；
  judge prompt：[judge_prompt.md](sandbox://workspace/mr-review-poc-impl/benchmark/qodo/judge_prompt.md)（v1）

## 结论先行

| 指标 | 合计（2 个 PR） |
|---|---|
| TP / FP / FN | 0 / 0 / 13 |
| Precision | 未定义（系统一个 risk 评论都没发出，分母为 0，不是 0%） |
| Recall | 0.0 |
| F1 | 未定义 |

**这组数测的不是评审质量，而是流水线在大仓上没跑通。** 两个 PR 共 38 个
hunk 的 verdict 全是 undetermined、0 个 risk——recall 为 0 是评审员弃权的
结果，不代表“系统看了 13 个问题全判错”。Precision 连分母都没有。
先导的真正产出是下面三条系统性结论，不是 P/R/F1。

| PR | GT | risk | TP/FP/FN | P / R / F1 | 报告 items | 评审耗时 |
|---|---|---|---|---|---|---|
| cal-1（#1） | 8 | 0 | 0/0/8 | — / 0.0 / — | 9 | 585s |
| cal-2（#2） | 5 | 0 | 0/0/5 | — / 0.0 / — | 43 | 551s |

## 系统性结论

### 1. 事实引擎在外部大仓上退化（两 PR 各退一种）

| 模块 | cal-1 | cal-2 |
|---|---|---|
| ast_changes | failed（无 typescript） | done（22 items） |
| typecheck | skipped（无 tsc） | skipped（快照根目录无 tsconfig.json；cal.com 是 monorepo，根目录无统一 tsconfig） |
| impact_graph | skipped（无 codegraph） | **failed：codegraph 建索引时 `database or disk is full`** |
| test_mapping | done（命名兜底） | done（21 items；codegraph 路径同样因磁盘满失败，靠命名兜底） |
| rules / unknown_scan | done | done |

- cal-1 的根因是工具装不上：cal.com 用 pnpm `workspace:` 协议，在它仓库
  目录里 `npm install` 报 `EUNSUPPORTEDPROTOCOL`。已改成工具外置
  （`benchmark/qodo/tools/`，见第 3 节），cal-2 的 ast_changes 已恢复。
- cal-2 的 impact_graph 失败是沙箱环境限制：Runner 的快照 worktree 在
  `/tmp`，而 `/tmp` 是 **512MB tmpfs**（实测 `df`：Size 512M，Avail 506M），
  cal.com 全仓（tarball 257MB）建 codegraph 索引把磁盘写满，
  89.7 秒后失败。test_mapping 的 `codegraph affected` 同样因此失败。
  这不是 review4 的逻辑 bug，但说明大仓图索引在当前沙箱跑不起来，
  要跑通需把快照/TMPDIR 挪到大磁盘（/home/hatch 有 135G 空闲），
  或复用持久化索引。

### 2. 评审员弃权：38 个 hunk 全 undetermined、0 risk

- cal-1：模型调用多次超时（`The read operation timed out`），评审员以
  `model error` 收尾，29 个 hunk 全部未判。
- cal-2：9 次模型调用全部以工具调用结束（翻报告页 + 2 次定点核对），
  8 次请求预算内始终没交出 verdict 清单，最后修复调用也无可解析输出，
  9 个 hunk 全部记 `reviewer budget`。tokens_in 73k、tokens_out 仅 2245。
- 两个 PR 直接原因不同（超时 vs 预算内不交卷），结果相同：
  **DeepSeek-V4-Flash 经该三方端点、在 max_requests=8 的预算下，
  两次都没完成一次判断。** 注意：8 次是本次先导的设定（任务原文），
  评审员默认预算是 20 次；放宽预算是否能交卷**未经测试**，是待验证的
  假设，不是结论。

### 3. 工具外置本身已验证通过（附一个版本坑）

- 工具目录 `benchmark/qodo/tools/`（typescript/eslint/codegraph），
  跑 review4 前把 `node_modules/.bin` 加进 PATH，并在仓库里
  `node_modules -> tools/node_modules` 软链，复用 preflight 已有的
  解析顺序（快照 → PATH → origin）。
- 小仓验证（tiny_repo 夹具、无仓库依赖）：ast_changes / typecheck /
  impact_graph / test_mapping / rules / unknown_scan 全部 done，
  partial False，共 6 items（含 DEFAULT_RETRY 的 default_modified）。
- **版本坑：`npm install typescript` 默认装到 7.0.2，ts_ast.js 用的
  `ts.ScriptTarget.Latest` 在 TS 7 里没了，报
  `Cannot read properties of undefined (reading 'Latest')`，模块会
  failed。必须 pin `typescript@5.9.3`、`eslint@9.39.5`、
  `@colbymchenry/codegraph@1.6.2`（已 pin，见 tools/package.json）。
- 清理已验证：每 PR 跑完删 repo + tarball，cal-1 残留 112K、cal-2 残留 72K
  （原先单个 PR 占 787MB）。

## 这个数能说明什么、不能说明什么

- **能说明**：当前组合（review-4 + DeepSeek-V4-Flash 三方端点 +
  max_requests=8 + 沙箱 /tmp）在 cal.com 大仓先导上没有产出任何可用评审；
  事实引擎的图/类型两路在大仓上各有明确的、可复现的退化原因；
  工具外置 + 版本 pinning 这条路本身是通的。
- **不能说明**：review-4 的评审能力（一次有效判断都没发生，无从衡量）；
  Qodo 基准上的真实 P/R（样本只有 2 个 PR、13 条 GT，且 GT 以规则/合规类
  为主，与“逻辑风险”目标不完全对口——口径差异见 EVAL 清单 P0）；
  厂商数字对标（Qodo 公布的 P 63.8%/R 56.7% 是 Exhaustive 配置，
  与本次配置完全不同，不可横比）。
- P 未定义不等于 P=0：系统没发评论，所以既无命中也无误报；F1 同理未定义。

## 评测口径（可复现）

- 数据集：`benchmark/qodo/ts_subset.json`（29 个），先导取 cal.com #1–#2
  （按文件内顺序；原计划 5 个，提前停止）。
- 每 PR：gh_api 取 base/head SHA → 公开 .diff → codeload base tarball
  建本地临时仓 + git apply → review4 全链路（FactEngine + Reviewer
  max_requests=8/max_seconds=600 + Assembler + 真实 worktree 快照）。
- Judge：自搭，prompt v1，模型同为 DeepSeek-V4-Flash。先确定性匹配
  （risk verdict 的 hunk 新行范围与 issue 的 file_path + start/end_line
  重叠即候选），再逐对模型判文字是否准确描述底层问题；双条件满足算 TP，
  一个 issue 最多算一次 TP；risk 对不上任何 issue 计 FP，无命中计 FN。
  本次候选对数为 0（0 risk），judge 未发生任何模型调用——分数完全由
  确定性部分决定。
- P 分母 = 发出的 risk 评论数；R 分母 = GT 总数；F1 为调和平均。
  外部 F1 不与内部召回横比。

## 耗时与成本

- 每 PR 约 12 分钟（建仓约 1–2.5 分钟 + 评审约 9 分钟；模型调用 9 次，
  每次约 50–70 秒）。cal-1 另有一次 68 秒的 npm 失败（已废弃该做法）。
- 模型费用可忽略（cal-2 全程 tokens 约 73k in / 2.2k out，单次调用
  成本约 $0.00007–$0.0009，见 run.json）。

## 下一步选项（待用户拍板，不替用户选）

1. **先修评审员再跑基准**：放宽 max_requests（如 20，评审员默认值）
   或换模型/端点，看评审员能否交卷；或收紧 reviewer 提示，要求模型
   先交 verdict 再补核对。
2. **修大仓事实引擎**：TMPDIR/快照目录挪到大磁盘后重测 impact_graph；
   typecheck 需处理 monorepo 多 tsconfig（按改动文件所在包找配置），
   这是 review4 的待办，不是先导能绕过的。
3. **接受先导结论、换个更小的验证面**：在 tiny_repo / 小仓上先把
   “评审员能交卷”验证通过，再回大仓跑基准。
4. **直接停**：Qodo 先导到此为止，结论就是上面三条。

## 修复验证补记（2026-11-13 11:30，cal-2 重跑）

- 磁盘问题已修好并实证通过：`review4/scratch.py` 把快照、codegraph
  索引、子进程 TMPDIR 全部钉到 `~/.cache/review4/scratch`（`REVIEW4_SCRATCH_DIR`
  可覆盖），开跑前检查至少 1GB 空闲。重跑 cal-2：**impact_graph 从 failed
  变 done**，报告 items 从 43 条涨到 **634 条**（其中 impact_graph 570 条），
  `/tmp` 全程只用了 9.5MB，跑完 scratch 自动清到 5.2MB。全量测试 149 个通过。
- 但评审员仍是 0 risk：这轮 9 个 hunk 全 undetermined，原因是**模型端点连续
  超时**（`The read operation timed out`，3 次请求只回来 1 次有效响应），不是
  上轮的预算内不交卷。先导总分不变：TP=0、FP=0、FN=13，Recall=0.0。
- 代价：事实引擎从 98 秒涨到 373 秒（索引真建出来了 + 570 条图查询），
  整轮 663 秒。索引复用（按 base SHA 缓存 / codegraph sync 增量）仍是待定的
  优化项。

## curl 传输突破与首个真实分数（2026-11-13 12:39，cal-2）

- 传输改完后重跑 cal-2 评审员：**9/9 交卷，4 risk / 5 not_risk，0 undetermined**，
  只用了 2 次模型调用、53 秒。4 条 risk 都在说同一个 accepted 真假颠倒的
  bug（`hasPendingInviteByUserId` 查 `accepted: true`，与待处理邀请的
  `accepted: false` 相反），互相一致。
- Judge（suoxie gpt-6.1-terra）打分 cal-2：**TP=1、FP=3、FN=4，P=0.25、R=0.2、
  F1=0.22**；两 PR 合计 TP=1、FP=3、FN=12，P=0.25、R=0.077、F1=0.12。
  唯一 TP 是 V-009 对上 GT「hasPendingInviteByUserId 逻辑颠倒」。
- 分数要这样读：3 个 FP 是同一 bug 在不同 hunk 的评论，因行范围撞上了
  风格类 GT（单引号、行宽）被判不匹配；V-005 对 GT「onboarding 重定向条件
  运算符错误」（同一 bug 家族）judge 输出没解析出来，丢了一个很可能的 TP。
  GT 以风格/合规类为主，与产品目标（只看逻辑风险）不对口，F1 低估了逻辑
  评审质量——这是基准口径的固有偏差，见上文“这个数能说明什么”。

## 复现

```bash
cd ~/workspace/mr-review-poc-impl
set -a; . ./.env.review4-test; set +a   # key 只进环境变量
python3 benchmark/qodo/run_one_pr.py 2   # 断点续跑；跑完自动清 repo/tarball
python3 benchmark/qodo/judge_pilot.py --pr 2
```

## 中期评价：3 个 PR 后的 review 质量（2026-11-13 13:07，cal-1~3）

- 合计 **TP=3、FP=9、FN=22，P=0.25、R=0.12、F1=0.16**（cal-3 单个 P=0.25、R=0.17、F1=0.20）。但这个数失真，三个原因：
- **GT 口径错配**：cal-3 的 12 个 GT 里 9 个是风格/命名（分号引号 1 个 + 命名规范 8 个），逻辑 bug 只有 3 个。评审员按产品目标本来就不报风格/命名，所以 9 个 FN 是“按设计不报”，不是漏检。只看逻辑类 GT：cal-3 3/3 全抓到（#1 日期过滤、#2 返回值、#3 locale），cal-2 核心 bug 也抓到了。
- **同一 bug 重复报**：cal-3 的 8 条 risk 实际是 4 个 bug（import 路径不存在、locale 丢失、日期过滤不一致、updateMany 返回 void），每个在 2–3 个 hunk 各报一条。组装层去重没合并“同 bug 不同 hunk”，FP 膨胀，是 P 被拉低的最大原因，也是真短板。
- **Judge 噪声**：两次 unparseable 丢分（cal-2 V-005、cal-3 V-024，judge 首行不是干净 YES/NO；V-024 的理由明明写着 YES 却没解析出来）；judge 也不区分“重复报”和“真错报”。
- 好信号：评审员稳定交卷（cal-2、cal-3 都是 0 undetermined）；抓到的全是真问题，每条有定点核对证据；import 路径问题 GT 里根本没有，是评审员超出 GT 的发现，说明 GT 本身也不全。cal-1 的 0 分是 AMD 超时弃权，不是评审能力问题，已解决。
- 结论：F1=0.16 别当产品质量分。真正要修的三件事：① 组装层按 bug 归并去重；② 评测把 GT 分逻辑/风格两类分别算分；③ judge 解析加固（首行强制 YES/NO）。

## cal-5 零分根因：交卷通道故障，不是漏检（2026-11-13 13:23）

- cal-5：GT 5、risk 0、TP=0、FN=5。但 66 个 verdict 全是 undetermined，评审员一个都没判——**0 分是交卷通道坏了，不是判断错**。
- 链条：事实引擎正常（1411 条，impact_graph done，342 秒）；评审员前两步正常（2 次工具调用：翻页 + 1 次定点核对）；第 3 次调用模型回了 6232 tokens 文本，但 `_try_parse_verdicts` 没解析出 verdict 列表（原始输出没记日志，事后无法确定是格式偏差还是截断）；触发 structured-output repair 调用，suoxie 直接 HTTP 400 `invalid_json_schema`（定位 `properties.verdicts.items`），重试一次同样 400（确定性拒绝，不是偶发）。
- 为什么之前没爆：schema 是静态常量，cal-2/3/4 的文本回复都直接解析成功，从没走到 structured repair 这一步；cal-5 是第一次走这条路，这个 400 的坑一直埋着，只是之前没踩到。run.json 证实 cal-2/3/4 的 `final_structured` 调用都是 0 次。
- 可疑点：schema 里嵌套的 `type: ["integer","null"]` 联合类型与 `additionalProperties: false`；OpenAI 原生接受，但 suoxie 背后的实现可能校验更严，需拿同一 schema 直接调一次 suoxie 复现实测。
- 待修（未动手）：① schema 兼容性（去掉联合类型或 additionalProperties:false，实测 suoxie 接受为准）；② structured 失败时回退纯文本重试，别只重试一次就放弃；③ 记下解析失败的原始输出（截断也行），否则下次还无法归因。
- 顺带：cal-5 的 5 个 GT 里 3 个是真逻辑 bug（bookingUrl 没初始化、URL 前缀带 protocol、扩展忽略 bookingUrl），1 个错误类型规范、1 个行宽风格；即使正常交卷，能抓的也就 3–4 个。

## cal-4 零分根因：7 个 FN 里只有 1 个真漏报（2026-11-13 13:26）

- cal-4：GT 7、risk 1、TP=0、FP=1、FN=7。逐条拆开，7 个 FN 的性质完全不同：
- **3 个风格/命名**（#4 `.service.ts` 命名、#5 行宽、#6 JSON 缩进）：按产品目标（只看逻辑风险）本来就不报，评审员不报是对的，不是漏。
- **#0 分层违规**（schema 文件里加了 `cleanEmailForDisplay` 静态方法）：事实存在，但属于架构分层规范，同样在产品目标之外；评审员 V-060 判 not_risk，合理。
- **#3 对 "unknown" 调 `getDisplayEmail`**：GT 自己承认不影响功能，只是多余的正则调用；评审员 V-036 判 not_risk，可接受。
- **#1 “lost this 致运行时错误”——GT 本身是错的**：`getDisplayEmail` 方法体只有 `return email.replace(...)`，根本没用 `this`，`.map(this.getDisplayEmail)` 脱绑调用运行时无害；且该 guests 代码块是纯新增（diff 全是 `+` 行），根本没有箭头函数被删掉。评审员没报它，结论上不算错，但它也没说出正确理由（V-035 只写了 undetermined，理由还是字段覆盖；V-034 还写“风险已在其 hunk 判断”，实际上没有 verdict 真正判断过 `this` 脱绑）。
- **#2 删排序——唯一真漏报**：`return transformed.sort(...)` 确实被删了（pr.diff 第 504 行）。评审员找到了（V-041 理由写得完全正确），还做了全场唯一一次定点核对，确认顺序变输入 ID 顺序，但因报告里没有“必须按时间序”的契约证据（contracts 模块仍是 skipped 占位）而不敢判 risk，标了 undetermined。这是 Layer 0 缺契约事实 + 评审员校准偏保守，两处叠加。
- 唯一发出的 risk（V-033，正则截掉普通邮箱）是夸大误报：正则要求 `+` 后恰好 25 个字母数字，普通 plus 标签没那么长，基本匹配不上。评审员把注意力花在正则本身，却没用定点核对去验 `this` 脱绑（10 次额度只用了 1 次）；第一次调用 15 个工具调用基本都在翻报告页（308 条约 16 页），读得广、验得窄。
- 结论：#4 的 0 分不是“评审员什么都没看见”，而是口径错配（5/7）+ 一条错 GT（#1）+ 一次该判不敢判（#2）。

## 修复计划调整（2026-11-13 13:35，用户决定）

- 第 2 项（组装层按 bug 归并）太复杂，暂缓不做。review.json 里重复 risk 保留；分数层面的重复影响由第 3 项 judge 侧去重纠正（只算分，不动组装逻辑）。
- 其余三项按计划推进：探针定位 schema 400 → 第 3、4 项（judge 侧）→ 第 1 项修复 + cal-5 重跑 → 全量测试 + 重判。

## 修复落地：第 1、3、4 项（2026-11-13 13:37–13:52，用户拍板开工；第 2 项暂缓）

改动只在本地工作副本，未推 GitHub。全量测试 173/173 通过（基线 156 + 新增 17）。

### Step 0 探针结论：400 能复现，被拒的不是联合类型

- 拿 `VERDICT_JSON_SCHEMA` 原样调 suoxie Responses API：HTTP 400 复现。
  报错定位 `properties.verdicts.items.properties.hunk_ref`：
  `'additionalProperties' is required to be supplied and to be false`。
- 二分结果：(a) `page` 的 `type: ["integer","null"]` 改 `"integer"`——仍 400；
  (a2) 两个联合类型都去掉——仍 400；(b) 去掉两层 `additionalProperties: false`——
  更糟（顶层也被拒）；(c) `strict: true` + 全部属性进 required——通过（200）。
  结论：**suoxie 按 strict 形状校验**，要求每个对象都有
  `additionalProperties: false` 且 `required` 列出全部属性；联合类型没问题。
  最小通过变体（不加 `strict` 标记也通过）：`hunk_ref` 补
  `additionalProperties: false` + `required` 补 `page`；item 层 `required`
  补 `report_item_refs`、`missing`。探针脚本在 `/tmp/probe_schema.py`（临时）。

### 第 1 项：交卷通道修复（review4/reviewer.py）

- schema 按探针结论补齐（见上）；`_call_model` 对 `invalid_json_schema`
  不再重试（确定性拒绝，重试无用）；`_final_structured_call` 在 400 时改走
  一次纯文本 repair 调用（不带 response_format，`_try_parse_verdicts` 解析），
  传输类错误保留重试一次；`_try_parse_verdicts` 返回 None 时把原始输出前
  4000 字记进 limitations（review 循环的文本回复与 structured repair 回复各记一条）。
- 验证（cal-5 `--retry-reviewer`，复用 1411 条报告，259.7 秒）：
  **66 个 hunk 从全 undetermined 变成 6 risk / 51 not_risk / 9 undetermined**。
  6 条 risk 全是真的 bookingUrl bug（GT #1 缺初始化、GT #3 扩展忽略 bookingUrl
  两个家族）；9 个 undetermined 里 6 个是模型主动弃权（需确认列表接口是否保证
  返回非空 bookingUrl）、3 个是模型少交了 3 条 verdict。
- 诚实说明：这次重跑只用了 2 次模型调用，文本回复直接解析成功，**没走到
  structured 调用**，所以 schema 修复本身是探针验证的（200），不是这次 live
  跑验证的；纯文本回退路径由单元测试覆盖（stub 模拟 400 后走文本调用并找回
  verdict；传输错误不走回退）。

### 第 3 项：judge 加固（benchmark/qodo/judge_pilot.py + judge_prompt.md）

- 解析：`parse_judge_answer` 取首行开头的 YES/NO token（`^(YES|NO)\b`，
  大小写不敏感），`"YES 肯定..."`、`"YES。"` 都算 YES；其余记 unparseable
  并存原始输出前 300 字。prompt 升 v2（首行只写 YES 或 NO 三个字母，
  解释放第二行；system 与 user 模板各加强一遍）。
- 去重（只算分，不动 review.json）：`review4/eval.py` 新增
  `group_duplicate_verdicts`（可复用，留给以后 assembler 用）——共享报告
  条目引用，或 reason 文本高度相似（difflib ≥0.75 且共享标识符，或 ≥0.85）。
  计分按组算：一组任一成员 YES 即为该 issue 的 TP；一组全不命中只算 1 个 FP；
  其余成员记 `duplicate`，不进 FP、不进 P 分母。
- 两处与原计划的偏差（有实测依据）：① 0.75 文本阈值在真实数据上**一组都分不出来**
  （同 bug 的 reason 最相似一对才 0.65）；真正起作用的是共享报告条目引用——
  cal-3 的 8 条 risk 正好并成 4 组，cal-2 的 4 条并成 2 组（V-006 只引用测试文件
  的条目，分不开）。② 去重放在计分层按组算，而不是匹配前删成员——因为 cal-2
  的 TP 来自 V-009 而不是每组第一个成员 V-002，删成员会丢 TP。
- 测试：`tests/test_review4_judge.py` 13 个（解析 6、去重 4、计分 3，
  含 cal-2/cal-3 真实 reason 夹具）。

### 第 4 项：GT 分类计分（benchmark/qodo/gt_categories.json）

- 映射文件按 repo+PR+issue 序号标 logic|style|undecided，覆盖全部 29 个 TS PR
  （171 个 GT）：logic 95、style 68、undecided 8。规则初分：rule_name 或标题含
  naming、Biome、format、lint、分号、引号、缩进、行宽、Tailwind、JSX props、
  strict equality、let/const、package manager、kebab-case、default export → style，
  其余 → logic。
- 计分：`score_from_pairs` 按类别分别算 TP/FP/FN/P/R/F1，外加总分。FP 归属：
  判 NO 的对有对应 GT issue 的算进该 issue 的类别；完全没撞上任何 GT 的 risk
  记 unmatched，只进总分 P。
- 离线重算表（只用已有 judge.json，不调模型；v1 判分 + 新计分规则）：

| PR | 旧 TP/FP/FN | 新 TP/FP/FN | dup | unmatched | logic TP/FP/FN/R | style TP/FP/FN/R |
|----|------------|------------|-----|-----------|------------------|------------------|
| cal-1 | 0/0/8 | 0/0/8 | 0 | 0 | 0/0/4/0.00 | 0/0/4/0.00 |
| cal-2 | 1/3/4 | 1/1/4 | 2 | 1 | 1/0/1/0.50 | 0/0/3/0.00 |
| cal-3 | 2/6/10 | 2/2/10 | 4 | 1 | 2/1/1/0.67 | 0/0/9/0.00 |
| cal-4 | 0/1/7 | 0/1/7 | 0 | 1 | 0/0/2/0.00 | 0/0/3/0.00 |
| cal-5 | 0/0/5 | 0/0/5 | 0 | 0 | 0/0/3/0.00 | 0/0/1/0.00 |
| **合计** | **3/10/34** | **3/4/34** | **6** | **3** | **3/1/11，P=0.75、R=0.21、F1=0.33** | **0/0/20，R=0.00** |

- 读法：去重后 FP 从 10 降到 4（6 条是重复报）；logic 类 P=0.75、R=0.21——
  评审员报的基本是对的（报 4 条只错 1 条），但逻辑 GT 只抓到 3/14；
  style 类 R=0 是按产品目标不报风格，本来就该是 0；undecided 3 个 FN
  （cal-4 #0、#3，cal-5 #0）待定类。
- 注意：cal-5 的重算用的是旧 review（0 risk）+ 旧 judge.json；重跑后的新
  review（6 risk）未判分（见下），所以这张表不含新 review 的分数。

### 未定类清单（等用户定，8 个）

- cal-4#0 Handler logic mixed in schema file（分层架构，非运行时 bug）
- cal-4#3 Unnecessary regex processing on literal "unknown"（性能异味，GT 自认无功能影响）
- cal-5#0 Generic Error without typed codes（错误类规范，无运行时行为描述）
- cal-15#0 Validation logic mixed with schema types（与 cal-4#0 同规则）
- cal-15#7 Throws generic Error instead of typed/custom error（与 cal-5#0 同规则）
- cal-15#5 Test imports Jest-specific library（测试框架规范）
- cal-16#4 E2E tests use Jest APIs instead of Vitest（测试框架规范）
- ghost-10#0 Strict mode disabled in TypeScript config（tsconfig 合规，无行为 bug）

### 用户决定：重判取消（2026-11-13 13:52）

- 原计划重判 cal-2、cal-3、cal-5 已取消，不跑 judge_pilot.py（非 dry-run）。
  cal-2/cal-3 不重判，cal-5 新 review 不判分、不算 P/R/F1。
- `pilot_results.json` 总分保持原样（TP=3、FP=10、FN=34，P=0.23、R=0.081、F1=0.12），
  未被新 judge 结果覆盖。上面分类分表是离线重算（旧判分 + 新计分规则），
  不是新的总分。
- 附记：修复过程中一次 `--dry-run --pr 3` 曾覆盖 `runs/cal-3/judge.json`
  （dry-run 也会写该文件）；已从 `pilot_results.json` 的 prs["cal-3"] 原样恢复
  （TP=2、FP=6、FN=10，3 对判分含 1 个 YES、1 个 unparseable），并用恢复后的
  文件重跑离线重算验证表不变。
