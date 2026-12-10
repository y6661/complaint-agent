# AGENT_ENTRYPOINT —— 接手者请先读这一份

> 你是接手 Complaint Agent 的新开发者（人或 AI）。你没有之前的聊天记录，也不需要：仓库和 `docs/` 里的交接文档就是全部依据。
> **以仓库里的代码和你亲自跑出来的测试结果为唯一事实**；文档和代码不一致时，以代码为准，并修正文档。

## 0. 不可变更约束（项目负责人 Aris 明确要求，任何情况下都不得违反）

1. **不得推倒重建现有项目。** 不重写、不换框架、不另起炉灶。
2. **不得擅自替换现有技术架构。** FastAPI + SQLite + 规则先行 + LLM 只研判 + 统一复核闸门的分层结构保持不变；任何架构级替换（数据库、向量库、模型框架、处理流程）都要先得到 Aris 同意。
3. **原纯 Python 模型是回滚基线。** `ml.ContentModel`、`ml.TabularModel`、`vectors.HashEmbedder` 不得删除，注册表里的纯 Python 版本不得删除；可选依赖缺失时系统必须能自动退回它们。
4. **真实自动处罚必须保持关闭，未经 Aris 明确授权不得开启。** 即：`auto_punish_authorized` 保持 `false`、`mode` 保持 `human_confirm_all`、`auto_enabled_scenes` 保持空、`fusion.shadow_signals` 保持 `true`。不得以任何方式绕过 `review.gate()`。
5. **行为模型和恶意举报模型目前缺乏真实标注案件数据，不得把模拟数据训练结果当作真实业务效果。** synthetic-demo 的数字只证明流程能跑通；合成样本上的任何数字都不代表线上效果。
6. **新增模型必须经过同数据集对照评测**：与纯 Python 基线同数据、同划分（按标准化文本分组；表格模型按账号分组），报告各场景指标、误杀率、漏放率、P95 延迟和资源占用（`tools/compare_content.py`、`tools/train_tabular.py`）。
7. **修改主决策流程必须经过端到端测试。** 主决策流程指 `rules.process / prescreen / verify / route / execute / dismiss`、`review.gate`、`decision.py`、`ruleset.run_stage`、`executions.py`。改动后四套测试全过，并跑一次免费回放（`eval.bat ... --replay ...` + `tests.metrics_v1`）确认结果无意外变化。
8. **所有重要架构修改必须记录决策原因**：写进 `docs/DECISIONS.md`（编号续 D20 起）和 `CHANGELOG.md`，写清「为什么」和「何时重新考虑」，不只写结果。
9. **每次接手先检查 GitHub 最新 Commit 和工作区状态**（第 2 节命令），不要基于过期代码工作。
10. **交接完成后不得自行继续开发新功能。** 只做 Aris 明确安排的任务；没有安排时停下来等待。

另外一直有效的规则：
- 不读、不打印、不提交 `server/.env` 和任何密钥；文档里不写真实凭据。
- `server/data/samples/samples.jsonl` 和 `server/data/eval/runs/*/report.md` 含样本原文，**不得提交或公开**；报告只写汇总数字。
- **付费 LLM 调用**（不带 `--replay` 的评测、LLM 指标测试）必须先得到 Aris 同意。
- 数据库只做加表/加列；**不可逆迁移、凭据变更必须先问 Aris**。
- 重处罚（mute_30d、ban）永远人工；新规则默认影子。
- 不得宣称任何模型达到生产标准，除非 05 文档里的验收标准在真实数据上全部满足且 Aris 认可。
- **V2.1 租户隔离（Aris 2026-12-06 决策 1）**：
  - 任何新的读、写、检索、缓存、定时任务、导出、权限代码都必须带平台条件；
  - RAG、研判 Agent 工具、知识库检索不得跨租户返回业务数据；
  - 公共政策知识（`platform_id=''`）和租户私有数据必须分开；
  - 新的后台接口在完成平台过滤之前，不要加入 `staff_access.PLATFORM_AWARE_ROUTES`，这样被限定平台的员工访问时会自动得到 403。
  - 见 [V21_PLATFORM.md](V21_PLATFORM.md) 第 2 节。
