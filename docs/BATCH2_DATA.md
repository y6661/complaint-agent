# V2.0 Batch 2：真实数据准备链路

Batch 2 在 Batch 1（PR #1，分支 `codex/v2-batch1`）之上，补齐「真实论坛数据 → 人工标注 → 冻结数据集 → 同数据集对照评测 → 质量报告」这条链路。它只准备数据和评测，**不改主决策流程，不改任何模型的生效状态，不开启自动处罚**。

分支：`feat/v2-batch2`（基于 `codex/v2-batch1`）。

## 1. 边界（不可放宽）

| 边界 | 做法 | 测试 |
|---|---|---|
| 只读接入 | 连接器只实现 `fetch`；HTTP 连接器只发 GET、只访问 `/reports`，`request()` 遇到非 GET 直接抛 `PermissionError`；必须 https（仅开发环境允许 localhost http） | `test_http_connector_is_read_only` |
| 导入数据不进主流程 | 只写 `ingest_*`、`sample_labels`、`datasets`、`dataset_items`、`evaluations` 五类新表；不建案件、不写论坛表、不进向量库、不参与 D001–D007 去重复用、不写处罚和执行表 | `test_mock_ingest_is_masked_read_only_and_idempotent` 对 8 张表做前后计数 |
| 原文不落库 | 入库前脱敏；账号和举报编号只存 HMAC 假名；凭据只从环境变量读，不落库不写审计 | 同上，并扫描全部导入表和审计表找原始手机号、微信号、账号、编号、token |
| 不覆盖历史 | 同一来源同一编号再次导入直接跳过；数据集冻结后不可改，只能生成新版本；没有删除接口 | 重复导入前后逐行比较；重复冻结报错 |
| 来源不冒充 | 文件导入默认 `synthetic`，标为 `real` 必须显式声明（后台二次确认）；合成和真实不能混成一个数据集；合成数据集的评测永远 `passed=false` | `test_2_datasets_and_evaluation` |
| 评测不改模型 | 评测只写 `evaluations` 记录；模型能否生效仍由 Batch 1 的 `ml._eligible` 把关（清单哈希须人工加入 `MODEL_APPROVED_MANIFESTS`） | 评测前后 `ml.registry()` 完全一致 |

## 2. 模块

| 文件 | 作用 |
|---|---|
| `server/app/ingest.py` | 连接器（Mock / File / ReadOnlyHttp）、标准化 `to_standard`、校验 `validate`、入库 `run` |
| `server/app/privacy.py` | `mask`（复用 `vectors.mask_pii`，另加银行卡号、IP、@提及、本批次出现过的账号名）、`pseudonym`、`residual` 残留检测 |
| `server/app/sample_labels.py` | 导入样本的双人初标 + 独立仲裁，复用 `labels._state` 的状态判定，单独建表 |
| `server/app/datasets.py` | 生成版本、划分、冻结（SHA-256）、核对、导出 |
| `server/app/evaluation.py` | 评分器、指标、门槛、对照比较、生成模型清单的 dataset / evaluation 段 |
| `server/app/quality.py` | 质量报告 |
| `server/app/admin_v2.py` | 后台接口 |
| `server/tools/data_batch2.py` | 命令行 |
| `server/mockdata/forum_reports.jsonl` | 18 条编写的合成举报（含手机号、微信号、银行卡号、重复、账号类、缺字段），用于演示和测试 |

## 3. 标准举报格式（`report-std-1`）

连接器拿到的每条记录先统一成下面的字段（也接受评估样本的格式 B，自动转换）：

| 字段 | 必填 | 说明 |
|---|---|---|
| `external_id` | 是 | 论坛侧举报编号，入库只存假名 `r_xxxxxxxxxxxx` |
| `reported_at` | 是 | 举报时间，支持 `YYYY-MM-DD[ HH:MM[:SS]]`、ISO 格式 |
| `reporter` | 否 | 举报人账号 → 假名 |
| `accused` | 是 | 被举报账号 → 假名 |
| `target_type` | 是 | `post` / `comment` / `message`；`account`（整号举报）没有内容证据，拒收（与 Batch 1 标注规则一致） |
| `target_text` | 是 | 被举报内容，≤5000 字 |
| `context` | 否 | `[{author, time, text}]`，最多 30 条 |
| `edits` | 否 | 编辑前版本 |
| `reason` / `scene` | 否 | 场景名按 `ingest.SCENE_MAP` 映射为内部场景；未知场景拒收 |
| `source_label` | 否 | 平台原始处理结论。只存作参考，**不是标签**，标注员和仲裁员都看不到（避免锚定），只在质量报告里统计它和人工结论的一致率 |

