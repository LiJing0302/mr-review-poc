# 本地多 Agent MR Review PoC

> 从仓库克隆后，先执行 `npm ci` 安装依赖，再执行 `mkdir -p config && cp examples/models.json config/models.json` 创建本机模型配置。模型 API Key 使用环境变量或工作台输入。本地凭据、真实 MR 示例、历史运行和下载工具不随仓库提交；Codebase Memory 二进制需另行安装配置。

## 本地可视化工作台

在本机启动：

```sh
cd /Users/lijing/Documents/Codex/2026-11-06/files-mentioned-by-the-user-poc/outputs/mr-review-poc
python3 dashboard/server.py
```

打开 `http://127.0.0.1:8765`。工作台显示历史运行；新运行展示固定快照、建立索引和变更探索三个节点，历史运行保留原有的遗漏检查节点。节点状态、产物、事件和控制台日志会自动刷新；模型发现需要人工判断。

点击“新建评审”，填写 MR 链接和本地仓库路径，再点击“读取信息”。GitLab API 需要对应仓库的访问权限；如需提供 GitLab Token，可在页面中临时输入。读取失败时可以手工填写固定 SHA，已收录的历史示例仅作为可能过期的回退。链接必须与本地仓库 origin 对应。选中获取缺失对象时，程序会从 origin 获取对应 MR 和目标分支，不会更新当前检出分支。模型密钥可从服务进程的 `HAIER_MODEL_API_KEY` 继承或在页面临时输入，不写入任务记录。每次启动都会调用模型，按所选模式消耗 token。

工作台只监听本机，关闭服务后页面不可用；正在执行的评审进程可能继续运行。重启后若无法确认其进程状态，会显示“已中断”；多 Agent 流程不支持失败恢复，应新建运行。运行器的输入、模型配置或代码变化后不能复用旧检查点，应创建新任务。默认目录为 `runs/dashboard/`。

本目录隔离安装 Pi 1.5.0、CodeGraph 1.6.2、Pi CodeGraph 扩展、Node 22.21 和 ast-grep。旧流程保留 `skills/mr-review/SKILL.md`；新多 Agent 流程为分发和各探索方向分别加载平台角色指令。CodeGraph 扩展提供 `codegraph_explore`。工具和模型不使用 Codex 模型替代。

## 当前状态

- MallApp 主检出：`/Users/lijing/haier/MallApp`。首次 CodeGraph 初始化 10.69 秒，最大 RSS 1,941,012,480 字节（约 1.81 GiB）；随后无变更 sync 1.02 秒，最大 RSS 141,606,912 字节。索引为 1,677 个文件、42,761 个节点、102,891 条边。时间是本机单次观测，不是性能基准。
- 采用用户确认的 MR !5114，其 123 个变更文件并非小样本。`examples/mr-5114.json` 的 base 和 head 来自合并提交的两个父节点，源/目标分支和描述来自 MR 页面。
- 用户选择 Qwen3.8-27B；MR !5114 的真实试跑已结束但未通过验收：未调用 CodeGraph 图查询，最终输出因 token 上限截断，不是有效 JSON。参见 `runs/mr-5114/试跑记录.md`。独立的真实模型连通性测试在明确指令下成功调用图工具。盲测与召回率尚未完成。
- !4992 已使用 DeepSeek-V4-Flash 真实试跑；比较基准已修复，但仍未调用图查询且最终 JSON 被截断，见 `runs/mr-4992/试跑记录.md`。
- 临时 Git 仓库与本地模拟模型完成端到端测试：新建 worktree、构建索引、加载 Pi 扩展、成功调用 `codegraph_explore`、保存结构化 JSON。模拟测试不能证明真实模型或真实评审效果。

## 子 Agent Markdown 配置

平台默认子 Agent 定义位于 `agent_definitions/`，每个文件包含职责、派发条件、不派发条件、探索方法和停止条件五个二级标题。运行器启动时校验并固化有效 Markdown 与摘要：Agent 1 只获得前三项派发目录，子 Agent 获得同一快照中的完整指令。工作台的 Agent 配置支持按仓库编辑 Markdown 覆盖、恢复默认（清空覆盖），以及启停内置方向；仓库专属 Agent 可使用自动生成的模板或覆盖它。补充指令和 Markdown 均受平台固定约束限制，不能改变工具权限。旧运行继续展示其原有记录。

## 配置并运行

DashScope 模型 `qwen3.6-plus`、`qwen3.7-plus` 和 `qwen3.8-flash` 已配置为 `dashscope` provider，使用环境变量 `DASHSCOPE_API_KEY`，也可以在工作台运行时输入 API Key。服务地址为 `https://dashscope.aliyuncs.com/compatible-mode/v1`；具体模型可用性和权限以对应账号和服务端为准。当前上下文窗口暂按 128000、最大输出暂按 8192 配置，使用前请依据服务端实际限制调整。

