# 05 已知问题与路线图

> 基准：V1.1（`b44ad5e`）+ 交接提交。分级：
> - **P0**：上线（接真实用户、真实处罚）前必须解决；
> - **P1**：影响可靠性、安全或可维护性，应在扩大使用前解决；
> - **P2**：改进项。
>
> 每条都写明：发现原因、涉及文件、当前状态、建议修复方案、验收标准。
> 「当前状态」只写代码里能核实的事实。任何修复都不得绕过统一复核闸门，不得开启真实自动处罚（见 [AGENT_ENTRYPOINT.md](AGENT_ENTRYPOINT.md)）。
> 已在 V1.1 修复的 6 项独立审查问题见 [KNOWN_ISSUES.md](KNOWN_ISSUES.md) 第一节，这里不重复。

## P0

### P0-1 没有真实标注数据
- **发现原因**：V1.0/V1.1 评测时统计数据来源：1000 条样本全部是 AI 生成的合成数据；数据库 `cases` 0 条；`train_tabular --source db` 0 行。
- **涉及文件**：`server/data/samples/`（本地）、`labels.py`、`tools/train_content.py`、`tools/train_tabular.py`、`tests/eval_samples.py`
- **当前状态**：所有模型影子运行；内容模型 `synthetic_only` 禁止上线；行为/举报模型未登记。
- **建议修复**：接入真实论坛（P0-2）后，用后台「标注与仲裁」做双人标注；导出 `/labels/export`；按 03 文档第 9 节重训和对照。
- **验收标准**：≥ 500 条双人标注真实案件（每个开放场景 ≥ 100 条）；行为/举报模型各 ≥ 200 条人工定案且两类都有；标注一致率（`labels.agreement`）有记录。
- **V2 进展（Batch 2 分支，未合并）**：工具已就绪：历史举报可只读导入并脱敏，后台「样本与数据集」页做双人标注和仲裁，一致率和 kappa 自动统计，可生成并冻结 `verified_real` 数据集。仍缺真实数据本身。

### P0-2 论坛数据接口是模拟的
- **发现原因**：`community.py` 文件头写明「社区数据接口（模拟）」；数据来自 `mockdata/community.json`；隐藏/禁言/封号只写本地 `c_*` 表。
- **涉及文件**：`app/community.py`、`app/binding.py`（验证码发站内信）、`app/rules.py`（execute/revoke 调用 community）、`app/executions.py`
- **当前状态**：只能演示和测试，无法处理真实案件。
- **建议修复**：保持 `community.py` 现有函数签名不变，内部改为调用论坛真实接口（读帖子/评论/私信/编辑历史/用户；执行隐藏/禁言/封号/通知）。执行接口要接收系统传入的幂等键，并提供撤销接口，供 `executions.compensate` 使用。上层规则和 Agent 不应改动。
- **验收标准**：四套测试仍全过（测试继续用模拟实现，可通过配置切换）；在测试论坛上：同一幂等键重复执行只生效一次；任一步失败能逆序回滚；撤销后用户状态与论坛一致。
- **V2 进展（Batch 2 分支，未合并）**：只读的历史举报接入已完成（`ingest.ReadOnlyHttpConnector`，只发 GET `/reports`，约定见 BATCH2_DATA.md 第 3 节），等论坛侧提供接口和只读凭据。`community.py` 的实时读取和处罚执行接口仍是模拟的，Batch 2 没有改。

### P0-3 没有时间外验证
- **发现原因**：交接盘点评测方法时确认：只有按文本分组和按账号分组的划分，没有按时间切的测试集；合成样本没有可信时间。
- **涉及文件**：`tests/eval_samples.py`（`split_of`）、`tools/train_content.py`、`tools/train_tabular.py`、`tools/compare_content.py`
- **当前状态**：未实现。`train_tabular` 只检查「特征时间 ≤ 标签时间」。
- **建议修复**：真实数据上增加 `--split time`：按定案时间排序，最早 70% 训练（其中按分组切校准集），最近 30% 测试；同时保留文本分组去重（测试集里与训练集重复的文本剔除）。
- **验收标准**：03 文档的每张对照表都有「时间外」一列；模型转 active 的门槛按时间外结果判定。
- **V2 进展**：Batch 1 让模型生效必须带「通过的时间外评测」清单；Batch 2 实现了时间外推划分（`datasets.assign_splits`）和按 oot 判门槛的评测（`evaluation.evaluate`）。没有真实数据前不能算完成。