- **GitHub 正式 Release 前必须单独征求 Aris 确认**（决策 3）。

## 1. 项目是什么

论坛（在线社区）的投诉 / 举报处理系统：微信小程序前端 + FastAPI 后端 + 管理后台。举报进来后经过「规则初筛 → 信号（影子）→ LLM 研判 → 十项复核 → 统一复核闸门 → 执行或转人工」，人工定案后沉淀到知识库和标注队列。目标是在**不错罚**的前提下减少人工量。详见 [01_PROJECT_HANDOVER.md](01_PROJECT_HANDOVER.md)。

## 2. 当前代码版本与接手检查

- 版本：`main` 当前是 **V2.3.0**（2026-12-10，`server/app/version.py`：`VERSION="2.3.0"`、`SCHEMA=22`），仓库 https://github.com/y6661/complaint-agent
- **V2.3.0**（PR #23–#28）：B 调查 Agent 改成“先快判、再深挖”，写入负责人的审核口径和后续建议（`follow_up`），查证必须能区分对立假设；按负责人人工复核的 50 条答案 A 38、旧 B 26、新 B 48，每案 0.013 元。口径是看着这 50 条写的，分数偏乐观，还需新考试集；B 仍是影子。数据结构不变（`SCHEMA=22`）。见 `eval/agent-b/README.md`。
- **V2.2.0**（PR #15–#21 及本版维护）：
  - 管理端 C 方案改版 + 深色模式 + 精简菜单（只改 `server/admin/index.html` 外壳与样式）；
  - 平台实时回查 `app/lookup.py`：研判时按需只读调用业务平台接口，令牌只从环境变量读，不给模型；
  - 接入平台已有规则引擎 / 判例库（`rules_engine`、`similar_cases`，默认影子）；
  - A 研判 Agent 隔离到 `app/investigator.py` + `app/investigator_tools.py`；
  - B 调查 Agent（`research/plan_b` + `app/agent_b.py`）以影子方式进入主线，`AGENT_B_SHADOW=1` 开启；
  - A/B 对比评测工具 `server/tools/ab_eval.py` / `ab_cost.py` / `ab_trace_view.py`，测试数据和 300 条结果在 `eval/agent-b/`。
  - Aris 的方向（2026-12-09）：B 将分三步替换 A——①影子（当前）②难判案件走 B、A 用开关关 ③默认 B；**A 可以被替代但不要删除**。2026-12-10 的 300 条评测后 Aris 认为 B 未达标准，暂停修改 B 的判断逻辑，等 Aris 发话。