新建评审可控制 DashScope 的 `qwen3.8-flash`、`qwen3.7-plus` 和 `qwen3.6-plus` 思考模式，默认关闭：各 Agent 及必要的格式转换请求均发送顶层 `enable_thinking: false`；开启时发送 `true`。设置在启动时固化到运行信息和运行身份。`qwen3.7-plus` 和 `qwen3.6-plus` 的开关尚未进行真实模型验证；其他模型开关不可用，其思考行为由供应商决定。命令行可加 `--thinking-mode on`；上述模型不填时默认关闭。

工作台的“代码分析方案”可选择既有 CodeGraph 或 Codebase Memory。后者使用本项目 `.tools/codebase-memory-mcp-0.12.1/` 的本地二进制（macOS Apple Silicon），从 Git 固定 worktree 构建独立的 head、merge 索引，使用 `fast` 索引模式；该模式及图查询可能遗漏文件和动态关系，状态和限制须人工核查。索引放在 `.tools/codebase-memory-cache/`，评审结束后会保留供检查。模型只获得本阶段索引的只读查询工具，不能通过 MCP 删除或重建索引；`detect_changes` 的默认基准不替代固定 SHA 的 Git diff。Codebase Memory 构建失败时任务直接失败，不会伪装成 CodeGraph 或悄悄降级。切换方案或升级二进制会改变运行身份，旧运行不能直接恢复。

本机安装的 Codebase Memory 发布包版本为 v0.12.1，darwin-arm64 包 SHA-256 为 `9bfcbe38414b47969a3e1d1c1999f5357409387c86fa3d24221b5458267660d2`；已按 GitHub Release 元数据校验。其他机器应从该项目官方发布页获取对应版本并校验，当前固定路径需要按平台调整。请勿将二进制或本地索引当作源码提交。

模型市场页面显示接口为 OpenAI 兼容 `https://modelapi-test.haier.net/model/v1/chat/completions`，模型 ID 为 `DeepSeek-V4-Flash`。配置文件 `config/models.json` 使用环境变量 `HAIER_MODEL_API_KEY`，不存储密钥；`examples/models.json` 是相同的示例。必须为该 key 开通模型权限。请勿将密钥提交到 Git 或贴入日志。 该模型通过 `samplingParams` 向所有阶段的请求发送 `chat_template_kwargs: {"enable_thinking": true, "reasoning_effort": "high"}`；这是服务端自定义参数，与 Pi 日志中的 `thinkingLevel` 是不同设置。是否生效取决于网关和模型服务。更改该配置会改变运行身份，已有运行不可直接恢复。

可选服务商 `suoxie` 的 `gpt-6.1-terra` 通过 Responses API 接入；在工作台填写该服务的密钥，或在启动服务前设置 `SUOXIE_API_KEY`。密钥仅注入当前进程，不保存到任务记录。Pi 使用流式 Responses、工具调用和 `store: false`；回退格式转换要求服务兼容 Responses JSON Schema。配置的 128000 上下文及 8192 输出上限是试运行值，需以服务商实际限制为准。仓库代码和评审内容会发送给所选模型服务。

当前配置将 `maxTokens` 设为 32,768，`contextWindow` 保持 300,000。内部网关已接受请求上限为 32,768 的短回复，但这不能证明其实际最大输出或上下文容量；用户提供的模型原生 1,000,000 上下文也不等于内部部署的已验证限制。`metadata.json` 记录每次运行使用的这两个配置值。若结果仍以 `length` 结束，仍须视为不完整，检查网关限制并考虑分段输出；增加上限不保证完整输出。

Agent 1 保持工具调用，不在探索请求启用 response_format JSON Schema。Agent 1 完成后先严格解析 JSON；仅解析或校验失败时，单独启动无工具的 Schema 转换，并保留原文、转换事件及原探索会话。探索子任务改用带类型定义的 finish_exploration 工具提交结果，校验错误在原会话明确返回；不再启动额外的全报告格式转换。Agent 1 原文缺少可验证的 tasks 数组时不通过转换猜测任务；转换不得增删或更改 tasks。转换结果必须通过严格 Schema 和业务校验；原文可结构化解析时逐项比对，原有内容丢失、改变或重复字段冲突时失败；数组允许调整顺序，新增实质内容时标为未经验证。原文无法结构化解析时标记转换完整性未经验证，结果标为有局限并提示人工对照原文；新多 Agent 流程不支持失败恢复或重试；转换后无法验证完整性时明确标记限制。

