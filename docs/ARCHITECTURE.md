# 架构（V1.0）

一句话：**规则层做确定性判断和兜底，模型/检索只出信号（默认影子），LLM 只做复杂语义研判，所有自动动作都要过统一复核闸门，重处罚永远人工。**

## 分层

| 层 | 作用 | 代码 |
|---|---|---|
| L0 接入 | 小程序客服对话、举报、工单、补证；后台 API；7 种角色鉴权 | `main.py` `agent.py` `rbac.py` `admin_v1.py` |
| L1 标准化 | NFKC、去零宽、繁转简、谐音/拆字还原、数字视图；实体抽取（手机号/证件/微信/QQ/TG/域名）；SimHash 近似重复；引用识别。原文永远保留作证据 | `textnorm.py` |
| L2 特征 | 内容、行为（多时间窗）、账号、关系、举报人信誉、资产命中、文本指纹。每个特征在注册表登记（含泄漏标记） | `features.py` `featurereg.py` |
| L3 规则 | 规则注册表：12 类、`all/any/not` 条件树、16 种算子、`requires` 前置、影子/生效/停用、版本与回滚、沙箱试跑；风险资产库（审核、过期、例外上下文、命中精度） | `ruleset.py` `rules.py` `assets.py` `sandbox.py` |
| L4 信号 | 五个知识库（违规/正常/难例/申诉/政策）的 BM25+向量混合检索；内容多头模型 + 行为/举报表格模型（校准、注册表）；突发与聚簇异常 | `vectors.py` `ml.py` |
| L5 融合 | 透明决策矩阵 M01–M11/M99，9 条路径。**实际路径由规则层决定，矩阵只记影子路径**，写 `routing_log` 供对比 | `decision.py` |
| L6 研判 | LLM 研判 Agent（只读工具 + 结构化结论）；预算、超时、重试、降级模型、缓存、成本记账；客服快速通道 | `investigator.py` `llm.py` `agent.py` |
| L7 复核与执行 | 十项复核（阻断/提醒/信息三级）、统一复核闸门、处罚矩阵因子、幂等执行 + 补偿、到期恢复、全局暂停、每人每日自动上限 | `rules.py` `review.py` `executions.py` |
| 闭环 | 人工定案自动沉淀到向量库与标注队列；双人标注 + 仲裁；回放实验；审计日志；备份 | `labels.py` `metrics.py` `backup.py` |

## 一条举报怎么走

1. 受理：对象存在性、举报频率、举报自己 → 客服说明；同内容同版本已有结论 → 复用；进行中 → 合并。
2. 特征 + 规则初筛：命中 `terminal` 动作直接定去向（不受理/补证/人工/处罚候选/复用），否则加标记后进研判。
3. 高风险场景先临时隐藏（保护），**高风险保护不会因超时自动解除**。
4. 融合信号（影子）：模型分、相似案例、资产命中 → 矩阵算出影子路径，记 `routing_log`。
5. LLM 研判（需要时）→ 十项复核 → `route()`：`execute / dismiss / human`。
6. 统一复核闸门（所有自动处罚/驳回都过）：阻断项失败、全局暂停、重处罚、当日自动上限、高风险/保护/注入时禁止自动驳回 → 改人工。
7. 执行：幂等键 + 逐步记录 + 失败逆序补偿；`sweep` 定期恢复卡住的执行和过期保护。
8. 定案后：写审计、沉淀到知识库与标注队列、更新风险资产命中精度。

## 九条路径

| 路径 | 含义 | 当前状态 |
|---|---|---|
| rule_close | 确定性规则独立结案 | 生效（处罚仍需过闸门；评测/默认配置下处罚一律人工确认） |
| reuse | 同内容同版本历史结论复用 | 生效 |
| needs_evidence | 信息不足等补证 | 生效（不计入自动结案） |
| high_risk_human | 高风险/注入/规则要求人工 | 生效 |
| appeal_review | 申诉人工复核 | 生效 |
| llm_deep | LLM 深度研判 | 生效 |
| joint | 规则词库 + 模型 + 相似违规三方一致 | **影子** |
| vector_assist | 模型低分 + 相似正常案例 | **影子** |
| ml_assist | 模型低分且无任何风险信号 | **影子** |

影子路径要转正，需要：真实人工标注数据上的回放达标 + 模型注册表里非合成数据训练的版本转 active + 修改 `fusion.shadow_signals=false`。见 [ITERATION.md](ITERATION.md)。

## 数据表（SQLite，新增均为加列/新表，无破坏性迁移）

cases、case_reports、audit、registry/rule_versions、assets/asset_history、vec_items、ml_inferences、routing_log、executions/execution_steps、labels、llm_calls、sessions/messages/tickets/corrections。

## 依赖选择

运行时只依赖 fastapi、uvicorn、openai、python-dotenv、httpx。TF-IDF+LR、BM25、哈希向量、校准、AUC/ECE 全部纯 Python 实现，接口可插拔：`EMBEDDER=st:<path>` 换句向量模型，`ml.py` 的模型类可替换成 sklearn/LightGBM。理由见 [DECISIONS.md](DECISIONS.md)。
