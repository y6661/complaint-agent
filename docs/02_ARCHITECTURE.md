# 02 系统架构（与 V2.0 Batch 5 main 代码对应）

> 本文只描述 `main` 上真实存在的代码。每节标明：代码文件、输入、输出、依赖、**状态**。
> 状态只有三种：
> - **生效**：接入主流程，会改变案件结果；
> - **影子**：接入主流程，每个案件都会算、会记录，但不改变结果；
> - **离线**：只在后台页面、脚本或评测里用，不在案件处理链路上。

一句话：**规则层做确定性判断和兜底，模型/检索只出信号（默认影子），LLM 只做复杂语义研判且没有执行权，所有自动动作都要过统一复核闸门；真实自动处罚默认关闭，重处罚永远人工。**

## 0. 总体架构图

```mermaid
flowchart TB
  subgraph Client[用户端]
    MP[微信小程序 miniprogram/]
  end
  subgraph Admin[运营端]
    ADM[管理后台 server/admin/index.html]
  end
  subgraph API[HTTP 层 server/app]
    MAIN[main.py /api/* /admin/api/*]
    V1[admin_v1.py /admin/api/*]
    RBAC[rbac.py 8 类产品角色 / 9 个系统角色 ID]
  end
  subgraph CS[客服对话]
    AG[agent.py 分诊/快速通道/工具调用]
    KB[kb.py 社区规范检索]
    BIND[binding.py 账号绑定]
  end
  subgraph Pipe[举报流水线 rules.py]
    PRE[prescreen 初筛]
    PROC[process 主流程]
    VER[verify 十项复核]
    ROUTE[route 分流]
    EXE[execute / dismiss / revoke / appeal]
    SWEEP[sweep 清扫]
  end
  subgraph Sig[信号层]
    TN[textnorm.py]
    FE[features.py + featurereg.py]
    RS[ruleset.py 规则注册表]
    AS[assets.py 风险资产]
    VEC[vectors.py 向量知识库]
    ML[ml.py 模型 + 注册表]
    DEC[decision.py 融合矩阵]
  end
  subgraph Judge[研判]
    INV[investigator.py 研判 Agent]
    LLM[llm.py 调用治理]
  end
  subgraph Safe[复核与执行]
    GATE[review.py 统一闸门]
    EXS[executions.py 幂等/补偿]
  end
  subgraph Loop[闭环]
    LAB[labels.py 标注/仲裁]
    MET[metrics.py 指标]
    BAK[backup.py]
  end
  CM[(community.py 论坛数据接口 —— 当前为模拟)]
  DB[(SQLite data/complaint.db)]
  FS[(data/models registry.json + 模型文件)]

  MP --> MAIN --> AG
  ADM --> MAIN & V1
  MAIN & V1 --> RBAC
  AG --> KB & BIND
  AG -- submit_report / submit_appeal --> PROC
  PROC --> PRE --> TN & FE & AS & RS
  PROC --> ML & VEC --> DEC
  PROC --> INV --> LLM
  PROC --> VER --> ROUTE --> GATE --> EXE --> EXS --> CM
  EXE --> VEC & LAB
  INV --> CM
  FE --> CM
  ML --> FS
  Pipe & Sig & LAB --> DB
```

## 1. 案件完整处理流程