在终端运行（zsh，输入时不显示密钥）：

```sh
cd /Users/lijing/Documents/Codex/2026-11-06/files-mentioned-by-the-user-poc/outputs/mr-review-poc
read -rs 'HAIER_MODEL_API_KEY?请输入已授权的模型 API key：'; echo
export HAIER_MODEL_API_KEY
python3 review.py \
  --repo /Users/lijing/haier/MallApp \
  --input examples/mr-4992.json \
  --provider haier-internal --model DeepSeek-V4-Flash \
  --agent-dir config --output-dir runs/mr-4992-new
unset HAIER_MODEL_API_KEY
```

每次新实验使用新的输出目录和唯一 run ID，允许同一 MR/head 切换模型反复运行。程序在仓库兄弟目录创建固定 head 的 detached worktree，尝试为该 worktree 初始化和同步 CodeGraph 索引，保存并检查 `status --json`，再启动 Pi。通用模式下索引或扩展不可用时记录原因，并提示模型使用可用工具继续、将无法闭合的问题列为未确认风险；这不是 CodeGraph 实验。模型获准运行 `bash` 以使用 git、rg、ast-grep 和 tsc；“只读”是 skill 的行为要求，不是操作系统沙箱，运行前应确认适合该环境。worktree 和评审记录默认保留供检查；使用 `python3 review.py --cleanup-run <运行目录>` 清理：先检查所有 worktree 都未修改，再移除 worktree；运行结果保留，不使用 force。

Agent 1 审查固定 diff，将有直接代码依据的发现作为候选，发现需要外扩的线索时立即通过派发工具提交任务，由运行器按并发上限启动或排队，无需等 Agent 1 结束。任务按需分配给数据与状态流、调用与行为链、接口与跨边界契约、构建与运行环境，或当前仓库启用的专属大类。仓库专属大类在工作台管理，保存在平台配置中，按本地 Git 根路径隔离，不提供额外权限。工作台可查看各角色默认指令、编辑按仓库隔离的补充指令并恢复默认补充内容。启动时固化角色有效指令及摘要、配置和并发数（默认 3，最大 3），每个探索任务是同一固定 head worktree 上的独立 Pi 会话。任务部分失败时保留成功结果和未完成范围，全部已分配任务失败则终止；不实现任务恢复。本期不运行遗漏检查，未闭合风险保留。目标分支偏离 diff base 时，探索没有检查合入快照，合入影响标记为未评估。候选及未确认风险直接交由人工判断；所有探索 Agent 无需寻找反例或反复证明结论。

Agent 1 的初始请求直接包含运行器准备的固定 diff、MR 信息及各探索方向，不再调用工具列目录、确认 Git 状态或读取整份变更文件。小 diff 一次完整提供；大 diff 按 16,000 字符以内的固定页面读取，所有页面及摘要保存为 `agent-1.diff-input.json`，未读取全部页面不能标为完成。运行器自动记录已交付页面；Agent 1 仅需记录明确受限的变更块，不逐块生成覆盖回执。它可读取固定 diff、记录受限范围、派发和追加线索，不加载通用读文件、命令、搜索、图查询工具或业务仓库的 AGENTS.md。需要 diff 外证据时按本次变更的具体影响派发，不为未改动的访问方式或仅相似的页面创建全面排查任务。探索 Agent 使用下述专用证据工具；应用层工具分工仍不等于操作系统沙箱。

派发工具保存完整任务正文；运行器成功接收的任务回执是执行依据。Agent 1 报告中的 `tasks` 仅作一致性对照：未实际接收的编号记录为未派发限制并保留原始报告，报告遗漏但已接收的任务继续执行；不为修正编号强制模型重试或伪造任务。其他引用未知任务的结果保留并提示人工核对。

`agent-1.phase.json` 保存输入摘要、派发回执对照、已读页和模型请求计数。`agent-1.timing.jsonl` 保存时间、工具数量、是否指定派发工具，以及供应商流事件中工具调用片段的计数；不记录密钥、请求正文、工具参数或思考内容。该计数用于对照供应商流与 Pi 事件，不能证明更早的 HTTP 字节内容。

新运行在变更探索后直接生成 `review.json`，不启动独立候选复核，也不生成逐项主张；结构和引用校验仍会执行。证据不足或任务受限时保留限制与待人工确认风险。历史运行中的复核报告和人工裁决工具仅供查看与离线分析，不参与新评审。