- **V2.1.0**（2026-12-06）：通用平台接入、租户隔离、免 Key 演示、首次配置向导、Docker、Windows 安装包。见 [V21_PLATFORM.md](V21_PLATFORM.md)，其中列出了哪些已实现、哪些已测试、哪些还需要真实环境验证。
- V2.0 开发（Aris 授权，2026-12-05；产品设计 16 项决策全部选 C，Aris 授权按批次在测试通过后合并到 `main`）：
  - **Batch 1 安全加固**（已合并，PR #1，Codex 开发）：会话登录、对象级授权、GET 权限矩阵、闸门与急停、执行补偿事务、模型生效资格。见 [BATCH1_SECURITY.md](BATCH1_SECURITY.md)。
  - **Batch 2 真实数据准备链路**（已合并）：只读接入、标准化、脱敏、样本标注、数据集、评测、质量报告。见 [BATCH2_DATA.md](BATCH2_DATA.md)。
  - **Batch 3 治理底座**（已合并）：统一版本生命周期与发布审批、8 类角色、临时授权与二次验证、变更审计、接口注册中心、风险事件中心。见 [BATCH3_GOVERNANCE.md](BATCH3_GOVERNANCE.md)。
  - **Batch 4 初筛与策略**：多标签初筛与调度建议、衍生特征、规则走生命周期（可视化编排、回放、灰度）、风险资产生命周期。见 [BATCH4_STRATEGY.md](BATCH4_STRATEGY.md)。
  - **Batch 5 模型与大模型治理**：训练任务与模型生命周期、知识库检索配置与评测、大模型分层登记 / Prompt 版本 / 分级调度 / 成本统计。见 [BATCH5_MODELS.md](BATCH5_MODELS.md)。
  - **Batch 6 工作流与执行**：治理 DAG 工作流（强制安全闸门）、证据分级 E0–E4 与冲突协调、场景矩阵结构、可配置处罚矩阵、执行计划与结果核验、人工执行安全检查。见 [BATCH6_EXECUTION.md](BATCH6_EXECUTION.md)。
  - **Batch 7 运营与容灾**：审核调度与分级复核、独立申诉（四种结论）、质检与纠错闭环、黄金集与策略实验、统一指标字典、治理驾驶舱与告警、数据范围、全量备份与恢复演练。见 [BATCH7_OPS.md](BATCH7_OPS.md)。
  - **Aris 2026-12-06 七项决策**：八项发布校验、实验门禁默认开启、F 场景禁止编造、审核 SLA 五档 + 强制双人盲审、容灾目标与定时 / 异地加密备份（默认关闭）、企业微信告警适配器（默认关闭）。见 [BATCH8_DECISIONS.md](BATCH8_DECISIONS.md)。
  - 产品设计 16 项决策的代码部分已按批次全部落地；需要真实数据或你决定的事项见各批文档最后一节。

接手第一步：

```
git fetch origin
git status
git log --oneline -10 origin/main
git diff HEAD origin/main --stat
```

然后按 [04_SETUP_AND_OPERATIONS.md](04_SETUP_AND_OPERATIONS.md) 装环境、跑测试（`test.bat`），确认全部通过。`main` 上是四套（装了 ML 依赖 test_v1 是 129 项，没装是 123 项；另三套 60 / 55 / 全过）；V2 起另有 test_batch1_security（22 个用例）、test_batch2_data（9 个用例）、test_batch3_governance（16 个用例）、test_batch4_strategy（19 个用例）、test_batch5_models（15 个用例）、test_batch6_execution（12 个用例）。测试不过就先查原因，不要在失败的基线上开发。

Batch 1 起 `APP_ENV` 默认是 `production`：生产要求至少 16 位的 `ADMIN_TOKEN`。V2.1 起微信不再是必需项，`WX_APPID/WX_SECRET` 要么都填、要么都不填；两项都没有口令时，服务会进入首次配置模式。本机开发、测试、演示要显式设 `APP_ENV=development`（测试文件自己会设）。

## 3. 阅读顺序

1. 本文件
2. [01_PROJECT_HANDOVER.md](01_PROJECT_HANDOVER.md)：背景、完成情况、目录、调用关系、**决策历史**（第 10 节）
3. [02_ARCHITECTURE.md](02_ARCHITECTURE.md)：Mermaid 架构图和流程图，每个模块的输入输出、代码文件、生效/影子状态
4. [04_SETUP_AND_OPERATIONS.md](04_SETUP_AND_OPERATIONS.md)：从零安装、模型下载、建库、重建索引、测试、回滚
5. [03_MODEL_AND_EVALUATION.md](03_MODEL_AND_EVALUATION.md)：数据来源分类、模型、划分、泄漏检查、全部指标
6. [05_KNOWN_ISSUES_AND_ROADMAP.md](05_KNOWN_ISSUES_AND_ROADMAP.md)：P0/P1/P2 问题和路线
7. 专题参考：[DECISIONS.md](DECISIONS.md)、[SECURITY.md](SECURITY.md)、[API.md](API.md)、[ADMIN_MANUAL.md](ADMIN_MANUAL.md)、[ITERATION.md](ITERATION.md)、[MODEL_EVAL.md](MODEL_EVAL.md)、[EVALUATION.md](EVALUATION.md)、[DEPENDENCIES.md](DEPENDENCIES.md)、[rules-v0.2.md](rules-v0.2.md)

## 4. 核心代码入口