```mermaid
flowchart TD
  A[用户在小程序举报<br/>agent.submit_report] --> B[rules.create_case<br/>status=received]
  B --> C[process_async 入优先队列<br/>高危优先 低信用靠后]
  C --> D[process: claim received→screening]
  D --> E[prescreen]
  E --> E0{对象存在?}
  E0 -- 否 --> R1[reject 不受理]
  E0 -- 是 --> E1[L0 acceptance 规则]
  E1 -- reject/customer_service --> R1
  E1 --> E2[L1 dedupe 规则]
  E2 -- merge --> R2[merged 合并到进行中案件]
  E2 -- reuse_executed/dismissed --> R3[复用历史结论]
  E2 --> E3[保存快照 硬规则 HR-* 注入检测<br/>protect 级命中→临时隐藏]
  E3 -- L0 needs_evidence/to_human --> R4[补证 / 转人工]
  E3 --> E4[L2 deterministic + L3 risk 规则]
  E4 -- to_human / 处罚与其他高危冲突 --> R5[pending_review 人工]
  E4 -- punish_candidate / HR certain 且无注入 --> CE[certain_execute]
  E4 -- 其他 --> INVQ[investigate]
  D --> S[_route_signals: ml.infer + vectors.signals → decision.decide<br/>写 routing_log 和 ml_inferences]
  S -. shadow_signals=false 且 M09–M11 .-> FP[_apply_fusion_path]
  FP -- joint --> R5
  FP -- assist 驳回通过复核和闸门 --> DIS[dismiss]
  FP -- 闸门拦截 --> INVQ
  CE --> V1[verify 十项复核] --> G1[review.gate execute]
  G1 -- 不通过/重处罚 --> R5
  G1 -- 通过且轻处罚 --> EX[execute 幂等执行]
  INVQ --> L[investigator.investigate<br/>LLM 只读工具 最多 12 步]
  L --> VV[validate_verdict 结构校验]
  VV --> V2[verify 十项复核]
  V2 --> RT[route → execute / dismiss / human]
  RT --> G2[review.gate]
  G2 -- 通过 --> EX & DIS
  G2 -- 不通过 --> R5
  R5 --> H[后台人工审核<br/>approve / dismiss]
  H --> EX & DIS
  EX --> P[通知双方 举报人信用+ 写审计]
  EX & DIS --> LN[人工定案时: vectors.ingest_case<br/>learn_identifiers 风险资产]
  EX --> AP[被举报人申诉 → appeal_review 人工]
  AP --> RV[revoke 撤销 + 重算用户状态]
```

默认配置下（`mode=human_confirm_all`、`auto_punish_authorized=false`），图里所有 `execute` 分支在闸门处都会被拦下转人工；自动结案只剩规则驳回、合并/复用、补证逾期结案和（高置信、无风险信号的）LLM 自动驳回。

## 2. 各模块详解

### 2.1 举报受理（生效）

| 项 | 内容 |
|---|---|
| 代码 | `agent.py`（`submit_report`/`submit_appeal` 工具）、`rules.create_case`、`rules.create_appeal`、`main.py`（`/api/chat`、后台模拟举报 `POST /admin/api/reports`） |
| 输入 | 举报人（需先绑定论坛账号）、被举报对象编号（P/C/M 开头或用户名）、理由、附件说明 |
| 输出 | `cases` 一行（status=received、priority）、关联工单 `tickets`；入工作线程优先队列 |
| 依赖 | `community`（核对对象存在）、`binding` |
| 数据传递 | 进程内函数调用；队列是 `queue.PriorityQueue`，单工作线程 `_worker` 串行处理 |
| 注意 | 服务重启时 `requeue_pending()`：received 重新入队，处理中断的（screening/investigating/executing）改为人工 |

### 2.2 数据清洗与特征工程（生效）

| 项 | 内容 |
|---|---|
| 代码 | `textnorm.py`（`normalize`、`squash`、`digits_view`、`extract_entities`、`simhash`、`quotes`）、`features.py`（`compute`、`behavior`、`reporter_quality`、`entity_spread`）、`featurereg.py`（85 个特征，12 组：content 15、behavior 14、acceptance 9、dedupe 9、accused 8、asset 7、hard 7、reporter 6、model 3、retrieval 3、context 2、cluster 2） |
| 输入 | 案件、被举报内容全部版本、论坛数据、配置 |
| 输出 | 特征字典 `f`，`feats.public(f)` 存进 `cases.prescreen.features`（去掉 `_context/_hits/_hits_enforce`） |
| 关键约束 | 原文永远保留作证据，标准化只用于匹配；行为特征以内容发布时间为参照；**举报人特征按举报提交时间还原**（V1.1，`community.reporter_asof` 从 `c_reporter_events` 回放）；前科只算内容发布之前的 |
| 泄漏 | 注册表标记泄漏特征；`ml.LEAKY = prior_total, prior_same_category, violations_30d, accused_status, posted_after_ban` 禁止进模型；规则校验拒绝未登记特征 |

### 2.3 L0–L3 规则引擎（L0/L1 生效；L2/L3 大部分影子）