运行器计算两套固定基准：MR 自身 diff 使用 `diff_base_sha` 到 head；用户可提供经 GitLab 核实的 `diff_base_sha`，否则使用唯一 merge-base 并标为未对照 GitLab。模拟合并使用固定目标提交与 head，成功时用目标提交对合并 tree 生成合并后影响；冲突时记录冲突且不伪造成功结果。图索引仅对应 head；目标已分叉且合并干净时，程序将合并树写为仅本地使用的 detached commit 和第二个 worktree，不发布任何引用或提交。合并 worktree 使用读取和搜索，不借用 head 图索引。`metadata.json` 记录基准来源和合并状态，`mr.diff` 和 `merge-impact.diff` 分别保存两种比较；模型必须区分证据的版本。

若要专门验证 CodeGraph 调用，在 `review.py` 命令中添加 `--require-codegraph`：索引或扩展不可用时中止；评审结束仍没有成功的图调用时，该实验标为未通过，同时保留已有的候选与运行记录。

目标分支偏离 diff base 时，模拟合并产物仅作为固定快照材料保留；多 Agent 探索未检查该合入快照，不声称合入影响已覆盖。CodeGraph 查询限制保留在探索证据及最终报告中；调用成功不等于覆盖完整。

变更探索按具体影响问题选择调用、数据流或契约追踪，并在证据足够、关系被排除或问题无法闭合时停止对应路径；未检查范围必须标为未确认。CodeGraph 优先使用具体查询与 `maxFiles=3`，模型可按需扩大。图工具返回超过 6000 字符时，Pi 将本次工具返回的原文保存在运行目录 `tool-results/<阶段及次数>/`，模型先收到明确标记不完整的预览，可通过 `read` 分段读取原文。CodeGraph 本身也可能限制结果，原文不代表全量依赖；不能将预览或受限结果作为无其他调用方的证明。归档失败则原样保留结果。该处理作用于探索阶段的 CodeGraph，不限制其他工具输出。运行身份包含提示词和扩展版本，改动前的运行不能直接按新身份恢复。

输出包括 `metadata.json`、`state.json`、`index.json`、每阶段每次尝试的 prompt/events/stderr/response、阶段检查点、合并 `events.jsonl`、`review.json` 和 `run.json`。事件流可能包含私有代码，目录权限限制为当前用户。程序检查 JSON 必要字段和发现的基本结构；默认不强制调用 `codegraph_explore`，工具状态在 `run.json`、`exploration-evidence.json` 和复核报告中单独记录。索引就绪并不证明工具实际加载或被使用；调用成功也不能证明探索覆盖完整。`run.json` 保留工具调用、时间和模型返回的 token/成本数据；零费用不等于免费，内部模型未配置价格或未返回 usage 时可能为零。自动化不声称能判定工具是否漏调，需人工结合轨迹核查。

可以从已有运行记录生成离线可视化：

```sh
python3 visualize_run.py runs/mr-4992 --output runs/mr-4992/评审过程.html
```

页面区分 MR 变更文件、日志中提及的 diff 外文件和成功 `read` 工具读取的文件，展示快照、阶段耗时、调用及候选发现。文件提及不代表已阅读或完成评审；shell 内读取不会被标记为 `read`。文件匹配使用原始仓库的固定 base/head/target/merge 对象清单；清理 worktree 后仍可查看，前提是原仓库对象仍存在。页面包含私有代码证据，应保存在可信的本地目录。

变更文件清单来自 Git 结构化变更记录，支持重命名及二进制文件；重命名前后路径均可在表中出现，顶部按一次变更计数。附加复核报告时会校验 MR、快照、候选和未确认风险，不匹配则拒绝生成页面。

处理其他 MR：复制 `examples/mr.json`，填入 MR 链接、标题、描述、源/目标分支和完整 base/head SHA。base 记录实际评审时的目标分支提交，不要随分支移动。当前不自动请求 GitLab API、拉取缺失提交或回贴 MR。评审前先保证提交对象已在本地。历史 MR 的两个合并父提交仅在确认为真实对应快照时才可用。

## 历史复核记录的盲测与人工评分

以下工具面向历史复核报告；新流程直接输出探索候选供人工判断。

复核后生成的 `verification/human-adjudication.template.json` 是**待人工填写的空模板**，不传给模型。人工应逐项填写 `human_verdict`（`supported`、`false_positive`、`unconfirmed`）及证据；对于 `supported`，还需填写 `human_category`：`confirmed` 表示 MR 引入或扩大、`preexisting` 表示既有且 MR 未扩大。误报和未确认条目的 `human_category` 为 null。逐条裁决原始风险；`ground_truth` 每个受影响文件包含 `file`、`relationship`、`evidence` 和已被人工确认的 `found_by` 候选 ID 数组。可选的 `found_in_trace` 是对象 `{"call_id":"阶段前缀:工具调用ID","relationship_evidence":"该调用如何发现真实影响关系"}`。程序验证调用确实存在且成功，人工仍须核实语义；普通非空字符串不再计入召回。单纯提及路径或搜索命中不算发现，不能确认时留空。文件召回包括有支持候选或有此轨迹证据的文件；`trace_only_files` 单独列出仅在轨迹中找到、没有关联受支持候选的文件。该字段由人工声明，并非自动证明。填入裁决人、时间、`ground_truth_status: complete`、`status: complete` 和标准答案来源 `ground_truth_provenance`（`sealed_before_review` 或 `retrospective`）。仅部分核实的条目保持 `unconfirmed`；事后构建的答案不是盲测。然后执行：

