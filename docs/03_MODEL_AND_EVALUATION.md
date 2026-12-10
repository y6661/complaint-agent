# 03 模型、数据与评测

> **V2.2.0 / V2.3.0 更新（2026-12-10）**：本文主体写于 V1.1 交接时，之后的变化按版本记录在 [CHANGELOG.md](../CHANGELOG.md)，最新状态先看 [AGENT_ENTRYPOINT.md](AGENT_ENTRYPOINT.md) 第 2、4、8 节。新增一套 **A/B 研判 Agent 对比** 的合成评测：1000 条带标准答案的合成举报（`eval/agent-b/data/`，可由 `eval/agent-b/tools/gen/` 重新生成），2026-12-10 用 `deepseek-flash` 跑了前 300 条：A 正确 75%、B 74%；B 不漏判、错判 2（A 漏 2、错 5）；B 难案 83%（A 72%）、简单案 63%（A 82%），一半答“拿不准”；每案高峰价 A 0.036 元、B 0.110 元。和本文其他合成数据结果一样，**不代表线上效果**。V2.3.0 的快判版 B 在 50 条人工复核答案上：A 38/50、旧 B 26/50、新 B 48/50，每案 0.013 元（口径看着这 50 条写，偏乐观）。详见 `eval/agent-b/README.md`。

> **结论先说：没有任何模型达到上线标准。** 所有模型都只影子运行；内容模型两个登记版本都标记 `synthetic_only`，系统拒绝把它们切成 active；行为模型和恶意举报模型**没有真实训练数据，注册表里没有登记任何版本**。
> 本文所有数字都来自本地训练和评估或免费的规则层回放，只含汇总数字，不含样本原文。没有真实数据支持的结果，一律不得当作生产效果引用。
> 详细原始表格：[MODEL_EVAL.md](MODEL_EVAL.md)（V1.1 对照）、[EVALUATION.md](EVALUATION.md)（V1.0 回放）。

## 1. 数据来源分类（最重要，先看这一节）

| 类别 | 是什么 | 规模 | 在哪 | 用于 | 能否代表线上效果 |
|---|---|---:|---|---|---|
| **真实人工标注数据** | 真实论坛举报，经人工定案或双人标注 | **0** | —（数据库 `cases` 当前 0 条） | 无 | — |
| **合成数据** | Aris 提供的 1000 条举报样本，由 AI 工具（Work Buddy）生成并带标签：violation 400 / no_violation 400 / uncertain 200，场景 abuse/moderator_dispute/ad/doxxing/misinfo/plagiarism 等（映射见 `tests/eval_samples.py` 的 `SCENE_MAP`），其中 40 条注入样本 | 1000 | `server/data/samples/samples.jsonl`（**不进 Git，禁止公开**）；格式示例 `server/tests/samples.example.jsonl` | 规则回放、内容模型训练评估、检索评估 | **不能**。只证明工程链路正确、版本间无回退 |
| **模拟数据** | ① `train_tabular --source synthetic-demo` 按脚本里写明的生成规则造的表格数据（1200 行，含 15% 标签噪声）；② `server/mockdata/community.json` 模拟论坛（9 用户、11 帖子/评论、4 私信、1 条违规记录）；③ 测试和演示里写死的样例 | ① 1200 / ② 25 条记录 | ① 运行时生成不落库；② 仓库内 | ① 只验证行为/举报模型的训练、校准、评估流程；② 演示与测试 | **完全不能** |
| **人工整理案例 / 文档** | 社区规范 6 篇（`server/knowledge/*.md`）；`rules.default.json` 里的规则、硬规则、风险词、注入特征；人工纠错 | 6 篇 | 仓库内 | 客服问答、政策知识库（`policy` 库，data_source=`policy_doc`）、规则 | 是规则来源，不是效果评估数据 |
| **LLM 基线结论** | 2026-12-04 对 1000 条合成样本跑过一次真实 LLM 研判（付费，曾耗光账户余额）；之后所有版本都「回放」它，只重跑规则层 | 1000 | `server/data/eval/runs/20261204-llm-baseline/`（不进 Git） | 规则层回放对照 | 不能（输入是合成数据） |