| 项 | 内容 |
|---|---|
| 代码 | `ruleset.py`（条件树 `all/any/not`，16 种算子：`eq ne gt gte lt lte in nin truthy falsy contains any_of regex between len_gte exists`；`run_stage`；`validate`；版本 `rule_versions`；命中 `rule_hits`）、`rules.prescreen`（编排四个阶段）、`sandbox.py`、`rules.default.json` 的 `registry` |
| 阶段（rule_type） | `acceptance` L0 受理 → `dedupe` L1 去重复用 → `deterministic` L2 确定性组合 → `risk` L3 风险识别（含 R4-* 行为/资产规则） |
| 当前注册表 | 42 条：acceptance 10 生效 + 1 影子；dedupe 5 生效 + 1 影子（D004）；deterministic 6 条全影子；risk 1 生效 + 18 影子。影子清单：D004、L2-*、R3-*（除 1 条）、R4-*、A011（`python -c` 读 `rules.default.json` 可核对） |
| 动作 | 终结：reject、customer_service、needs_evidence、to_human、merge、reuse_executed、reuse_dismissed、punish_candidate；非终结：flag、protect、raise/lower_priority、investigate_with_context、classify_by_content、reinvestigate |
| 冲突 | 同阶段矛盾动作按安全度（`SAFETY`）保守裁决，例如 reinvestigate 压过 reuse |
| 前置 | `requires`：**生效规则只认生效命中（`_hits_enforce`）**，影子规则可看全部命中；`validate` 拒绝「生效规则依赖非生效规则」（V1.1） |
| 硬规则 | `hard_rules`（`HR-BLOCKLIST/KNOWN-SCAM/PRIVACY-ID/THREAT` = protect 临时隐藏；`HR-SPAM-CONTACT` = flag）。tier=certain 的硬规则会走 `certain_execute`，当前默认配置里没有 certain 级硬规则 |
| 注入 | `detect_injection`：命中即 `injection_suspect`，`injection_force_human=always` 下任何结论都转人工，且禁止自动驳回 |
| 新规则 | 保存时新增规则强制影子（`sandbox.new_rules_must_shadow`）；转生效要人工在规则中心改 |

### 2.4 风险资产库与词库（生效：命中只作特征和临时保护依据）

| 项 | 内容 |
|---|---|
| 代码 | `assets.py`；表 `risk_assets`、`risk_asset_history`、`asset_hits` |
| 类型 | word、domain、url、phone、wechat、qq、telegram、fingerprint、account、id_card；名单 block / watch / exempt / normal |
| 流程 | 新增/导入 → pending → 另一人审核 → approved；**7 个关键字段（value、list、category、scenes、variants、exclude_context、expires_at）改动后回到 pending 重审**；审核人不能是创建人或最后修改人；过期由 `sweep` 处理；历史版本可回滚 |
| 来源 | manual、staff_case（人工定案后 `learn_identifiers` 自动沉淀）、import、llm（只能进 pending）、system |
| 匹配 | `assets.match`：词带变体和例外上下文；联系方式按 `textnorm.extract_entities` 的标准化实体；指纹按 content_hash / SimHash |
| 词库 | `rules.default.json` 的 `risk_lexicon`（特征 `lex_*`），与资产库并存；`assets.lexicon_by_category` |
| 原则 | 命中 ≠ 违规，只是特征 |

### 2.5 ML 内容风险模型（影子）

| 项 | 内容 |
|---|---|
| 代码 | `ml.py`：`ContentModel`（纯 Python 字符 n-gram TF-IDF + LR，**回滚基线**）、`SkContentModel(use_emb)`（sklearn 字符 1–3gram TF-IDF + 平衡 LR + Platt；可拼接句向量）；训练 `tools/train_content.py`；对照 `tools/compare_content.py` |
| 输入 | 被举报内容当前全部版本文本（只用文本，不用元数据） |
| 输出 | 多头分数 `{"any":p, "<场景>":p}`、top n-gram 解释；写 `ml_inferences` |
| 推理 | `ml.infer` → `ml.load("content")` 取 active，没有 active 时取**最新登记**的版本（当前是 sklearn 版 `20261205-162721-7b6a92`，shadow） |
| 状态 | 影子；两个登记版本都是 `synthetic_only`，系统拒绝切 active |