也可先生成本地人工表单，在浏览器中填写并导出 JSON：

```sh
python3 human_review.py --review <运行目录>/verification/verified-review.json \
  --output <运行目录>/verification/人工裁决.html
```

表单在本地处理数据，并使用浏览器本地存储保存草稿；也可导出草稿，稍后在同一评审表单中导入。导入会先检查 MR、快照指纹和条目结构，并在替换当前草稿前请求确认；导入后的状态仍是待完成。导出的文件含私有评审内容，须妥善保管。导出“已完成”前表单会检查必填项，评分脚本仍做最终检查。浏览器可能限制本地存储或下载，此时可直接填写 JSON 模板。自动化环境的浏览器安全策略可能不允许打开 file URL，生成人员需在可访问的本机浏览器中自行打开。

```sh
python3 adjudicate.py --review <运行目录>/verification/verified-review.json \
  --human <人工填写的裁决文件> --output <评分结果.json>
```

裁决或标准答案未完成时不会计算真实召回、支持率和误报率，也不会输出人工分类结果。验证通过后，评分 JSON 的 `human_classified_findings` 按人工结论分别列出已确认、待验证、已有问题和误报，保留人工证据；模型标签不会自动转成人工标签。评分仅是对人工提供的答案作算术汇总，不会自行发现被遗漏的标准答案；不能将模型的分类直接填作人工结论。模板内 fingerprint 绑定 MR 快照和候选，防止将其他运行的裁决误用于本次；它不能证明裁决人或标准答案真实可靠，来源是人工声明。旧版手填文件若有 `supported` 条目，需要补充上述 `human_category` 后再评分。

在与评审输入隔离的目录准备标准答案。对每个 MR 用上面的 `adjudicate.py` 命令生成完成的评分结果 JSON，人工表单中的可选样本类别用于分类统计。然后聚合这些**评分结果**：

```sh
python3 score.py /path/to/adjudication-result-1.json /path/to/adjudication-result-2.json
```

聚合器拒绝未完成结果及同一配置下重复样本，按模型/prompt 配置和标准答案来源分别分组。不同配置的总体值仅作汇总，模型对比应查看 by_configuration；事后整理样本与预先封存样本分列 by_provenance。旧版手工汇总 JSON 不能直接作为聚合输入；须用当前裁决文件重新运行 `adjudicate.py`。

同一 MR、同一固定快照和配置的重复运行只可计为一个样本，即使候选内容不同。旧评分结果没有快照身份时按同一 MR 保守判重；若需区分不同快照，请使用原复核报告和人工裁决文件重新运行 `adjudicate.py` 生成评分结果。
指标 schema v2：`supported_precision`/`precision_among_decided` = supported/(supported+false_positive)，未确认项另计 `unconfirmed_rate`；`supported_rate` = supported/全部候选。旧版 supported_precision 的含义已更正；比较历史记录时先重新评分。输出总体和分类文件召回、MR 引入/扩大与已有问题数量、误报数和已核实风险中为真的比例；分母为零时为 `null`。人工应另外核查每类工具是否漏调、发现但判断错误的情况、样本分类覆盖、重复文件和每条标准答案的证据；不要把示例评分当成真实结果。80% / 60% 阈值仍属草案，不自动得出部署结论。


## 历史 v2 运行恢复与状态

本节仅描述旧协议的历史能力；当前多 Agent 协议不支持探索失败恢复。

失败后用相同命令和输出目录追加 `--resume`：已成功且检查点完整的探索阶段复用；失败阶段保留旧尝试并重跑；核验仅重试缺失或无效条目。输入快照、模型配置、实现或 prompt 改变时拒绝恢复，应新建实验目录。凭证轮换不改变模型配置指纹，凭证本身不写入身份记录。并发执行同一目录会被本地锁拒绝。

默认索引命令超时 300 秒，单次探索 900 秒；可用 `--index-timeout`、`--exploration-timeout` 调整。超时终止该次运行拥有的进程组，包含 shell 工具子进程。阶段状态和耗时写入 state.json，失败日志不会被覆盖。