额外风险：
- 注入特征是在这 40 条注入样本上调的，存在过拟合。
- 合成样本存在标签泄漏：`prior >= 3`（245 条 100% 违规）、`text_len <= 8`（210 条 95.2% uncertain），这两个字段禁止作规则条件或模型特征。
- 合成样本标准化后有 251 组 / 633 条完全重复，所以划分必须按文本分组（见第 3 节）。

## 2. 模型清单

| 名称 | 注册名 | 后端 / 版本 | 状态 | 训练数据 | 文件位置 |
|---|---|---|---|---|---|
| 内容风险模型（纯 Python 基线） | content | `ContentModel`，版本 `20261205-153849-5d6eaa` | shadow，synthetic_only | 合成 800 条（不含 uncertain） | `server/data/models/content/20261205-153849-5d6eaa/` |
| 内容风险模型（sklearn） | content | `SkContentModel`，版本 `20261205-162721-7b6a92` | shadow，synthetic_only；**当前影子推理用这一版**（没有 active 时取最新登记版本） | 同上 | `server/data/models/content/20261205-162721-7b6a92/`（含 `model.pkl`） |
| 内容风险模型（sklearn + 句向量） | — | `SkContentModel(use_emb=True)` | **未登记**（需要服务端先设 `EMBEDDER`，否则加载失败） | 同上（只做对照评测） | — |
| 行为风险模型 | behavior | 纯 Python LR / LightGBM | **未登记** | 真实 0 条；只在 synthetic-demo 上跑过，`--no-register` | — |
| 恶意举报模型 | report | 纯 Python LR / LightGBM | **未登记** | 同上 | — |
| 句向量模型 | — | BAAI/bge-small-zh-v1.5，512 维 | 已下载到本机，服务**未启用**（`.env` 没设 `EMBEDDER`） | 预训练，未微调 | `server/data/models/embedder/bge-small-zh-v1.5/`（不进 Git） |
| 哈希向量 | — | `hash-ngram-512-v1`，512 维 | 默认启用 | 无需训练 | 代码内 |

注册表文件：`server/data/models/registry.json`。整个 `server/data/` 不进 Git：**换机器后模型版本需要重新训练登记**（命令见 04 文档），版本号会不同。

## 3. 划分方式与验证策略

| 用途 | 划分函数 | 规则 | 比例 |
|---|---|---|---|
| 规则回放 / 指标（V1.1 起） | `tests.eval_samples.split_of(sid, text)` | `sha1("v11-holdout|" + squash(被举报人发言)) % 10 < 3` → holdout | 约 30% |
| 旧划分（只用于和 V1.0 报告对照） | `split_of_id(sid)` | 按样本编号哈希 | 约 30% |
| 内容模型 | `ml.group_split(text)` + `group_split(text, "v06-calib")` | 按标准化文本哈希：holdout 30%；剩余里再分 30% 作 Platt 校准集 | 训练 400 / 校准 152 / 验证 248 |
| 检索评测 | `tests.eval_retrieval.group_split` | `"v05-group|"` 盐，按文本分组 | 入库 573 / 查询 227 |
| 行为/举报模型 | `tools.train_tabular` | 按账号分组（behavior 按被举报人，report 按举报人），同一账号不跨集 | 训练 692 / 校准 162 / 验证 346（synthetic-demo） |
| 真实数据集（V2 Batch 2，未合并） | `datasets.assign_splits` | 先按举报时间取最后 20% 作 oot（时间外推）；其余按文本分组哈希（盐 `v2-batch2-split`）分 holdout 20% / train；组内晚于切点的条目 excluded | 视数据而定 |

- **文本分组**：同一文本及其变体写法（`squash` 后相同）永远在同一边。改成按文本分组后，跨集重复从 127 组降到 0。按 ID 划分的旧 holdout 数字偏乐观，V1.1 起不再使用。
- **时间外验证（out-of-time）：`main` 上没有实现；V2 Batch 2 分支已实现工具（`datasets.py` + `evaluation.py`，oot 出最终数字），但还没有真实数据可评。** 合成样本没有可信的时间分布，做时间切分没有意义。`train_tabular --source db` 只做了「特征快照时间不晚于标签时间」的检查（防时间穿越），这不等于时间外验证。接入真实数据后必须加：按定案时间切，最近 20–30% 作测试集（见 05 文档 P0-3）。
- 规则只能看 dev 调，holdout 只出最终数字。