| 想了解 | 从这里读 |
|---|---|
| 一条举报怎么处理 | `server/app/rules.py`：`process()`（约第 1025 行）→ `prescreen()` → `verify()` → `route()` → `execute()/dismiss()` |
| 自动动作的总闸 | `server/app/review.py`：`gate()` |
| 规则怎么执行 | `server/app/ruleset.py`：`run_stage()`；规则内容在 `server/rules.default.json` 的 `registry` |
| 融合决策 | `server/app/decision.py`：`MATRIX`、`decide()`；`rules._route_signals/_apply_fusion_path` |
| LLM 研判 | `server/app/investigator.py`；调用治理 `server/app/llm.py` |
| 模型 | `server/app/ml.py`（`infer`、`load`、`save_model`、`set_status`）；训练 `server/tools/` |
| 检索 | `server/app/vectors.py`（`search`、`signals`、`ingest_case`、`reindex`） |
| HTTP 接口 | `server/app/main.py`、`server/app/admin_v1.py`、`server/app/admin_v2.py`（Batch 2）、`admin_v3.py`（Batch 3）、`admin_v4.py`（Batch 4）、`admin_v5.py`（Batch 5）、`admin_v6.py`（Batch 6）、`admin_v7.py`（Batch 7）；接口清单 [API.md](API.md) |
| 后台登录与权限（Batch 1） | `server/app/staff_access.py`（会话、对象分配）、`server/app/rbac.py`（权限点）、`main.perm()` |
| 真实数据链路（Batch 2） | `server/app/ingest.py` → `privacy.py` → `sample_labels.py` → `datasets.py` → `evaluation.py`，`quality.py`；命令行 `server/tools/data_batch2.py` |
| A 研判 Agent | `server/app/investigator.py`（本体：场景、提示词、工具说明、循环）、`server/app/investigator_tools.py`（数据访问、范围检查） |
| B 调查 Agent | `research/plan_b/cognition.py`（调查引擎本体）、`server/app/agent_b.py`（接到案件上的适配层、影子表 `agent_b_shadow`、`normalize`） |
| 平台实时回查 / 外部引擎 | `server/app/lookup.py`；配置说明 [INTEGRATION.md](INTEGRATION.md)「实时回查」 |
| A/B 评测 | `server/tools/ab_eval.py`、`ab_cost.py`、`ab_trace_view.py`；数据与结果 `eval/agent-b/`（见其 README） |
| 测试 | `server/tests/test_pipeline.py`（端到端）、`test_v1.py`、`test_rules_v02.py`、`test_flow.py`、`test_batch1_security.py`、`test_batch2_data.py`、`test_batch3_governance.py`、`test_batch4_strategy.py`、`test_batch5_models.py`、`test_batch6_execution.py` |

## 5. 绝对不能随意重构的代码

这些地方承载安全约束或经过审查修复，改动前必须完整读懂实现和对应测试，改动后走第 0 节第 7 条：

| 位置 | 守护的约束 |
|---|---|
| `review.gate()` | 所有自动处罚/驳回的唯一闸门：授权锁、mode、重处罚、急停、每人上限、高风险/保护/注入禁止驳回 |
| `rules.verify()` + `CHECK_LEVEL` | 十项复核：引文必须是平台原文、作者必须是被举报人、不违规必须读过原文 |
| `rules.route()` | 重处罚人工、`human_confirm_all`、场景阈值 |
| `rules.process()` 的分支顺序、`_apply_fusion_path` | 融合路径只能转人工或走更严的复核，失败回到 LLM 研判 |
| `rules.execute()` + `executions.py` | 幂等键、先记账后动手、逆序补偿 |
| `rules.sweep()` 高危保护分支 | 高危临时保护不因超时自动解除 |
| `ruleset.run_stage()` 的 `_hits_enforce` 与 `validate()` | 影子规则不能影响生效规则 |
| `decision.py` 的 `MATRIX` 顺序和 `SHADOW_ONLY` | 高风险行在前；影子行只在关闭影子后生效 |
| `ml.set_status()` 的 synthetic_only 检查、`ml.LEAKY` | 合成数据模型禁止上线；泄漏特征禁止入模 |
| `vectors.TRUSTED_SOURCES`、`add()` 的来源校验 | 线上信号只用可信来源 |
| `labels.add()` | 双人标注、仲裁约束在数据层 |
| `assets.KEY_FIELDS`、`review()` | 关键字段改动重审，不能自审 |
| `features.reporter_quality` / `community.reporter_asof` | 举报人特征不时间穿越 |
| `tests/eval_samples.split_of` | 评测按标准化文本分组，改了会让新旧报告不可比 |