响应必须是唯一 JSON 对象，重复键、非有限数、前置示例、额外对象、代码围栏均拒绝。summary 已包含人类总结。跨版本文件路径用 Git rename detection，行号仅在未变文本块中映射；无法映射时片段为空，应查对应 diff/Git 对象，不猜行号。文件不存在可使用 absence 引用并由 Git 对象验证。

历史复核不再生成 fully_verified。structurally_complete 只表示候选的结构与引用检查通过；completion 分别记录 candidate_verification（零候选为 not_applicable）、exploration_coverage（not_established）、unconfirmed_risks 和 human_review。工具轨迹和结构检查无法自动证明语义正确或探索完整。人工裁决绑定候选及快照；模型报告另外带 report_fingerprint，证据或模型变化时复用人工结论会明确提示。

保留“必要主张全部闭合才可拒绝候选”的保守策略，决策表与 claim_policy 版本写入核验身份。不会为特定 MR 增加问题关键词或固定工具配额。合并冲突写为未确认风险，不伪造合并快照。当前多 Agent 流程不运行遗漏检查；真实模型准确率仍需独立标准答案评估。


### 探索子任务的输入、证据和结束协议

评审范围聚焦本次变更引入的代码逻辑和技术风险，不评价样式或视觉效果是否正确，也不判断业务需求或验收规则。界面文件中的异常、崩溃、数据处理、接口兼容性等技术风险仍需检查。该范围通过 Agent 指令约束，模型结果仍需人工核查；新运行会固化指令快照，历史运行保留原结果。

每个子任务启动时，运行器直接提供该文件的固定 diff 第一页和变更块附近的局部源码（最多三个片段），标明未展示页/范围。模型不用读取任务 JSON、列目录、运行 Git 或确认环境。平台角色指令使用专属 system prompt；所有探索子任务使用 `--no-context-files --no-skills`，不自动加载业务仓库 AGENTS.md 或通用编码助理提示。仓库领域知识仍通过启动时固化的角色补充配置生效。

聚合影响链 Agent 处理同一风险目标下跨多个方向且相互依赖的线索；单方向问题仍由专项 Agent 执行。Agent 1 持续审查固定 diff 并即时派发，也可将新线索追加到活动任务。追加和任务闭合使用同一锁，未领取或未给出独立结论的追加线索不能被静默标为完成；任务闭合后应派发带 `parent_task_id` 的补充任务。

探索 Agent 针对调用关系优先用选定索引定位符号和调用方向，只在图查询失败、覆盖不足、符号有歧义或有具体动态引用缺边依据时进行限定范围的文本补查。图查询结果及其空结果不证明完整覆盖，仍需读取相关源码核对。任务按启动时配置的时间上限运行，专项和聚合任务默认各为 900 秒，可在工作台分别调整；默认在达到上限的 80% 时提醒收敛，该比例也可调整。硬上限触发后任务标记未完成，保留已存储证据。运行指标含模型请求轮数、工具调用次数和工具返回字节数；这些指标不是覆盖率或结论正确性证明。

子任务可使用任务证据工具、`read`、`bash`、`grep`、`find`、`ls`，以及 Codebase Memory 模式下绑定固定 head 项目的只读查询工具。模型根据分配问题自行选择工具；指令要求仅围绕任务和停止条件执行只读查询。bash 具有实际命令执行能力，提示词及现有检查不构成系统级沙箱。直接工具结果保存为任务证据并返回证据编号；较大结果存档并提供截断预览，不能将局部结果视为完整覆盖。

CodeGraph 仍通过 `review_graph` 查询；Codebase Memory 只读查询工具可直接调用，也可通过 `review_graph` 使用。工具绑定本次 head project；索引建立、删除及运行轨迹写入等管理操作不会暴露给模型。`detect_changes` 仅供辅助，不能替代固定 SHA 的 Git diff。`review_graph` 保留共享缓存；直接查询不经过该缓存。工具轨迹和共享证据不证明评审覆盖或结论正确。

每个子任务必须提交 `resolution`：`confirmed` 表示发现具备触发条件和不良影响的本次缺陷候选，`ruled_out` 表示分配风险已排除，`limited` 表示有无法闭合的停止条件。后者必须保留未闭合条件和开放问题/风险。模型通过 `finish_exploration` 提交整个结果，运行器核验字段、候选归属和证据编号后关闭任务；该工具终止自动追问，不再另生成一遍报告。关闭后的证据请求被拒绝，原始事件和模型的实际 stopReason 保留。普通正常行为不作为候选；既有问题记录为问题/风险，需求未知保持待确认。