## 4. 数据泄漏检查

| 检查 | 在哪 | 结果 |
|---|---|---|
| 合成样本重复/跨集 | `python -m tests.data_quality data/samples/samples.jsonl` | 按文本分组后跨集 0 |
| 标签泄漏字段 | 同上 + 特征注册表 | `prior>=3`、`text_len<=8` 已标记，禁用 |
| 内容模型只用文本 | `tools/train_content.py` | 不用任何元数据（违规史等是泄漏源） |
| 表格模型黑名单 | `ml.LEAKY` = prior_total、prior_same_category、violations_30d、accused_status、posted_after_ban；`TabularModel`/`LgbTabularModel` 构造时直接拒绝 | 测试覆盖（test_v1） |
| 单字段高纯度扫描 | `tests.data_quality.leak_scan`（≥5% 样本、≥95% 纯度判疑似泄漏），`train_tabular` 训练前强制 | synthetic-demo 两个模型均 0 条 |
| 时间检查 | `train_tabular --source db`：特征时间 ≤ 标签时间 | db 来源 0 行，未实际触发 |
| 举报人特征时间穿越 | V1.1 修复：`c_reporter_events` + `reporter_asof` 按举报时间还原 | test_v1 覆盖；**V1.1 之前的信用变化无法还原**（没有事件记录） |
| 账号重叠 | 按账号分组 | synthetic-demo 训练/验证重叠 0 |

## 5. 内容风险模型

### 5.1 方法

- 输入：被举报人在本案中的发言文本（全部版本），只用文本。
- 头：`any`（是否违规）+ 每个场景一头（copyright、fraud、harassment、porn、privacy、rumor、spam），标签 = 「该场景下违规」。
- 纯 Python（`ml.ContentModel`）：字符 n-gram TF-IDF（`min_df=2`，最多 2 万维）+ 逐头逻辑回归（L2，12 轮）+ Platt 校准。
- sklearn（`ml.SkContentModel`）：`TfidfVectorizer(analyzer="char", ngram_range=(1,3))` + `LogisticRegression(class_weight="balanced")` + Platt；`use_emb=True` 时把句向量拼到稀疏特征后面。权重用 joblib 存 `model.pkl`（只加载本系统自己写入的文件）。
- 阈值：`tools.train_content` 在校准集上取「精确率 ≥ 0.95 的最低阈值」（登记版本用这个）；`tools.compare_content` 对照时三个后端统一用「精确率 ≥ 0.9」。
- 训练数据：合成，训练 400（违规 188 / 正常 212）、校准 152（83 / 69）、验证 248（129 / 119）。

### 5.2 新旧对照（同数据、同划分、同选阈值规则，`any` 头，验证集）

| 后端 | AUC | ECE | 精确率 | 召回率 | F1 | 误杀率 | 漏放率 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 纯 Python（基线） | 0.910 | 0.106 | 88.7% | 66.7% | 0.761 | 9.2% | 33.3% |
| scikit-learn | 0.919 | 0.077 | 88.8% | 73.6% | 0.805 | 10.1% | 26.4% |
| sklearn + 句向量 | 0.928 | 0.068 | 93.4% | 76.7% | 0.842 | 5.9% | 23.3% |

（F1 由表中精确率和召回率算出。误杀率 = 正常样本里被判违规的比例；漏放率 = 违规样本里没判出的比例。）

各场景（AUC / 漏放率 / 误杀率）见 [MODEL_EVAL.md](MODEL_EVAL.md) 第 1 节。要点：每个场景验证样本只有 10–80 条，波动很大；**fraud 场景三个后端误杀率都是 30%**（谈论诈骗的正常内容）；rumor 只有 2 条正常样本。

### 5.3 延迟与资源（本机 Windows CPU，单进程，每个后端独立子进程测）

| 后端 | 单条 p50 ms | 单条 p95 ms | 批量 条/秒 | 训练 s | 进程峰值内存 MB | 模型文件 MB |
|---|---:|---:|---:|---:|---:|---:|
| 纯 Python | 0.07 | 0.17 | 12,100 | 0.6 | 33 | 0.69 |
| scikit-learn | 1.09 | 1.38 | 18,700 | 1.8 | 124 | 0.40 |
| sklearn + 句向量 | 7.85 | 10.10 | 465 | 8.4 | 659 | 0.43（+ 句向量模型 92） |