## 6. 当前架构的关键约束

- **LLM 没有执行权**：只输出结构化 verdict，由规则层核对后才可能执行。
- **规则先行、信号影子**：模型/检索/融合矩阵 M08–M11 默认只记录。
- **自动处罚双锁**：`mode` 与 `auto_punish_authorized` 都在 `review.gate()` 检查；默认两把都锁着。
- **重处罚永远人工**；新规则默认影子；风险资产命中 ≠ 违规；信用分只影响排队。
- **数据层只加不删**；`server/data/` 不进 Git。
- **可选依赖可缺失**：不装 sklearn/LightGBM/torch 也必须能完整运行和通过测试。

## 7. 已否决的技术方案及原因

| 被否决的做法 | 原因 |
|---|---|
| 让 LLM 直接执行处罚 / 以 LLM 结论为准 | LLM 会编造引文、会被被举报内容里的注入指令带偏；所以 LLM 只出结论，规则层核对 |
| 只用 `mode=human_confirm_all` 一个开关约束自动处罚 | 独立审查发现确定性规则路径没受它约束；改为独立授权锁并集中在闸门检查（D15） |
| 高危临时保护到期自动解除 | 会让高危内容（开盒、威胁）重新可见（D7） |
| 用违规史（`prior>=3`）、短文本（`text_len<=8`）做规则或特征 | 合成样本里它们单字段就能高纯度区分标签，是泄漏（D10） |
| 按样本 ID 划分评测集 | 127 组重复文本跨 dev/holdout，验证结果偏乐观（D9、D18） |
| 合成或模型推断的向量条目参与线上信号 | 会把错误结论放大成「相似案例」（D17） |
| 影子规则可以满足生效规则的前置 | 影子规则就会实际改变生效结果，违背影子的定义（V1.1 修复 5） |
| 用学习型元模型做多信号融合 | 没有真实数据训练它，且不可解释；改用有序、可审计的决策矩阵 |
| V1.0 时直接引入 sklearn / LightGBM / 句向量 | 当时未经同意不下载依赖；V1.0 全部零依赖实现，V1.1 经 Aris 同意后作为可选后端加入，纯 Python 保留为基线（D1） |
| 登记句向量版内容模型 | 依赖服务端 `EMBEDDER`，没设时加载失败会让影子推理报错（D19） |
| 融合辅助驳回被拦截时直接转人工 | 辅助路径只是省 LLM 的捷径，失败应回到完整研判（D16） |
| 不经同意跑全量 LLM 评测 | 2026-12-04 一次全量评测耗光了账户余额；之后改用免费回放 |
| 超预算时静默降级为无研判结论 | 改为抛 `BudgetExceeded` 转人工，不降低审核标准（D13） |
| 破坏性数据库迁移 | 不可逆，需先问 Aris（D11） |

## 8. 当前尚未解决的核心问题

1. 没有真实标注数据（P0-1），所以没有任何模型达到上线标准。Batch 2 已备好导入、双标、数据集和评测工具，缺的是真实数据本身。
2. 论坛接口是模拟的（P0-2）。Batch 2 定义了只读接口约定并实现了只读连接器；论坛侧还没提供接口和凭据。处罚执行仍是模拟的。
3. 时间外验证（P0-3）：Batch 2 的数据集带时间外推划分、评测按 oot 出数，但还没有真实数据可评。LLM 侧指标未测（P0-4）。
4. 后台鉴权（P0-5）：Batch 1 改为会话登录 + 对象级授权，尚未合并。定时调度、微信登录未按生产配置（P0-6、P0-7）。