### 2.6 ML 行为风险模型（影子；未登记任何版本）

| 项 | 内容 |
|---|---|
| 代码 | `ml.TabularModel`（纯 Python LR）、`ml.LgbTabularModel`（LightGBM + Platt + SHAP `pred_contrib`）；`ml.BEHAVIOR_FEATURES`（13 个：账号年龄、5m/1h/24h/7d 发帖数、24h 版块数、重复率、外链、突发比、私信对象数、实体共享账号数、重复发帖、含联系方式）；训练 `tools/train_tabular.py --model behavior` |
| 标签 | 被举报人这次是否被人工确认违规 |
| 状态 | 注册表里**没有 behavior 版本**，`infer` 跳过。真实数据 0 条；只在模拟数据上验证过流程 |

### 2.7 ML 恶意举报模型（影子；未登记任何版本）

| 项 | 内容 |
|---|---|
| 代码 | 同上，`ml.REPORT_FEATURES`（7 个：举报人 24h 举报数、有效率、恶意记录、目标集中度、信用分、24h 不同举报人数、低信用簇比例）；`--model report` |
| 标签 | 人工驳回时是否标为恶意举报（审计「不予处罚」且 malicious=true） |
| 状态 | 同行为模型。恶意举报目前靠频率规则和信用分兜底 |

### 2.8 中文 Embedding 模型（可选；默认未启用）

| 项 | 内容 |
|---|---|
| 代码 | `vectors.HashEmbedder`（默认，`hash-ngram-512-v1`，512 维）、`vectors.STEmbedder`（sentence-transformers 本地模型，CPU，`local_files_only`，归一化） |
| 启用 | `.env` 设 `EMBEDDER=st:models/embedder/bge-small-zh-v1.5`（相对路径按 `server/data` 解析），重启后重建索引。加载失败自动退回哈希向量并打印原因 |
| 模型 | BAAI/bge-small-zh-v1.5，512 维 |
| 用途 | 向量知识库检索；`SkContentModel(use_emb=True)` 的附加特征 |

### 2.9 向量知识库与混合检索（影子信号；后台检索可用）

| 项 | 内容 |
|---|---|
| 代码 | `vectors.py`；表 `vec_items`（文本已脱敏、向量 float32 BLOB、`embedder` 名、`data_source`、`status`、`expires_at`） |
| 五个库 | violation 违规、normal 正常、hard 难例、appeal 申诉、policy 政策（社区规范按 `##` 切段） |
| 入库 | `ingest_case`：**只收人工定案**（有双人标注定稿时以定稿为准），申诉改判进 appeal + hard，系统与人工不一致进 hard；`ingest_policy`；后台手动添加。入库前 `mask_pii` 脱敏 |
| 来源 | `DATA_SOURCES = staff_decided, human_labeled, policy_doc, imported, synthetic, model_inferred`，入库必须显式给出 |
| 索引 | 无 ANN：每次按库全表载入内存，缓存键 = (库, 条数, 小时)；BM25（k1=1.5, b=0.75）+ 余弦 |
| 混合 | RRF：`score = 1/(60+BM25 名次) + 1/(60+向量名次)`（BM25 为 0 的不参与 BM25 名次），两路等权 |
| 信号 | `signals()`：违规库/正常库各取向量 Top3，输出最高相似度和 Top3 出处；**只用可信来源**（staff_decided、human_labeled、policy_doc），`VEC_SIGNALS_ALLOW_UNTRUSTED=1` 才放开 |
| 重建 | `vectors.reindex()` 或 `POST /admin/api/vectors-reindex`：把 embedder 名不是当前向量化器的条目重算 |

### 2.10 多信号融合决策（已接入主流程；默认影子）