探索子任务的候选必须包含 `trigger`、`adverse_impact`、`change_origin` 和 `evidence_ids`；Agent 1 的直接候选使用固定 diff 位置，不编造子任务证据编号。顶层 `expansion_trace` 是字符串数组，候选内的同名字段兼容非空字符串或非空字符串数组，原样保存。字段完整性检查不能代替人工对候选语义的判断。

Agent 1 的工具探索请求通过 Prompt 明确 JSON 字段协议，不携带 `response_format`，避免当前端点中工具声明与严格 Schema 的兼容性问题。返回后脚本按字符串、转义和嵌套容器边界提取唯一完整 JSON，支持裸对象、说明文字和 Markdown 包装；不会从截断父对象中取子对象，不会在多个结果中随意选取。随后核验必需字段、类型及候选结构；符合要求时直接采用，额外字段保留。

仅提取或结构校验失败时，Agent 1 发起一次独立无工具格式转换请求，使用 `json_schema` 和 `strict: true`，不重新探索或复核。格式转换 Schema 根据可解析原文扩展，以保留额外字段；转换后再次校验，不能删改原有事实或已有任务 ID。缺少 `tasks` 时，仅允许依据运行器保存的真实派发记录补齐；没有关联任务的问题/风险使用 `task_ids: []`。未知、重复或与实际派发不一致的任务属于执行问题，不靠格式转换修正。无法程序化确认原文内容完整保留时明确记录 `preservation=unverified` 和结果限制；多份冲突结果、冲突重复值或内容丢失仍失败。API失败、超时和未完成响应不触发转换。原始响应、提取结果、转换响应和校验错误分别保存；探索子任务继续通过有类型定义的 `finish_exploration` 提交，不增加固定收尾请求。

工作台 Agent 详情展示实际 Prompt、结论、未闭合条件、证据编号和模型请求轮数。每次运行的 `agent-1.output.schema.json`、`worker-output.schema.json`、子任务 `.input.json`、`.timing.jsonl`、`.phase.json` 和共享证据可用于审计。旧运行继续读取原有产物，不改写历史结果。当前仍不执行遗漏检查或失败恢复。

### 多 Agent 风险归属

派发探索任务时，Agent 1 需提供具体变更位置、变化事实和可能的技术影响链；diff 的未修改上下文或不同写法本身不构成派发理由。间接依赖中的风险可以位于未改动代码中。

每条探索风险记录风险 ID、任务 ID、变更依据、关联状态和范围：`introduced_or_exacerbated` 表示本次引入或扩大，`preexisting_unaffected` 表示已有且未扩大，`unknown` 表示关联待确认；范围包括 `technical`、`out_of_scope`、`unknown`。模型给出的归属需要人工判断。

汇总逐项保留与变更关联或关联待确认的风险。既有、超出范围、明确按风险 ID 排除的事项保存在探索记录；缺少字段、引用未知 ID、归属与结论冲突等情况保留原文并显示为待人工核对。任务受限或失败时仍保留未完成范围。历史运行不会重写，也不自动补充归属。

### 即时派发的线索和证据

新多 Agent 运行在派发时为每个问题提供唯一线索 ID，分别记录已知事实、假设、问题、潜在技术影响和停止条件。每个 diff 引用指定文件和 Agent 1 已读取的全局 diff 页；运行器校验引用的页和文件，子 Agent 收到有来源的片段和截断提示，可使用 `read_task_diff` 按需读取任一固定 MR 变更文件的分页。父 Agent 的描述不是已证明事实。

子 Agent 逐线索返回 `clue_results`，包含线索 ID、状态、结论、证据 ID 和未完成条件。最终结果按明确 ID 关联和展示，缺失、未知、重复或冲突的结论保留原文并提示人工核对；失败或遗漏线索保持未完成。旧任务和历史报告不回写。

### 固定快照评审回归

`tests/fixtures/mr_5174_review_cases.json` 保存 !5174 的固定 SHA、历史基线 ID 和人工评估问题。对匹配快照的运行执行 `python3 review_eval.py runs/dashboard/runs/<运行ID>` 可输出 Agent 请求、供应商返回的 token、候选、线索与未完成范围；未人工判断的案例显示为 `unassessed`，不通过关键词自动评分。可用 `--annotations <文件>` 指定人工判断 JSON，如 `{"conversation_lifecycle":{"status":"unclear","note":"需要核对页面卸载行为"}}`。历史基线文件或真实模型凭据不存在时，保留模拟测试结果并明确真实模型对照尚未完成。

### 通用配置与边界