### P0-4 LLM 侧指标未测
- **发现原因**：Aris 指示 V1.0/V1.1 不做 LLM 指标测试（上一次全量 LLM 评测耗光余额）。
- **涉及文件**：`tests/eval_samples.py`（不带 `--replay` 会真实调用）、`app/llm.py`、`app/investigator.py`
- **当前状态**：只有 2026-12-04 一次基线（合成数据）。研判准确率、单案 token、成本、时延均无真实数据。
- **建议修复**：**先取得 Aris 对费用的书面同意**，设 `LLM_DAILY_TOKENS_INVESTIGATE` 上限，用 `--limit` 小批量跑真实数据，`--resume` 续跑。
- **验收标准**：报告含各场景研判准确率、uncertain 比例、单案平均 token 和费用、p50/p95 时延、失败与重试率。

### P0-5 后台鉴权不适合生产
- **发现原因**：`SECURITY.md` 残余风险盘点。
- **涉及文件**：`app/main.py`（`admin_only`、`CORSMiddleware allow_origins=["*"]`）、`server/admin/index.html`（口令存 localStorage）
- **当前状态**：静态口令 + 请求头；无登录失败限速；CORS 全放开；无 HTTPS（依赖反向代理）。
- **建议修复**：接企业 SSO 或短期会话；登录限速；CORS 限定后台域名；HTTPS 反向代理；后台限 IP。
- **验收标准**：口令错误 N 次后锁定；跨域请求被拒；重处罚和配置修改需要二次确认且有审计。
- **V2 进展（Batch 1，PR #1 未合并）**：会话登录（1 小时，HttpOnly/Secure/SameSite=Strict）、登录限速、CORS 必须显式配置、生产不再接受口令请求头、审核员对象级授权、GET 权限矩阵。企业 SSO、边缘限速仍待部署侧。

### P0-6 没有定时调度
- **发现原因**：读 `rules._worker` 发现 `sweep()` 只由案件工作线程顺带执行（每 60 秒最多一次），且线程在第一次有案件入队时才启动；备份没有定时。
- **涉及文件**：`app/rules.py`（`_worker`、`sweep`、`process_async`）、`app/backup.py`
- **当前状态**：服务启动后若没有新案件，补证逾期结案、临时保护到期处理、资产过期都不会发生。
- **建议修复**：外部定时任务每 5 分钟调 `POST /admin/api/sweep`、每天调 `POST /admin/api/ops/backup`；或在 `_startup` 启动独立的清扫线程（改动 `rules.py` 需按「修改主流程」走端到端测试）。
- **验收标准**：服务空闲 1 小时内，逾期补证案件被结案、到期保护被处理；每天有一份备份。

### P0-7 微信端未按生产配置
- **发现原因**：`config.py` 注释；`.env` 未设 `WX_APPID/WX_SECRET` 时为开发模式。
- **涉及文件**：`app/main.py`（`/api/login`）、`miniprogram/`
- **当前状态**：开发模式用设备随机 ID 当用户；未接微信内容安全接口；未配置合法域名和隐私协议。
- **建议修复**：填 AppID/Secret 走 code2session；配置合法域名、隐私协议；评估接入内容安全接口。
- **验收标准**：真机登录拿到真实 openid；伪造 token 被拒（test_flow 已覆盖签名校验）。

## P1