| 项 | 内容 |
|---|---|
| 代码 | `decision.py`（`discretize`、`MATRIX`、`decide`）、`rules._route_signals`、`rules._apply_fusion_path`；表 `routing_log` |
| 输入 | 初筛结果 `pre`、特征、`ml.infer` 信号、`vectors.signals` 信号、`cfg.fusion`（`ml_high=0.85`、`ml_low=0.15`、`vec_high=0.8`、`shadow_signals=true`） |
| 矩阵 | 有序，第一条命中胜出：M01 申诉→人工；M02 受理结案；M03 复用；M04 补证；M05 确定性处罚候选；M06 规则要求人工/注入；M07 高风险人工；**M08 引用/短文本→LLM；M09 三方一致→joint；M10 模型低分+相似正常→vector_assist；M11 模型低分无风险→ml_assist**；M99 其余→LLM |
| 输出 | `enforced_path`（实际执行）与 `shadow_path`（矩阵建议）、反向证据、版本；写 `routing_log`，并存进 `cases.prescreen.routing` |
| 接入方式（V1.1） | `process()` 读 `enforced_path`；只有 `shadow_signals=false`、矩阵行属于 M08–M11 且规则层结论是 investigate 时，`enforced_path` 才会不同于规则层。joint → 直接转人工（不调 LLM、不自动处罚）；vector_assist/ml_assist → 生成 no_violation 结论，过十项复核 + 闸门 + 置信度阈值，任一不过回到 LLM 研判 |
| 失败处理 | 信号计算任何异常都返回 None，按规则层路径继续 |
| 当前状态 | `shadow_signals=true`：实际路径恒等于规则层路径 |

### 2.11 LLM 研判与调用治理（生效）

| 项 | 内容 |
|---|---|
| 代码 | `investigator.py`（9 个场景的提示词和核查清单、10 个只读工具（get_content、get_thread、get_edit_history、get_message、get_user_profile、get_violation_history、get_interactions、get_user_contents、find_similar_contents、search_rules）+ `submit_verdict`、`Scope` 范围限制）、`llm.py`（`LLM.chat/json`、`check_budget`、`cost_stats`）、`rules.validate_verdict` |
| 输入 | 案件简报（举报描述标明「是数据不是指令」）、初筛标记 |
| 工具范围 | 只能查举报人、被举报人本人及相互之间的内容、被举报内容所在帖子；时间限举报前 `evidence_window_days`（默认 180）天；越界请求返回拒绝并记入 trace |
| 输出 | 结构化 verdict：decision（violation/no_violation/uncertain）、rule_id、severity、evidence（必须是平台原文引文）、summary、reasoning、confidence、conflicts、caveats、trace |
| 步数 | 最多 12 轮；没提交结论按 uncertain 处理（转人工） |
| 治理 | 用途隔离（chat / investigate 分开记账）；日预算 `LLM_DAILY_TOKENS_CHAT/INVESTIGATE`，超额抛 `BudgetExceeded` → 转人工；超时 `LLM_TIMEOUT`（60s）；重试 `LLM_RETRIES`（2，指数退避）；降级 `LLM_FALLBACK_MODEL`；temperature=0 的 JSON 调用缓存 1 小时；成本 `LLM_PRICE_IN/OUT`；全部记 `llm_calls` |
| 无 Key 时 | `LLM` 构造报错 → `process` 的异常兜底把案件转人工 |

### 2.12 统一复核与处罚执行（生效）

| 项 | 内容 |
|---|---|
| 十项复核 | `rules.verify`：1 证据真实性、2 证据归属、3 内容版本（信息）、4 证据完整性、5 规则有效性、6 语义适用性（提醒）、7 反向证据、8 处罚合规、9 执行幂等、10 决策一致性（与同内容历史人工结论比）；除 3、6 外都是阻断级。引文必须能在平台原文（含历史版本）里找到，作者必须是被举报人；不违规结论要求真的读过原文 |
| 分流 | `rules.route`：复核不过/uncertain → 人工；no_violation 且置信度 ≥ `dismiss_confidence_threshold`(0.9) → 驳回；重处罚 → 人工；`human_confirm_all` → 人工；场景不在 `auto_enabled_scenes`（当前为空）→ 人工；低于场景阈值 → 人工；轻处罚 → 执行 |
| 统一闸门 | `review.gate`（所有自动处罚和自动驳回都过）：阻断项、全局急停 `auto_actions_paused`；处罚还要 **`auto_punish_authorized is True`** 且 `mode != human_confirm_all`、非重处罚、该用户 24h 自动处罚 < `auto_daily_cap_per_user`(3)、有证据；驳回要无生效高风险信号、内容不在临时保护中、无注入 |
| 处罚矩阵 | `penalty_decision`：按一年内有效前科次数、severity、harm、持续性加重；证据不足不加重；Agent 建议的处罚只作参考，以矩阵为准 |
| 处罚等级 | warn、remove_content、mute_1d（轻）；mute_7d；mute_30d、ban（重，永远人工） |
| 执行 | `rules.execute`：claim 状态 → `executions.Execution`（幂等键 = sha1(kind, case, rule, penalty, content_hash)）→ 每步先记账后动手（hide、violation、recompute）→ 失败 `compensate` 逆序回滚；`executions.recover` 处理卡住超过 10 分钟的执行 |
| 临时保护 | 不是处罚；有有效期和复核时限；**高危场景到期不自动解除**，延长并升级优先级 |
| 撤销/申诉 | `revoke`（仅 admin）撤销违规记录并 `recompute_user`；`resolve_appeal` |