刻意不入库的字段：举报人信用分、被举报人历史违规数（`past_violations`）等。它们是已知的标签泄露源（见 DECISIONS D10）。

真实论坛只读接口约定（论坛侧实现）：`GET {FORUM_API_BASE}/reports?cursor=&limit=` → `{"items": [标准格式记录], "next_cursor": "..."}`，`Authorization: Bearer {FORUM_READONLY_TOKEN}`。凭据只放 `.env`。

## 4. 入库状态

| 状态 | 含义 | 能否标注 |
|---|---|---|
| `valid` | 正常 | 能 |
| `duplicate` | 同一来源里被举报内容、上下文、编辑历史都相同（重复举报），`dup_of` 指向第一条 | 不能 |
| `quarantined` | 脱敏后复查仍命中个人信息模式 | 不能，需人工处理 |
| 拒收（`ingest_rejects`） | 校验失败，只记假名编号和原因，不存文本 | — |

被举报文本相同但上下文不同的记录不算重复（结论可能不同），质量报告单独统计「同文本」数量；数据集按文本分组划分，不会因此跨划分泄漏。

## 5. 标注工作流

与 Batch 1 案件标注同一套规则：两位不同标注员独立初标，一致即定稿；不一致进仲裁，只能由没参与初标的审核员仲裁，仲裁员能看到两份初标意见。同一人不能标两次；分歧后不再收初标。合成来源的样本只产生 `synthetic` 标签，真实来源产生 `human_labeled` 标签。样本标注单独存 `sample_labels` 表，不混进案件的 `labels` 表。

## 6. 数据集

- 只取有最终人工结论（一致或仲裁）的样本；「判断不了」不进数据集，只计数。
- `data_source=real` → `source=verified_real`；`synthetic` → `source=synthetic`。不允许混合。
- 划分（盐值固定为 `v2-batch2-split`，跨版本稳定）：
  1. 按举报时间取最后 20% 的时间点为切点；最早一条都晚于切点的文本组整体进 `oot`（时间外推测试集）；
  2. 其余文本组按标准化文本哈希分 `holdout`（20%）/ `train`；
  3. 这些组里晚于切点的条目标为 `excluded`，防止训练集看到「未来」。
- 冻结：对规范化 JSONL（含文本、标签、划分、时间、来源）计算 SHA-256。`verify` 随时重算；样本文本被改动时，评测和导出都会拒绝。
- 导出到 `server/data/datasets/<名>-v<版本>/`（`data.jsonl` + `manifest.json`）。内容已脱敏，但仍是业务数据，`data/` 已 gitignore，不要提交。

## 7. 评测

- 只评测冻结且哈希核对通过的数据集。在 `train` 上训练，`holdout` 上校准并选阈值（满足最低精确率），`oot` 上出最终数字。
- 评分器：`majority`（常数基线）、`content_lr`（纯 Python 内容模型，回滚基线）、`content_sk`（装了 requirements-ml.txt 才有）。
- 默认门槛（`evaluation.DEFAULT_GATES`）：oot ≥200 条、违规 ≥30 条、精确率 ≥0.9、召回率 ≥0.3、ECE ≤0.15；带对照时 oot AUC 不低于基线 0.02 以上。另外数据集必须是 `verified_real`。**全部满足才 `passed=true`**。
- 对照比较（`compare`）和带基线的评测都要求两次评测用的是同一个数据集哈希（不可变更约束 6）。
- `manifest_block(eval_id)` 生成模型 `meta.json` 需要的 `dataset` / `evaluation` 段（`temporal_holdout=true`、`passed`、数据集哈希），与 `ml._eligible` 的字段一致。即使 `passed=true`，模型仍是影子：上线要人工把清单哈希写进 `MODEL_APPROVED_MANIFESTS` 并切 active。

## 8. 质量报告

`GET /admin/api/data/quality?data_source=real&dataset_id=ID` 或 `tools.data_batch2 quality`：

- 入库：各状态数量、拒收原因分布；
- 重复：完全重复、同文本、近似重复对（SimHash 汉明距离 ≤3）、近似重复之间的人工结论冲突；
- 标注：一致率、Cohen's kappa（<0.6 报警）、待仲裁数、平台原始结论与人工结论的一致率；
- 分布：标签、场景、来源、月份；
- 字段泄漏：某字段取值覆盖 ≥5% 且 ≥10 条、≥95% 同一标签；
- 数据集：文本组跨划分、训练集晚于切点、近似重复横跨训练和测试、某划分只有一种标签、哈希不一致、合成数据集提示。

## 9. 后台与权限

后台新增「样本与数据集」页（有 `label.read` 的角色可见，页内按权限显示各块）。