### P1-1 `rules.py` 过大
- **发现原因**：约 1300 行，包含建案、初筛、复核、分流、执行、撤销、申诉、清扫、工作线程。
- **涉及文件**：`app/rules.py`
- **当前状态**：可用、测试覆盖较全，但修改容易牵连。
- **建议修复**：只在有需要时按职责**原样搬移**拆分（例如 `verify/route` → `review_checks.py`，`execute/dismiss/revoke` → `actions.py`），保持 `rules.xxx` 名称可用（重新导出），不改逻辑。**不要借拆分重写。**
- **验收标准**：四套测试全过；1000 条回放结果与拆分前逐条一致。

### P1-2 SQLite 并发与扩展
- **发现原因**：`db.py` 单连接 + 进程内锁。
- **涉及文件**：`app/db.py` 及所有建表模块
- **当前状态**：单进程单机；多进程部署会写锁冲突。
- **建议修复**：迁移 PostgreSQL（属于不可逆迁移，需 Aris 同意）；在此之前不要多进程部署。
- **验收标准**：迁移脚本可重复执行、有回退；四套测试在新库上全过；数据行数核对一致。

### P1-3 向量检索全表扫描
- **发现原因**：`vectors._load` 全表载入内存，`search` 暴力余弦。
- **涉及文件**：`app/vectors.py`
- **当前状态**：库为空或几百条时没问题；超过约 1 万条会变慢、占内存。
- **建议修复**：引入 ANN（sqlite-vec 或 FAISS）作为可选后端，保留现有实现为回退；新增依赖需 Aris 同意。
- **验收标准**：同一评测集 Recall@5 / MRR 与暴力检索差异 < 1%；10 万条时单次检索 p95 < 50 ms。

### P1-4 句向量资源与未登记版本
- **发现原因**：V1.1 对照：sk-emb 版 p95 10 ms、进程 659 MB；该版本加载依赖 `EMBEDDER`，未登记。
- **涉及文件**：`app/ml.py`（`SkContentModel`）、`app/vectors.py`（`STEmbedder`）
- **当前状态**：服务默认不启用句向量。
- **建议修复**：部署机确认内存后设 `EMBEDDER`、重建索引，再用 `--backend sk-emb` 登记（shadow）；加载失败时 `ml_status` 有记录。
- **验收标准**：启用后 `/health` 正常、检索信号来自 `st:` 向量化器；`ml.infer` 无加载失败。

### P1-5 fraud 场景误杀率高
- **发现原因**：V1.1 对照，三个后端 fraud 误杀率都是 30%（10 条正常里 3 条，「谈论诈骗」的正常内容）。
- **涉及文件**：`app/ml.py`、`rules.default.json`（fraud 相关词库和规则）
- **当前状态**：只影响影子分数。
- **建议修复**：真实数据里收集反诈提醒、受害者求助类正常样本进 normal/hard 库；考虑引用识别特征。
- **验收标准**：真实数据上 fraud 误杀率 ≤ 5% 且不劣于纯 Python 基线。

### P1-6 V1.1 之前的举报人信用历史无法还原
- **发现原因**：V1.1 修时间穿越时新增 `c_reporter_events`，只记录之后的变化。
- **涉及文件**：`app/community.py`（`reporter_asof`）、`app/features.py`
- **当前状态**：旧案件的举报人特征按事件表缺失时的近似值。当前库里 0 案件，实际无影响。
- **建议修复**：接真实论坛时从论坛历史回填事件，或训练时排除 V1.1 之前的案件。
- **验收标准**：训练数据里没有依赖近似值的样本（脚本输出统计）。

### P1-7 融合辅助驳回的风险
- **发现原因**：M10/M11 设计评审：模型低分 + 相似正常案例可能放过新型变体。
- **涉及文件**：`app/decision.py`、`app/rules.py`（`_apply_fusion_path`）
- **当前状态**：`shadow_signals=true`，不生效。
- **建议修复**：打开前在真实数据上回放，统计 vector_assist/ml_assist 路径的错误驳回率；可只对低风险场景开放。
- **验收标准**：真实数据回放中这两条路径错误驳回率 ≤ 2%、高危漏放 0；Aris 书面同意。