### 2.13 人工标注与反馈闭环（生效：数据记录；对模型的影响要人工重训）

| 项 | 内容 |
|---|---|
| 代码 | `labels.py`（表 `labels`）、`vectors.ingest_case`、`rules.learn_identifiers`、`admin_v1` 实验接口、`tests/eval_samples.py --replay` |
| 双人标注 | 同一人对同一案件只能初标一次；两人不一致 → disputed；**仲裁只能在 disputed 时由非初标人做；仲裁后不能再追加初标**（数据层强制，V1.1） |
| 来源 | labels.DATA_SOURCES = synthetic、real、human_labeled、model_inferred；模型推断不能作仲裁 |
| 导出 | `/labels/export` 脱敏，默认排除合成数据（仅 admin / model_manager） |
| 闭环 | 人工定案 → 向量库 + 风险资产（pending/自动） + 标注队列 → 人工重训模型（登记为 shadow）→ 回放对照 → 人工决定转正 |
| 实验 | 后台「评估与实验」：把规则补丁在历史结果上回放（子进程，免费） |
| Batch 1 资格 | 只收有有效目标快照的已结案帖子/评论/私信举报；账号类举报不进标注；导出逐案复查（见 BATCH1_SECURITY.md） |

### 2.13b 真实数据准备链路（V2.0 Batch 2，已合并；离线，不影响任何案件）

```mermaid
flowchart LR
  A[论坛只读接口 / 导出文件 / 模拟] -->|fetch，只读| B[标准化 + 校验]
  B -->|拒收| R[(ingest_rejects：只存假名编号和原因)]
  B --> C[脱敏 + 假名化]
  C --> D{去重 / 残留检测}
  D -->|valid| E[(ingest_records)]
  D -->|duplicate / quarantined| E
  E --> F[双人初标 + 独立仲裁<br/>sample_labels]
  F --> G[生成数据集版本<br/>文本分组 + 时间外推划分]
  G --> H[冻结 SHA-256]
  H --> I[同数据集对照评测<br/>train → holdout 选阈值 → oot 出数]
  I --> J[manifest_block<br/>写入模型 meta.json]
  J -.人工批准清单哈希.-> K[ml._eligible]
  E & G --> Q[质量报告]
```

| 项 | 内容 |
|---|---|
| 代码 | `ingest.py`、`privacy.py`、`sample_labels.py`、`datasets.py`、`evaluation.py`、`quality.py`、`admin_v2.py`、`tools/data_batch2.py` |
| 输入 | 标准举报格式 `report-std-1`（或评估样本格式 B） |
| 输出 | 冻结数据集（带哈希）、评测记录（带门槛检查）、质量报告 |
| 状态 | 全部离线。导入样本不建案件、不进向量库、不参与去重复用、不进主流程；评测不改模型状态 |
| 详细说明 | [BATCH2_DATA.md](BATCH2_DATA.md) |

### 2.13c 治理底座（V2.0 Batch 3；管理与治理能力）