| 接口（省略 `/admin/api`） | 方法 | 权限点 | 角色 |
|---|---|---|---|
| `data/ingest` | POST | `data.ingest` | 管理员、模型运营 |
| `data/batches` | GET | `data.read` | 管理员、模型运营、运维、审计员（只有统计，无文本） |
| `data/records` | GET | `data.records` | 管理员、模型运营 |
| `data/records/{rid}` | GET | `label.evidence` | 管理员；当前有资格标注或仲裁的标注员、审核员 |
| `data/label-queue` | GET | `label.read` | 管理员、标注员、审核员、模型运营；待仲裁队列只给仲裁员 |
| `data/records/{rid}/labels` | POST | `label.first` | 管理员、审核员、标注员 |
| `data/records/{rid}/arbitrate` | POST | `label.arbitrate` | 管理员、审核员 |
| `data/quality` | GET | `label.quality` | 管理员、审核员、模型运营 |
| `datasets`、`datasets/{did}` | GET | `dataset.read` | 管理员、模型运营、审计员 |
| `datasets`、`datasets/{did}/freeze`、`datasets/{did}/export` | POST | `dataset.manage` | 管理员、模型运营 |
| `evaluations` | GET | `eval.read` | 管理员、模型运营、审计员 |
| `evaluations` | POST | `eval.run` | 管理员、模型运营 |
| `evaluations/compare` | POST | `eval.read` | 管理员、模型运营、审计员 |

所有写操作写审计（`case_id=0`）；读取样本详情也写审计。Batch 1 的 GET 权限矩阵测试已扩展覆盖新增的 GET 路由。

## 10. 命令行

```powershell
cd server
$env:APP_ENV = "development"
.venv\Scripts\python -m tools.data_batch2 ingest-mock
.venv\Scripts\python -m tools.data_batch2 ingest-file data\imports\forum-export.jsonl --data-source real
.venv\Scripts\python -m tools.data_batch2 quality --data-source real
.venv\Scripts\python -m tools.data_batch2 dataset-create forum-2026q4 --data-source real
.venv\Scripts\python -m tools.data_batch2 dataset-freeze 1
.venv\Scripts\python -m tools.data_batch2 evaluate 1 --scorer content_lr
.venv\Scripts\python -m tools.data_batch2 evaluate 1 --scorer content_sk --baseline 1
.venv\Scripts\python -m tools.data_batch2 compare 1 2
```

全部离线运行，不调用大模型，不产生费用。

## 11. 验证记录（2026-12-05）

- 6 套测试全过：test_v1 129、test_rules_v02 60、test_pipeline 55、test_flow 全过、test_batch1_security 22、test_batch2_data 9。
- 本机后台走完一遍（隔离数据目录、测试口令）：导入模拟样本（有效 15 / 重复 1 / 拒收 2）→ 两个标注员账号各标 15 条 → 2 条分歧由管理员仲裁 → 生成并冻结合成数据集（15 条，train/holdout/oot = 9/3/3）→ content_lr 与 majority 对照评测（均未通过：合成数据、样本量不足）→ 质量报告（一致率 86.7%，kappa 0.732）。页面无报错。
- 用 Aris 的 1000 条评估样本（Work Buddy 生成，按 `synthetic` 导入，隔离数据目录，未提交）试跑导入和质量报告：1000 条全部通过校验，无完全重复；640 条与其他样本被举报文本相同而上下文不同，402 对近似重复。这和 V1.1 发现的「127 组重复文本」一致，说明按文本分组划分是必要的。这些样本没有人工双标，不能生成数据集；它们的 `label` 只作为 `source_label` 参考存在。

**以上全部是合成数据上的工程验证，不代表真实业务效果。**

## 12. 已知限制与下一步

- 账号名脱敏只能识别本批次出现过的账号（举报人、被举报人、上下文作者）和 @提及；正文里提到的其他账号名、真实姓名、地址等自由文本个人信息识别不了。真实接入前需要论坛侧提供被提及账号列表，或接入专门的中文 NER。
- 真实论坛只读接口还没有对接：需要论坛侧按第 3 节约定提供接口和只读凭据（涉及真实接口凭据，需 Aris 授权）。
- 现在没有任何真实标注数据，所以没有 `verified_real` 数据集，也没有任何评测能通过门槛。门槛数值是起始值，拿到第一批真实数据后应按场景复核。
- `content_sk` 在本批次只接入了评测，没有自动登记模型；登记新版本仍用 `tools/train_content.py`，并把 `manifest_block` 的结果写入其 `meta.json`（后续可合并成一个命令）。
- 后台页面仍是单文件原生 JS，无前端自动化测试（P2-5）。