### P1-8 joblib / pickle 加载风险
- **发现原因**：`SkContentModel` 权重用 joblib 存 `model.pkl`。
- **涉及文件**：`app/ml.py`
- **当前状态**：只加载本系统写入 `data/models/` 的文件。
- **建议修复**：禁止从外部导入模型文件；或改用 skops / ONNX。
- **验收标准**：注册表加载路径只来自 `save_model` 生成的目录；有测试覆盖。

### P1-9 注入特征过拟合
- **发现原因**：注入特征是在 40 条合成注入样本上调的。
- **涉及文件**：`rules.default.json`（`injection_patterns`）、`rules.detect_injection`
- **当前状态**：`injection_force_human=always`，命中一律转人工，漏检不会导致自动处罚（闸门另有约束），但可能导致 LLM 被带偏后的自动驳回。
- **建议修复**：收集真实注入样本；持续保留 always。
- **验收标准**：真实数据注入检出率与误报率有报告。

### P1-10 备份不完整、未加密
- **涉及文件**：`app/backup.py`
- **发现原因 / 当前状态**：只备份数据库，不含 `rules.json`、`secret.key`、`models/`；文件未加密。
- **建议修复**：备份脚本一并打包 `data/` 中的配置和模型注册表；加密并异地存放。
- **验收标准**：在新机器上只用备份包能恢复到同一状态（看板、规则版本、模型注册表一致）。

### P1-11 单工作线程串行处理
- **发现原因**：`rules.process_async` 只启动一个 `_worker` 线程；LLM 研判阻塞期间其他案件排队。
- **涉及文件**：`app/rules.py`
- **当前状态**：小流量可用。
- **建议修复**：上线前压测；需要时改为多工作线程（注意 `claim` 已做状态互斥）或独立任务队列。
- **验收标准**：目标峰值下队列等待 p95 有数据，且无重复处理（幂等测试通过）。

### P1-12 必需依赖未锁版本
- **发现原因**：`requirements.txt` 只写包名。
- **涉及文件**：`server/requirements.txt`、`server/requirements-lock.txt`（交接时新增）
- **当前状态**：生产应按 lock 文件安装。
- **建议修复**：部署用 `requirements-lock.txt`；升级依赖时先跑四套测试再更新 lock。
- **验收标准**：部署记录里有 lock 文件哈希。

### P1-13 bge-small-zh-v1.5 许可未核实
- **发现原因**：下载的模型文件里没有许可说明。
- **涉及文件**：`docs/DEPENDENCIES.md`
- **建议修复 / 验收**：在模型页确认许可并记录到 DEPENDENCIES.md，商用前完成。

## P2

| 编号 | 问题 | 发现原因 | 涉及文件 | 当前状态 | 建议修复 | 验收标准 |
|---|---|---|---|---|---|---|
| P2-1 | 无 OCR，图片里的联系方式识别不到 | 功能盘点 | `textnorm.py`、`features.py` | 附件只作参考 | 可选 OCR 后端（需同意依赖） | 图片联系方式样本检出 |
| P2-2 | 引用识别只认引号和「他说」类句式 | 代码审阅 `textnorm.quotes` | `textnorm.py` | 引用类在矩阵中交 LLM | 增加转述模式；真实难例回放 | 引用误判率下降且无回退 |
| P2-3 | 新注册恶意举报人前几次识别不到 | 模型冷启动 | `features.py`、`rules.default.json` | 靠频率规则兜底 | 设备/关系特征 | 真实数据上恶意举报召回提升 |
| P2-4 | 每人自动上限按 24h 滚动窗口 | 代码审阅 `review.gate` | `review.py` | 持续刷量需人工巡检 | 增加 7 天上限 | 测试覆盖 |
| P2-5 | 后台单文件原生 JS，无前端测试 | 架构盘点 | `server/admin/index.html` | 只靠手工逐页检查（V1.1 时 23 页无报错） | 加浏览器冒烟测试脚本 | 每页加载无 JS 错误自动检查 |
| P2-6 | `tests/demo_server.py` 有免口令 `/demo-login` | 安全盘点 | `tests/demo_server.py` | 只在演示服务器注册 | 保持；部署时确认不用它启动 | 生产启动命令不含 demo_server |
| P2-7 | Linux / macOS 未验证 | 只在 Windows 跑过 | 全部 | 代码无平台相关部分 | 在 Linux 上跑一遍 04 文档 | 四套测试全过 |
| P2-8 | 旧 V1.0 报告的 holdout 数字按 ID 划分，偏乐观 | V1.1 改划分 | `docs/EVALUATION.md` | 已加说明 | 引用一律用 V1.1 数字 | — |
| P2-9 | 实验（回放）用子进程跑，无队列和并发上限 | 代码审阅 `admin_v1.experiment_run` | `admin_v1.py` | 小规模可用 | 加并发上限 | 同时多次触发不会拖垮服务 |
| P2-10 | 自动化判定率只有 4.6% | 回放统计 | — | 保守配置的预期结果 | 不是缺陷；只有在 P0 全部完成且 Aris 授权后才考虑提高 | — |