### 5.4 加载与推理

`rules._route_signals` → `ml.infer(case_id, f, text)` → `ml.load("content")`：取 active 版本，没有 active 时取最新登记版本；按 `model.json` 的 `kind` 分派（`content` / `content_sk`）。结果写 `ml_inferences`，进入融合矩阵的 `ml_content` 档位（≥0.85 强阳、≤0.15 强阴）。任何异常只记 `ml_status`，不影响主流程。

## 6. 行为风险模型 / 恶意举报模型

- 特征：`ml.BEHAVIOR_FEATURES`（13 个）、`ml.REPORT_FEATURES`（7 个），定义见 02 文档 2.6/2.7 和 `featurereg.py`。
- 标签与数据来源：见 `tools/train_tabular.py` 文件头。`--source db` 只用 `cases` 里 `decided_by=staff:*`、非合成的人工定案案件；少于 200 行或单类为空直接停止。**当前 0 行。**
- 方法：纯 Python LR vs LightGBM（`lgb.train`，Platt 校准，SHAP 贡献 `pred_contrib`，缺失值原生处理）。阈值按校准集精确率 ≥ 0.9。

synthetic-demo 结果（**只证明流程能跑通，不用于任何决策，没有登记**）：

| 模型 | 后端 | AUC | ECE | 精确率 | 召回率 | 误杀率 | 漏放率 | 单条 p95 ms | 训练峰值内存 MB |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| behavior | 纯 Python LR | 0.760 | 0.095 | 0.50 | 2.3% | 1.4% | 97.7% | 0.005 | 0.7 |
| behavior | LightGBM | 0.805 | 0.048 | 0.86 | 19.2% | 1.9% | 80.8% | 0.17 | 63 |
| report | 纯 Python LR | 0.781 | 0.081 | — | 0% | 0% | 100% | 0.004 | 0.4 |
| report | LightGBM | 0.791 | 0.099 | 0.88 | 12.4% | 0.8% | 87.6% | 0.10 | 63 |

样本 1200（behavior 标签 0:774 / 1:426）；泄漏检查四项全过。

## 7. 向量模型与检索

| 项 | 值 |
|---|---|
| 向量化器 | 默认 `hash-ngram-512-v1`（字符 1–3gram 哈希到 512 维、带符号、L2 归一化）；可选 `st:bge-small-zh-v1.5`（512 维，归一化） |
| 「向量数据库」实际实现 | **没有独立向量数据库**。SQLite 表 `vec_items`，向量是 float32 BLOB；查询时按库全表载入内存暴力算余弦；进程内缓存 |
| 索引结构 | 无 ANN。BM25 用内存倒排统计（df、文档长度） |
| BM25 | k1=1.5，b=0.75，分词 = `kb.tokens`（中文：去停用词后的单字 + 相邻二字组；英文数字：整词） |
| 混合 | RRF，常数 60，BM25 与向量等权 |
| 入库脱敏 | 手机号、证件号、邮箱、微信号、QQ 号 |
| 线上信号来源 | 只用 staff_decided / human_labeled / policy_doc |

检索评测（`tests.eval_retrieval`，入库 dev 573 / 查询 holdout 227，K=5，相关 = 同场景且同标签，合成数据）：

| 向量化 | 方式 | Recall@5 | Precision@5 | MRR | nDCG@5 | kNN 投票准确率 |
|---|---|---:|---:|---:|---:|---:|
| 哈希 | BM25 | 0.300 | 0.300 | 0.523 | 0.324 | 0.683 |
| 哈希 | 向量 | 0.235 | 0.235 | 0.464 | 0.268 | 0.709 |
| 哈希 | 混合 | 0.300 | 0.300 | 0.523 | 0.326 | 0.771 |
| bge-small-zh | 向量 | 0.375 | 0.375 | 0.624 | 0.411 | 0.762 |
| bge-small-zh | 混合 | **0.383** | **0.383** | 0.600 | 0.406 | **0.811** |

说明：每个查询的相关文档数都 ≥ 5，所以 Recall@5 与 Precision@5 在实现上（`vectors.ir_metrics`，召回分母为 min(相关数, K)）数值相同。句向量单条编码约 8 ms（CPU）。