- Agent 1 逐页读取固定 diff；运行器自动记录已交付页面，模型仅对明确受限的变更块记录限制。`read` 代表已交付而不是已完成审查，历史运行中的 `assessed` 状态仍按原格式展示。
- 子 Agent 的逐条记录接受对象或严格的单个 JSON 对象字符串，保留原始输入；重复字段、非有限数字和不完整 JSON 不会被自动修复。候选必须显式引用任务内线索 ID，独立的新问题应说明原因并保留人工核对；记录仍经过字段、来源和证据校验。
- `model_capabilities.json` 是平台模型能力默认值；可在本机 `config/model-capabilities.json` 按供应商和模型覆盖 `thinking_control`。仅对已验证支持顶层 `enable_thinking` 的 Chat Completions 接口配置 `chat_completions_enable_thinking`；配置错误可能导致供应商拒绝请求。有效能力参与运行身份。
- `review_eval.py --reference <案例文件>` 可选择其他固定快照的人工标注样本；`collect_graph_benchmark.py --reference <图样本>` 从样本 `symbols` 读取待查询符号。评测数据仅是人工对照，不自动判定模型是否正确。
- 根目录搜索的正则检查只拦截部分常见误操作，不覆盖全部命令和工具，也不构成只读权限或沙箱。预算观察只计量和告警，不是硬限制。

### GitLab MR 自动评审

自动编排器和 8766 工作台独立运行，共享运行目录与 SQLite 队列。复制示例并在本机填写密钥：

```bash
cp .env.example .env
chmod 600 .env
```

在 `.env` 中设置 `GITLAB_TOKEN`，以及所选模型的密钥（例如 `HAIER_MODEL_API_KEY`）。启动编排器时会自动读取项目根目录的 `.env`：

```bash
python3 -m review4.automation
```

8766 工作台通过 `python3 -m review4.serve` 启动时也会读取同一个 `.env`，用于显示模型密钥状态和手动评审。两个进程需分别重启才能读取修改后的文件。也可在各自命令中使用 `--env-file /本机路径/文件` 指定其他文件。文件使用 `KEY=值` 格式，支持单引号、双引号、注释和 `export KEY=值`；不会执行命令或展开变量。已有进程环境变量优先于文件中的同名配置。修改文件后需重启编排器；`.env` 已被 Git 忽略，不要将其他包含密钥的文件提交到仓库。

在工作台“自动评审”中添加 GitLab **项目地址**、Token 环境变量名和模型。本地仓库路径可留空：编排器首次扫描时会将项目的 `master` 分支克隆并检出到本项目的 `config/gitlab-repositories/` 目录（远端必须存在 `master`）；也可以填写 origin 匹配的已有仓库。该目录被 Git 忽略，GitLab Token 需要有仓库读取权限。自定义模型需要配置环境变量来源；页面中仅保存在工作台进程内存的模型密钥不能供独立编排器使用。如果工作台使用 `--runs-dir`，编排器必须使用相同的 `--runs-dir`。默认每 60 秒扫描，发现新快照后立即排队，全局同时执行一个自动任务；首次扫描会为符合条件的打开 MR 建立评审任务。可在项目配置中调整周期、目标分支和草稿过滤。

评审创建固定 HEAD 的 worktree 后，如果根目录存在 `package-lock.json` 或 `npm-shrinkwrap.json`，会自动执行 `npm ci`（包括项目定义的安装脚本），超时时间为 20 分钟。安装失败、超时或安装脚本修改 Git 跟踪的文件时，本次评审会失败；可在评审详情的“运行阶段”中查看依赖安装日志。没有 npm 锁文件时跳过安装。手动评审使用临时 worktree，自动评审为同一 MR 复用专用 worktree；评审不复用主仓库的 `node_modules`；需确保本机可访问项目依赖源、npm 和安装脚本所需环境。安装日志可能包含项目脚本输出，仅保存在本机运行目录。

编排器不会向 GitLab 回帖。MR 的 diff base/head 变化会触发新评审，标题和评论变化不会。发现新快照时，编排器会停止同一 MR 正在运行的旧评审及其进程组，确认退出后在同一专用 worktree 清理旧文件、检出新 SHA 并重新执行 npm ci；各次运行记录仍独立保留。专用 worktree 位于运行目录的 `automation-worktrees/<项目 ID>/<MR IID>/worktree`，不要放入需要保留的文件。运行结果和 hunk 覆盖情况在工作台原有评审详情中查看。任务与项目状态保存在运行目录下的 `automation.sqlite3`；不要把该目录发布或提交到仓库。Token 值不存入此数据库。

如编排器在任务启动期间中断，无法确认状态的任务会显示“未知”并阻止后续自动任务。先检查关联评审及原进程是否结束，再手动重试；重试可能产生重复模型调用。网络访问、模型服务和真实内网 GitLab 权限需要在部署环境中验证。