5. B 调查 Agent 仍是影子运行。V2.3.0 的快判版在 50 条人工复核案件上 48/50（A 38/50），每案 0.013 元，但口径是看着这 50 条写的，还需要 B 没见过的新考试集验证；深挖只在搬运类事实问题上真正起作用。见 `eval/agent-b/README.md`。

完整清单与验收标准见 [05_KNOWN_ISSUES_AND_ROADMAP.md](05_KNOWN_ISSUES_AND_ROADMAP.md)。

## 9. 下一位接手者应该从哪里开始

1. 按第 2 节检查 Commit 和工作区，按 04 文档装环境、跑测试，确认基线全绿。
2. **等待 Aris 安排任务。** 交接完成后不自行开发新功能。
3. 拿到任务后：先读相关实现和测试，做最小必要修改，每次修改都补测试；改主流程走端到端测试 + 回放；重要改动写进 DECISIONS.md 和 CHANGELOG.md。
4. 如果 Aris 让你推进路线图，按 05 文档的顺序：V1.2 真实论坛接入 → V1.3 标注与基线 → V1.4 真实数据重训对照 → V1.5 由 Aris 决定是否有限放开。V2.0 Batch 1/2 已覆盖其中的工程部分（见第 2 节），剩下的主要是真实数据和真实接口。

工作方式：
- 不要推倒重建；不要擅自改变现有架构；修改代码前先阅读相关实现；优先做最小必要修改；每次修改必须有测试；不得绕过安全复核；不得擅自开启自动处罚。
- 在功能分支上开发，测试通过后再合并 `main`。
- Windows 下跑测试要 `set PYTHONIOENCODING=utf-8`；requirements 文件保持纯 ASCII。

## 10. 交接自检（只凭仓库文档能否回答）

| # | 问题 | 答案所在 |
|---|---|---|
| 1 | 项目当前是什么版本？ | 本文第 2 节；01 第 4 节；`CHANGELOG.md` |
| 2 | 整个案件处理链路是什么？ | 02 第 1 节流程图；01 第 8 节调用关系 |
| 3 | 每个模型具体负责什么？ | 02 第 2.5–2.8 节；03 第 2 节模型清单 |
| 4 | 规则引擎如何运行？ | 02 第 2.3 节；`docs/rules-v0.2.md`；`docs/ITERATION.md` |
| 5 | 向量检索如何运行？ | 02 第 2.9 节；03 第 7 节 |
| 6 | 多信号融合如何进入主流程？ | 02 第 2.10 节；01 第 10.6 节 |
| 7 | 自动处罚如何被安全约束？ | 02 第 2.12 节；01 第 10.7 节；本文第 0、5 节；`docs/SECURITY.md` |
| 8 | 如何安装、启动和测试？ | 04 第 3–9 节 |
| 9 | 如何训练和替换模型？ | 04 第 10 节；03 第 9 节 |
| 10 | 如何回滚？ | 04 第 10.5、11、14 节（模型、规则、资产、配置、代码、依赖、数据库） |
| 11 | 当前还有哪些未完成任务？ | 05 全文；01 第 5.3 节；本文第 8 节 |
| 12 | 下一阶段应该做什么？ | 05「后续路线」；01 第 12 节；本文第 9 节 |

自检时发现并已补上的缺口：从零安装时 `requirements-ml.txt` 在中文 Windows 上无法安装（已修复并写进 04 第 3.3、15 节）；`.env.example` 缺少 V0.7 之后新增的变量（已补注释）；没有完整依赖锁定（已加 `server/requirements-lock.txt`）；代码与依赖的回滚方法没写（已写进 04 第 11 节）；README 的测试项数过期（已更新）。

仍然无法仅凭文档确认的事项：真实论坛接口的形态；真实数据上的任何效果；LLM 研判在真实数据上的准确率、成本和时延；Linux/macOS 上的运行；bge-small-zh-v1.5 的许可条款。