## 仅有接口 / 代码、尚无真实实现或未启用的功能

| 功能 | 代码 | 现状 |
|---|---|---|
| 论坛读写与处罚执行 | `community.py` | 模拟（P0-2） |
| 论坛账号绑定验证码 | `binding.py` | 发到模拟站内信 |
| 微信登录 | `main.py /api/login` | 未配置时开发模式 |
| 轻处罚自动执行 | `rules.route`、`review.gate` | 代码完整，`mode`、授权、`auto_enabled_scenes` 全部关闭 |
| 行为 / 恶意举报模型推理 | `ml.infer` | 代码完整，注册表无版本 → 跳过 |
| 融合路径 joint / vector_assist / ml_assist | `decision.py`、`rules._apply_fusion_path` | 代码完整、测试覆盖，影子 |
| 句向量 | `vectors.STEmbedder` | 需 `EMBEDDER` |
| 突发异常、跨账号聚簇 | `ml.burst_anomalies`、`ml.simhash_clusters` | 只在后台展示，不进流程 |

## 仅在模拟环境运行的功能

- 无 Key 演示服务器（`tests/demo_server.py`，写死研判结果）
- 四套测试（模拟 LLM、临时数据目录）
- 行为/举报模型训练（`--source synthetic-demo`）
- 规则回放（复用合成数据上的历史 LLM 结论）

## 尚未接入的外部接口

论坛真实 API；微信内容安全接口；企业 SSO；监控告警；外部定时调度；对象存储（备份异地）；ANN 向量库。

## 后续路线（每一步都需要 Aris 安排和授权）

| 阶段 | 内容 | 前置 | 完成标准 |
|---|---|---|---|
| V1.2 数据接入 | P0-2 真实论坛接口；P0-6 调度；P0-5/P0-7 安全与登录 | Aris 提供论坛接口和测试环境 | P0-2、P0-5、P0-6、P0-7 验收通过 |
| V1.3 标注与基线 | 双人标注 ≥ 500；P0-3 时间外验证；P0-4 LLM 指标（需费用同意） | V1.2 | P0-1、P0-3、P0-4 验收通过 |
| V1.4 真实数据重训 | 用真实数据重跑 03 文档全部对照（纯 Python 基线 vs 新后端）；影子 ≥ 2 周 | V1.3 | 每个模型各场景不劣于基线、ECE ≤ 0.1，有影子一致率报告 |
| V1.5 有限放开 | 由 Aris 逐项决定：哪些影子规则/路径转正；是否在限定场景开启轻处罚自动执行（`auto_punish_authorized` + `auto_light` + 场景阈值） | V1.4 + Aris 书面授权 | 灰度一个版块，误杀率 ≤ 1%、高危漏放 0、自动驳回错误率 ≤ 2% |
| V2 生产化 | P1-2 PostgreSQL、P1-3 ANN、P1-10 备份、P1-11 并发、监控 | 视规模 | 压测与恢复演练通过 |