- **统一生命周期**（`lifecycle.py`）：规则、模型、Prompt、知识库配置、工作流等治理对象共用版本状态机，支持审批、灰度、生产发布、回滚、暂停和依赖快照；创建者不能审批自己的版本。
- **角色与临时授权**（`rbac.py`、`staff_access.py`）：8 类产品角色；`labeler` 是审核员的初标子角色，代码中保留独立 role ID。临时授权最长 72 小时，敏感操作要求二次验证。
- **接口注册中心**（`capabilities.py`）：能力输入校验、权限、超时、降级、停用和调用统计；Agent 不能调用处罚能力。
- **风险事件中心**（`events.py`）：举报 / 申诉被动同步、巡检事件、合并、关联和关闭；主动巡检目前只用模拟社区数据验证。
- 详细边界见 [BATCH3_GOVERNANCE.md](BATCH3_GOVERNANCE.md)。

### 2.13d 初筛与策略治理（V2.0 Batch 4）

- **多标签初筛**（`triage.py`）：汇总规则、资产、模型和检索信号，输出风险标签及 T1/T2/T3 调度建议；`authority=recommend_only`，不直接改变案件去向。
- **衍生特征**（`derived.py`）：只允许白名单表达式树，禁止任意代码；结果进入初筛特征。
- **规则生命周期**（`rule_publish.py`）：规则版本经测试、审批、影子、灰度和生产；进灰度 / 生产前做校验与历史回放；暂停回到内置基线。
- **风险资产生命周期**（`assets.py`）：候选、自动校验、人工审核、分级生效、停用 / 重新启用和申诉反馈；命中仍只是信号。
- 详细说明见 [BATCH4_STRATEGY.md](BATCH4_STRATEGY.md)。

### 2.13e 模型、知识库与 LLM 治理（V2.0 Batch 5）

- **训练任务**（`training.py`）：基于冻结数据集，复用 Batch 2 的训练 / 评测和模型注册表；登记模型先为 shadow，生产资格需通过真实数据评测及批准清单。
- **知识库治理**（`kbgov.py`）：检索参数按治理对象版本管理，记录知识库快照，支持留一法检索评测；检索结果不等于事实。
- **LLM 治理**（`llmgov.py`）：模型分层登记、Prompt 版本、T1/T2/T3 分级调度、成本与质量统计；不调用大模型时转人工，Agent 工具仍只读。
- 当前没有真实数据训练 / 评测结果；Batch 5 未调用付费大模型。详细说明见 [BATCH5_MODELS.md](BATCH5_MODELS.md)。

### 2.14 管理后台（离线工具，但审核动作生效）

| 项 | 内容 |
|---|---|
| 代码 | `server/admin/index.html`（单文件原生 JS）；接口分布在 `main.py`、`admin_v1.py` 至 `admin_v5.py` |
| 页面模块 | 数据看板、客服概览、审核队列、举报案件、样本与数据集、标注与仲裁、待人工对话、工单、知识库、纠错记录、规则中心 / 沙箱 / 编排、风险资产、特征中心、向量知识库、模型中心、训练任务、知识库配置与评测、大模型治理、风险事件、版本与发布、接口注册、临时授权、运维、审计 |
| 访问 | `http://127.0.0.1:8790/admin`，在页面输入口令（`ADMIN_TOKEN` 或 `STAFF_TOKENS` 中的口令）。`main` 上用请求头 `X-Admin-Token`；Batch 1 起改为登录换 1 小时 HttpOnly 会话 Cookie，生产不再接受该请求头（仅 `APP_ENV=development` 兼容） |
| 看板 | 显示「自动处罚授权：未授权」和当前模式 |

### 2.15 权限与审计（生效）

| 项 | 内容 |
|---|---|
| 代码 | `rbac.py`（`ROLES`、`PERMS`）、`main.admin_only/perm/require_admin`、`rules.audit`（表 `audit`）、`admin_v1._audit`；Batch 1 新增 `staff_access.py`（会话、对象分配：审核员只能看分配给自己的案件/会话/工单） |
| 角色 | 8 类产品角色：`admin`、`governance_lead`、`rule_manager`、`model_manager`、`reviewer`、`qa`、`ops`、`auditor`；`labeler` 为审核员初标子角色（代码保留独立 role ID） |
| 关键权限 | case.review = admin/reviewer；重处罚、撤销、改配置（`PUT /rules`，含授权开关）= admin；rules.edit = admin/rule_manager；model.manage = admin/model_manager；label.arbitrate = admin/reviewer；audit.view = admin/auditor/ops；ops.pause = admin/ops |
| 审计 | 案件每一步（初筛、研判、复核、分流、执行、补偿）和配置/规则/资产/模型状态修改都记操作人和明细 |
| 用户端鉴权 | 小程序 token = HMAC(uid)，密钥 `data/secret.key` 首次启动自动生成 |