## 8. 规则层回放（整体系统，免费）

评测模式 `human_confirm_all`，复用 2026-12-04 LLM 基线结论，只重跑规则层。最新一次：`server/data/eval/runs/20261205-v11-replay`。

| 指标 | 全部 1000 条：LLM 基线 → V1.1 回放 | holdout（按文本分组）：LLM 基线 → V1.1 回放 |
|---|---|---|
| 违规精确率 | 92.7% → 94.0% | 91.3% → 95.0% |
| 违规召回率 | 82.8% → 82.8% | 85.8% → 85.8% |
| 正常内容误杀率 | 3.8% → 2.0% | 2.8% → 0.9% |
| 高危漏放率 | 0 → 0 | 0 → 0 |
| 自动驳回数 / 错误数 | 55/9 → 46/0 | — |
| 自动处罚数 | 0 → 0 | 0 → 0 |
| LLM 调用率 | 100% → 81.5% | 100% → 82.9% |
| 人工介入率 | 94.5% → 80.3% | 96.0% → 80.6% |
| 自动化判定率 | 5.5% → 4.6% | 4.0% → 3.7% |

V1.1 回放与 V1.0 完全一致：新增的模型/检索/融合都是影子，不改变结论，这正是预期。复现：`python -m tests.metrics_v1 --samples data/samples/samples.jsonl 基线=data/eval/runs/20261204-llm-baseline/results.jsonl V11=data/eval/runs/20261205-v11-replay/results.jsonl`（参数格式见 04 文档）。

LLM 侧指标（研判准确率、时延、单次成本）**没有测**：Aris 要求暂不做，任何 LLM 指标测试都需要他同意费用。

## 9. 训练与替换流程（摘要，命令见 04 文档）

1. 准备数据（真实人工定案或后台导出的定稿标注，`/labels/export`）。
2. 训练：`tools.train_content --backend py|sk|sk-emb` 或 `tools.train_tabular --model behavior|report`，自动登记为 shadow。
3. 对照：`tools.compare_content`，必须与纯 Python 基线同数据同划分对照，各场景误杀率、漏放率都不劣于基线，ECE ≤ 0.1。
4. 影子运行 ≥ 2 周，看「模型中心」「路由日志」与人工结论的一致率。
5. 经 Aris 同意：模型中心切 active（合成数据版本会被拒绝）；再经同意才可能 `fusion.shadow_signals=false`。
6. 回滚：模型中心把 active 改回 shadow/retired，或 `POST /admin/api/models/<name>/rollback`（回到上一个曾经 active 的版本）。纯 Python 版本永远保留在注册表里作基线。

**V2 Batch 1/2 之后的流程（分支上，未合并）**：真实数据走 Batch 2 链路（只读导入 → 双人标注 → 生成并冻结数据集 → `tools.data_batch2 evaluate` 先跑 `content_lr` 基线、再带 `--baseline` 跑候选 → 门槛检查）。候选模型的 `meta.json` 写入 `evaluation.manifest_block()` 的 dataset / evaluation 段；生产切 active 还要求该清单的 SHA-256 在 `MODEL_APPROVED_MANIFESTS` 里（Batch 1 的 `ml._eligible`），这一步由 Aris 批准。合成数据集的评测永远不通过。详见 [BATCH2_DATA.md](BATCH2_DATA.md)。

## 10. 已知缺陷与适用边界

- 所有模型只适用于「工程链路验证」，不适用于任何真实处罚或驳回决策。
- 内容模型只看文本，不理解上下文、引用、反讽；短文本、引用类内容在矩阵里一律交 LLM（M08）。
- fraud 场景误杀率 30%；各场景样本 10–80 条，单场景数字不稳定。
- 句向量版延迟 ~10 ms、内存 ~660 MB；部署机要留内存。
- 合成数据由 AI 生成，语言风格与真实论坛可能差异很大；真实数据上的效果可能明显更差。
- 行为/举报模型的标签定义（违规确认、恶意举报）依赖人工定案质量；新注册的恶意举报人前几次无法识别。
- bge-small-zh-v1.5 的许可以其 Hugging Face 模型页为准，商用前需确认。
