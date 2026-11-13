# review-4 验收报告（2026-11-13）

协议 `review-4-fact-engine`，分支 `review-4`（基点 main `9584ded`）。
理想架构文档：`ARCHITECTURE-IDEAL-20261113.md`；实现说明：`IMPLEMENTATION.md`。

## 结论先行

四条线全部落地并集成，全量测试 **143/143 通过**（本机实测，见下）。
流水线已能跑通：真实快照 → 事实引擎 → 评审员（Mock 模型）→ 组装，
三件产物（report.json / review.json / run.json）齐全且校验通过。
真实模型端到端、真实 MallApp 运行、!5174/!5262 复现、容器构建仍需
Mac / 服务器验证（见“未验证”一节）。

## 各阶段状态

| 阶段 | 状态 | 证据 |
|---|---|---|
| Phase 0 评测适配器 + !5174 标注 | 完成 | `review4/eval.py`，18 测试；fixture 为草稿（见下） |
| Phase 1 事实引擎（5 模块 + 报告） | 完成 | 13 测试 + 报告 10 测试 + 快照 6 测试 |
| Phase 2 评审员 + 组装 | 完成 | 评审员 29 测试 + 组装 13 测试 |
| Phase 3 规则引擎（5 条起始规则） | 完成 | 25 测试；已接入事实引擎作 `rules` 模块 |
| Phase 4 触发器 + Runner + Dockerfile | 完成 | 触发器 15 测试；Dockerfile 未构建验证 |
| 集成接线 | 完成 | 端到端集成测试 2 测试（Mock 模型） |
| 推 GitHub 新分支 | 本报告随分支推送 | 分支 `review-4` |

## 本机已验证（数字）

- `python3 -m unittest discover -s tests -p "test_review4_*.py"`：
  **Ran 143 tests，OK**（约 114 秒；事实引擎套件占大头，每轮端到端
  要建一次 CodeGraph 索引 + 约 12 次 CLI 调用 + tsc）。
- 分文件：schemas 6、diffparse 6、report 10、snapshot 6、fact_engine 13、
  reviewer 29、assembler 13、rules 25、eval 18、trigger 15、integration 2。
- 端到端集成测试（`tests/test_review4_integration.py`，Mock 模型）：
  真实 worktree 快照 → 事实引擎（含 rules 模块，状态 done）→ 评审员
  （依次调了 get_report_page、spot_check、最终 JSON，共 3 次模型调用；
  spot_check 对快照内文件读成功，路径逃逸被拒）→ 组装；逐 hunk 全覆盖；
  跑完 worktree 注册已清理（`git worktree list` 只剩主仓）。
- 规则命中均为 ast-grep 实测验证过的正反用例，非凭空写。
- 三方 DeepSeek 端点（`developer.amd.com.cn`，DeepSeek-V4-Flash）此前
  已实测通（key 现取现用，未存盘）；本次未再调真实模型。

## 集成接线（本次做的事）

- 规则引擎接入事实引擎：`FactEngine.retrieve()` 在注册表模块后跑
  `run_rules_module`，记为 `rules` 模块；不影响 `partial`（非 Phase 1 模块）。
- Runner 支持两种快照：默认 git archive（兼容旧测试）；`real_snapshot_fn`
  用真实 worktree，跑完 `remove_snapshot` 清理。
- 评审员按次接线：`get_report_page`（每页 20 条）与 `spot_check`
  （路径禁出快照，输出截断，rg 不可用回落 grep）。
- Assembler 传 hunk 台账，完整性检查真正跑起来；触发器未注入组件时
  自动构建真实组件（`--models-config` / `--rules-dir`）。
- 与 main 同步：推送前发现 main 已前进到 `9584ded`（09:48 CST，
  重构了 planner_input/runtime/review_eval）；本地同步后全量测试仍通过。

## 未验证 / 待办（需 Mac 或服务器）

1. **真实模型端到端**：Mock 之外未跑。需 key 现取现用（DeepSeek 三方
   端点或 models.json 里其他 provider），在 tiny_repo 上跑一次完整评审。
2. **真实 MallApp 运行**：夹具是合成小仓库；MallApp 大仓上的召回、耗时、
   CodeGraph 索引均未测。
3. **!5174 / !5262 复现**：真实 diff 在用户本机 runs/，本机没有；
   fixture 里 facts 是草稿（file/symbol 全为 null），待用户对照真实 diff
   钉死标注；排序信号回放校准同理。
4. **图准确率**：`eval.graph_accuracy()` 仍是 stub（NotImplementedError），
   放行门未落地。
5. **Dockerfile**：本机无 docker，`docker build` 未验证；另需装 pyyaml
   （规则引擎要求，Dockerfile 已注明）。
6. **工作台**：dashboard 未适配新 review.json schema。
7. **本地旧测试不全**：工作副本只拉了 35 个文件，旧多 agent 测试
   （test_baselines / test_pipeline 等）本地加载失败，与 review4 无关；
   review4 套件自成一体，不依赖它们。`test_planner_input` 新版需
   agent_catalog 等文件，本地同步后仍有一处旧 exploration_protocol
   报错，同属旧代码本地不全，不影响 review4。

## 怎么跑

```bash
python3 -m review4.run run --repo <git 仓库> --base <base SHA> --head <head SHA> \
  --provider haier-internal --model DeepSeek-V4-Flash \
  --output-dir <输出目录>
# --diff <diff 文件> 可直接给 diff，不跑 git diff
# --models-config 默认 examples/models.json；key 走环境变量
```