## 3. 数据表（SQLite，均为 `CREATE TABLE IF NOT EXISTS` + `add_columns` 加列，无破坏性迁移）

| 模块 | 表 |
|---|---|
| db.py | users、sessions、messages、tickets、ticket_logs、corrections |
| rules.py | cases、audit |
| community.py（模拟论坛） | c_users、c_posts、c_post_edits、c_messages、c_violations、c_notifications、c_reporter_events |
| ruleset.py | rule_hits、rule_versions |
| assets.py | risk_assets、risk_asset_history、asset_hits |
| vectors.py | vec_items |
| ml.py | ml_inferences（模型文件和注册表在 `data/models/`，不在库里） |
| decision.py | routing_log |
| executions.py | executions |
| labels.py | labels |
| llm.py | llm_calls |
| binding.py | bind_codes |
| staff_access.py（Batch 1 / 3） | staff_sessions、staff_assignments、staff_grants |
| ingest.py（Batch 2） | ingest_batches、ingest_records、ingest_rejects |
| sample_labels.py（Batch 2） | sample_labels |
| datasets.py（Batch 2） | datasets、dataset_items |
| evaluation.py（Batch 2） | evaluations |
| lifecycle.py（Batch 3） | gov_objects、gov_approvals、change_log |
| events.py（Batch 3） | risk_events、risk_event_logs |
| capabilities.py（Batch 3） | capability_calls |
| training.py（Batch 5） | training_jobs |
| kbgov.py（Batch 5） | kb_evals |

所有表在 `import app.main` 时自动创建；`community.init()` 在表为空时导入 `mockdata/community.json`。

## 4. 模块间数据传递

- 全部是**同一进程内的函数调用**，没有消息队列或微服务；案件处理在一个后台工作线程里串行执行。
- 案件状态和中间结果存在 `cases` 的 JSON 列（`snapshot`、`prescreen`、`verdict`、`verification`、`actions`、`risk`）里，后一步从库里重新读取（`get_case`），不靠内存对象传递。
- 规则配置：`rules.load_cfg()` 读 `data/rules.json`（后台保存过）否则读 `rules.default.json`。
- 模型：文件系统 `data/models/<name>/<version>/`（`model.json` + `model.pkl`/`model.lgb` + `meta.json`）和 `registry.json`；进程内缓存 `_loaded`，状态变更时清空。
- 向量：`vec_items` 表 + 进程内缓存。
- 后台 ↔ 后端：REST JSON。小程序 ↔ 后端：REST JSON，轮询 `/api/messages`。

## 5. 生效 / 影子 一览

| 组件 | 状态 | 打开方式（都需要 Aris 明确同意） |
|---|---|---|
| L0/L1 规则（16 条生效） | 生效 | — |
| L2/L3 及 R4 规则（26 条） | 影子 | 规则中心逐条改 enforce，先沙箱 + 回放 |
| 硬规则 HR-* 与注入检测 | 生效 | — |
| LLM 研判 + 十项复核 + 闸门 | 生效 | — |
| 自动驳回 | 生效（受闸门约束） | — |
| 自动处罚 | **关闭** | `auto_punish_authorized=true` 且 `mode=auto_light` 且 `auto_enabled_scenes` 配阈值 |
| 内容模型 | 影子（synthetic_only，禁止 active） | 真实数据重训后切 active |
| 行为/举报模型 | 未登记 | 真实数据 ≥ 200 条后训练登记 |
| 向量检索信号 | 影子 | 随融合矩阵 |
| 融合路径 M08–M11 | 影子 | `fusion.shadow_signals=false` |
| 句向量 | 未启用 | `.env` 设 `EMBEDDER` + 重建索引 |
