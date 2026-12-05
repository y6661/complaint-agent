# 04 安装、运行与运维

> 目标：一个没有任何上下文的接手者，从一台空机器开始，完成依赖安装、模型下载、数据库初始化、向量索引重建和测试。
> 第 12 节记录的是 **V1.1（`b44ad5e`）交接时**的历史环境重建结果，不代表 V2.0 Batch 5 当前主线已在全新机器重新验证。当前 `main` 的根目录 `test.bat` 已扩展为 9 套测试；新接手者必须按本节重新安装并跑完整测试。
> 命令以 Windows（PowerShell / cmd）为主；macOS / Linux 把 `.venv\Scripts\python` 换成 `.venv/bin/python`。
> **文档里不含任何真实凭据**；`.env` 由使用者自己填写，永远不进 Git。

## 1. 环境要求

| 项 | 要求 |
|---|---|
| Python | 3.12（开发与验证用 3.12.9 64 位）；3.10+ 理论可用但未验证 |
| 系统 | 开发验证在 Windows 11；代码无平台相关部分，未在 Linux/macOS 验证 |
| 磁盘 | 只跑服务约 100 MB；装可选 ML 依赖 + 句向量模型约 1.2 GB |
| 内存 | 只跑服务 < 200 MB；启用句向量后进程约 700 MB |
| 网络 | 安装依赖、下载模型时需要；运行时只有调用 LLM 需要外网 |
| 其他 | 微信开发者工具（只在调试小程序时需要）；LLM API Key（只在真实研判/客服对话时需要，测试和演示不需要） |

## 2. 获取代码并检查状态

```
git clone https://github.com/y6661/complaint-agent.git
cd complaint-agent
git log --oneline -5
git status
```

## 3. 安装依赖

### 3.1 必需依赖（够跑服务、测试、演示）

```
cd server
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

`requirements.txt`：fastapi、uvicorn[standard]、openai、python-dotenv、httpx（未锁版本）。

### 3.2 可选 ML 依赖（sklearn / LightGBM / 句向量）

顺序重要：先装 CPU 版 torch，再装其余，否则 pip 可能拉 CUDA 版（几个 GB）。

```
.venv\Scripts\python -m pip install torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu
.venv\Scripts\python -m pip install -r requirements-ml.txt
```

### 3.3 完整锁定（复现开发机的全部版本）

`server/requirements-lock.txt` 是开发机 venv 的 `pip freeze`（64 个包，含可选 ML 后端，torch 单独装）：

```
.venv\Scripts\python -m pip install torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu
.venv\Scripts\python -m pip install -r requirements-lock.txt
```

> 注意：requirements 文件必须保持纯 ASCII。中文 Windows 上 pip 用 GBK 读这些文件，文件里有中文会直接 `UnicodeDecodeError`（交接前的从零安装正是因此失败，已修复）。

检查后端是否可用：

```
.venv\Scripts\python -c "from app import ml; print(ml.backends())"
```

## 4. 下载句向量模型（可选）

```
cd server
.venv\Scripts\python -c "from huggingface_hub import snapshot_download; snapshot_download('BAAI/bge-small-zh-v1.5', local_dir='data/models/embedder/bge-small-zh-v1.5')"
```

- 下载目录约 184 MB（含两种格式的权重各 92 MB），放在 `server/data/models/embedder/bge-small-zh-v1.5/`（`data/` 不进 Git）。
- `huggingface_hub` 随 sentence-transformers 安装。国内网络慢时可设 `HF_ENDPOINT` 指向镜像（自行确认镜像可信）。
- 许可以 Hugging Face 模型页为准，商用前确认。

## 5. 配置（`.env`）

```
copy server\.env.example server\.env
```

然后编辑 `server/.env`。完整变量表：

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://api.deepseek.com` | OpenAI 兼容接口地址 |
| `LLM_API_KEY`（或 `DEEPSEEK_API_KEY`） | 空 | 模型 Key。**空 = 研判无法进行，案件全部转人工**；客服对话报错。测试和演示不需要 |
| `LLM_MODEL` | `deepseek-flash` | 模型名 |
| `LLM_THINKING` | `disabled` | 思考模式开关（透传） |
| `LLM_FALLBACK_MODEL` | 空 | 主模型重试用尽后的降级模型 |
| `LLM_DAILY_TOKENS_CHAT` / `LLM_DAILY_TOKENS_INVESTIGATE` | 0（不限） | 分用途日 token 预算，超额抛 `BudgetExceeded` 转人工 |
| `LLM_TIMEOUT` | 60 | 秒 |
| `LLM_RETRIES` | 2 | 只重试超时/连接/限流/5xx |
| `LLM_PRICE_IN` / `LLM_PRICE_OUT` | 空 | 每百万 token 价格，只用于成本估算 |
| `HOST` / `PORT` | `0.0.0.0` / `8790` | 注意 `start.bat` 里写死了 8790 |
| `ADMIN_TOKEN` | 空 | 管理员口令，**必填**，否则后台进不去 |
| `STAFF_TOKENS` | 空 | 其他后台账号：`名字:角色:口令`，逗号分隔；角色 admin、reviewer、labeler、rule_manager、model_manager、ops、auditor |
| `WX_APPID` / `WX_SECRET` | 空 | 生产必须两项都填；设备登录需显式 APP_ENV=development 且两项都空 |
| `COMMUNITY_NAME` / `SERVICE_CONTACT` | 示例值 | 提示词和客服回复里用 |
| `HISTORY_LIMIT` / `MAX_STEPS` / `UNRESOLVED_LIMIT` | 20 / 6 / 2 | 客服对话参数 |
| `FAQ_MIN_SCORE` | 12 | 客服纠错快速通道命中阈值 |
| `EMBEDDER` | `hash` | `st:models/embedder/bge-small-zh-v1.5` 启用句向量（相对路径按 `server/data` 解析）；加载失败自动退回哈希向量 |
| `APP_ENV` | production | 生产校验微信配置与后台口令；本机隔离环境显式设 development |
| `MODEL_APPROVED_MANIFESTS` | 空 | 批准的真实时间外评测制品清单 SHA-256；留空只允许候选信号 |
| `DATA_DIR` | `server/data` | 数据目录（数据库、模型、评测、备份都在这） |
| `BACKUP_KEEP` | 14 | 备份保留份数 |

业务配置（处罚、规则、授权开关等）不在 `.env`，在 `rules.default.json` / `data/rules.json`，见第 11 节。

## 6. 数据库初始化

不需要单独的迁移工具：**导入 `app.main` 时所有表自动创建**（全部 `CREATE TABLE IF NOT EXISTS` + 只加列），`community.init()` 在论坛表为空时导入 `mockdata/community.json`，首次启动生成 `data/secret.key`（用户 token 签名密钥）。

```
cd server
.venv\Scripts\python -c "import app.main"
```

导入社区规范到「政策」向量知识库（建库后做一次；按「文件#章节」upsert，重复执行只更新不重复）：

```
.venv\Scripts\python -c "from app import main, vectors, config; print(vectors.ingest_policy(config.KNOWLEDGE_DIR))"
```

也可以在后台「向量知识库」页面点「重建政策库」（`POST /admin/api/vectors-policy-reload`）。

要从头开始：停服务，删除（或移走）`server/data/complaint.db` 和 `server/data/rules.json`，再执行上面两步。**删除前先备份。**

## 7. 向量索引重建

切换向量化器（例如启用 `EMBEDDER`）后，库里已有条目的向量是旧向量化器算的，必须重建：

```
set EMBEDDER=st:models/embedder/bge-small-zh-v1.5
.venv\Scripts\python -c "from app import main, vectors; print(vectors.reindex())"
```

或服务运行中在后台「向量知识库」页点「换向量化器后重建索引」（`POST /admin/api/vectors-reindex`，需 kb.edit 权限）。只重算 `embedder` 名与当前向量化器不同的条目。PowerShell 设环境变量用 `$env:EMBEDDER="st:models/embedder/bge-small-zh-v1.5"`；长期使用写进 `.env`。

## 8. 启动

| 方式 | 命令 | 地址 |
|---|---|---|
| 正式服务 | `start.bat`，或 `cd server` 后 `.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8790` | 后台 http://127.0.0.1:8790/admin ，健康检查 `/health` |
| 无 Key 演示 | `demo.bat`，或 `cd server` 后 `.venv\Scripts\python -m tests.demo_server` | http://127.0.0.1:8791/admin ，口令 `demo-admin` / `demo-reviewer`（仅演示服务器有，数据在临时目录，关掉即失） |
| 小程序 | 微信开发者工具导入 `miniprogram/`，测试号；本地调试勾选「不校验合法域名」；真机把 `miniprogram/utils/config.js` 改成电脑局域网 IP | — |

后台访问：生产通过同源 HTTPS 打开 `/admin`，使用独立口令换取 1 小时会话（Batch 1）。隔离开发环境（`APP_ENV=development`）兼容 `X-Admin-Token` 请求头。看板第一行应显示「自动处罚授权：未授权（所有处罚人工确认） · 模式：human_confirm_all」。

## 9. 测试

```
test.bat
```

等价于（server 目录，Windows 必须设 `PYTHONIOENCODING=utf-8`，否则 GBK 控制台打印 ✓ 会报错）：

```
set PYTHONIOENCODING=utf-8
.venv\Scripts\python -m tests.test_v1
.venv\Scripts\python -m tests.test_rules_v02
.venv\Scripts\python -m tests.test_pipeline
.venv\Scripts\python -m tests.test_flow
.venv\Scripts\python -m tests.test_batch1_security   # V2.0 Batch 1
.venv\Scripts\python -m tests.test_batch2_data       # V2.0 Batch 2
.venv\Scripts\python -m tests.test_batch3_governance # V2.0 Batch 3
.venv\Scripts\python -m tests.test_batch4_strategy   # V2.0 Batch 4
.venv\Scripts\python -m tests.test_batch5_models     # V2.0 Batch 5
```

| 套件 | 内容 | 检查数 |
|---|---|---:|
| test_v1 | V0.3–V1.1 新功能、6 项审查修复、可选后端 | 129（装了 sklearn+LightGBM）/ 123（没装，6 项可选后端检查自动跳过） |
| test_rules_v02 | 规则引擎单元 + 业务流程 | `main` 当前文档基线为 59（早期交接记录为 60；以本机运行输出为准） |
| test_pipeline | 举报流水线端到端（模拟 LLM） | 55 |
| test_flow | 客服对话、鉴权 | 17 |
| test_batch1_security | Batch 1：会话、对象授权、GET 权限矩阵、闸门、执行补偿、模型资格、标注资格 | 22 个用例 |
| test_batch2_data | Batch 2：只读接入、脱敏、去重、样本标注、数据集划分与冻结、评测门槛、质量报告、接口权限 | 9 个用例 |
| test_batch3_governance | Batch 3：生命周期、审批 / 灰度 / 回滚、临时授权、二次验证、接口注册、风险事件 | 16 个用例 |
| test_batch4_strategy | Batch 4：多标签初筛、衍生特征、规则生命周期、风险资产校验与分级生效 | 19 个用例 |
| test_batch5_models | Batch 5：训练任务、模型生命周期、知识库治理、LLM 模型 / Prompt / 分级调度 | 15 个用例 |

9 套测试均使用模拟 LLM、测试夹具和临时数据目录，**不花 LLM 费用、不读写真实业务数据**。它们验证工程行为，不代表真实论坛效果或模型准确率。修改主决策流程（`rules.process/prescreen/verify/route`、`review.gate`、`decision.py`）后，必须运行完整 `test.bat`，并做一次回放对照（第 10.3 节）。

其他检查工具：

```
.venv\Scripts\python -m tests.bench                                   # 性能基准（无模型）
.venv\Scripts\python -m tests.data_quality data/samples/samples.jsonl  # 数据质量与泄漏
.venv\Scripts\python -m tests.eval_retrieval data/samples/samples.jsonl
```

（需要合成样本 `data/samples/samples.jsonl`，它不在 Git 里，向 Aris 索取；格式见 `tests/samples.example.jsonl`。）

## 10. 模型训练与评测

### 10.1 内容模型

```
.venv\Scripts\python -m tools.train_content data/samples/samples.jsonl --backend py      # 纯 Python 基线
.venv\Scripts\python -m tools.train_content data/samples/samples.jsonl --backend sk      # sklearn
.venv\Scripts\python -m tools.train_content data/samples/samples.jsonl --backend sk-emb  # 需 EMBEDDER 已设置
```

加 `--no-register` 只出报告不登记；`--out 报告.md` 存报告。登记的版本一律是 shadow；合成数据训练的会标 `synthetic_only`。

### 10.2 新旧对照（新增或替换模型前必须跑）

```
.venv\Scripts\python -m tools.compare_content data/samples/samples.jsonl --out data/eval/content_compare.md
```

同数据、同划分，每个后端独立子进程，输出各场景指标、误杀/漏放、p50/p95、吞吐、峰值内存、模型大小。

### 10.3 规则层回放（免费）与 LLM 评测（付费）

```
eval.bat data\samples\samples.jsonl --name 新名字 --replay data\eval\runs\20261204-llm-baseline\results.jsonl
.venv\Scripts\python -m tests.metrics_v1 --samples data/samples/samples.jsonl 基线=data/eval/runs/20261204-llm-baseline/results.jsonl 新版=data/eval/runs/新名字/results.jsonl --out data/eval/对比.md
```

`--replay` 复用历史 LLM 结论，只重跑规则层，不调用模型。**不带 `--replay` 的评测会真实调用 LLM、产生费用（曾一次耗光账户余额），必须先得到 Aris 同意。** 中断可 `--resume` 续跑。`data/eval/runs/*/report.md` 含样本原文，只留本机，不得提交或公开。

### 10.4 行为 / 恶意举报模型

```
.venv\Scripts\python -m tools.train_tabular --model behavior --source db
.venv\Scripts\python -m tools.train_tabular --model report   --source db
.venv\Scripts\python -m tools.train_tabular --model behavior --source synthetic-demo --no-register   # 只验证流程
```

`--source db` 当前会因「人工定案真实案件 0 条（需 ≥ 200）」直接停止，这是预期行为。

### 10.5 替换与回滚模型

- 后台「模型中心」改状态（shadow / active / retired，需 model.manage）。合成数据版本切 active 会被拒绝。
- 接口：`POST /admin/api/models/<name>/status`、`POST /admin/api/models/<name>/rollback`（回到上一个曾经 active 的版本）。
- 纯 Python 版本作为基线永远保留；可选依赖缺失时，sklearn/LightGBM 版本加载失败只记在 `ml_status`，不影响主流程，此时应把 active 切回纯 Python 版。
- 句向量回滚：删掉 `.env` 的 `EMBEDDER`，重启，重建索引（第 7 节）。

## 11. 业务配置与安全开关

- 默认配置 `server/rules.default.json`；后台保存后写 `server/data/rules.json` 并优先读取。`PUT /admin/api/rules` 只有 admin 能调，写审计。
- 关键开关（**改动任何一项前必须得到 Aris 明确授权**）：

| 键 | 当前 | 作用 |
|---|---|---|
| `mode` | `human_confirm_all` | 改 `auto_light` 才可能自动执行轻处罚 |
| `auto_punish_authorized` | `false` | 独立授权锁，闸门检查 `is True` |
| `auto_enabled_scenes` | `{}` | 开放自动执行的场景及置信度阈值 |
| `auto_actions_paused` | `false` | 全局急停，true 时停止所有自动处罚和自动驳回 |
| `auto_daily_cap_per_user` | 3 | 每人 24h 自动处罚上限 |
| `fusion.shadow_signals` | `true` | false 时融合路径 M08–M11 才可能生效 |
| `injection_force_human` | `always` | 疑似注入一律转人工 |
| `dismiss_confidence_threshold` | 0.9 | 自动驳回的最低置信度 |

- 急停：后台「运维」页，或 `POST /admin/api/ops/pause`。
- 规则回滚：规则中心「版本」→ 回滚（`POST /admin/api/registry/<rule_id>/rollback`）；改模式 `POST /admin/api/registry/<rule_id>/mode`。
- 风险资产回滚：资产历史 → 回滚（`POST /admin/api/assets/<id>/rollback`）。
- 整体配置回到默认：停服务，备份后移走 `data/rules.json`。
- 代码回滚：每个版本都是 `main` 上的一次合并（V1.0 `3b7813d`、V1.1 `b44ad5e`；V2.0 Batch 1–5 分别为 `a94ad5e`、`24df0ee`、`3d5d2fc`、`fbe1687`、`0d281db`）。在新分支上针对目标合并提交执行 `git revert -m 1 <合并提交>`，跑完整 9 套测试并检查数据库兼容性后再合并；不要 `reset --hard` 或强推 `main`。数据库新增表 / 字段不代表所有旧代码都可无条件兼容，回滚前先备份并核对迁移。
- 可选依赖回滚：卸载或不装 `requirements-ml.txt` 即可，系统自动退回纯 Python 模型和哈希向量；注册表里 active 的若是 sklearn/LightGBM 版，先切回纯 Python 版。

## 12. V1.1 交接时从零验证记录（2026-12-05；历史基线，不代表 V2.0 当前主线验证）

| 步骤 | 结果 |
|---|---|
| GitHub 全新克隆（`b44ad5e`）+ 新 venv + `pip install -r requirements.txt` | 成功 |
| V1.1 历史基线：四套测试（无 ML 依赖） | test_v1 123、test_rules_v02 59、test_pipeline 55、test_flow 全过；不代表 V2.0 当前主线 |
| 安装 CPU torch | 成功 |
| `pip install -r requirements-ml.txt` | **失败**：文件里有中文注释，中文 Windows 上 pip 按 GBK 读取报 `UnicodeDecodeError`。已改为纯 ASCII（本次交接提交） |
| 修复后 `pip install -r requirements-ml.txt`、`pip install -r requirements-lock.txt` | 成功 |
| 下载 bge-small-zh-v1.5（`snapshot_download`，13 个文件，约 80 秒） | 成功，目录约 184 MB（同时含 `model.safetensors` 和 `pytorch_model.bin` 两份 92 MB 权重） |
| `ml.backends()` | sklearn 1.9.1、lightgbm 4.7.0、sentence_transformers 6.3.0、torch 2.15.0+cpu |
| test_v1（装了 ML 依赖） | 129 项全过 |
| `import app.main` 建库 | 28 张表 |
| 哈希向量下 `ingest_policy` | 31 段入政策库 |
| 设 `EMBEDDER` 后 `vectors.reindex()` | 31 条全部重算为 `st:bge-small-zh-v1.5`；混合检索正常返回 |

未在全新环境验证的：真实 LLM 调用（需要 Key 和费用）、微信小程序真机、Linux/macOS。

## 13. 日志与可观测

- **应用日志只写标准输出**（`logging.basicConfig`，INFO 级），没有日志文件。需要落盘请在启动命令后重定向，或交给进程管理器。
- 持久化的运行记录都在数据库里：

| 表 | 内容 | 后台入口 |
|---|---|---|
| `audit` | 案件每一步、配置/规则/资产/模型变更、操作人 | 审计日志 |
| `rule_hits` | 每条规则命中（含影子） | 规则中心 |
| `routing_log` | 融合矩阵实际/影子路径、信号、版本 | `/admin/api/routing/<cid>` |
| `ml_inferences` | 每次模型推理分数与解释 | 模型中心 |
| `llm_calls` | 每次 LLM 调用的用途、token、耗时、成败、重试 | LLM 中心 |
| `executions` | 执行步骤、补偿 | 案件详情 |

- 评测日志：`data/eval/*.log`、`data/eval/runs/<名字>/`。

## 14. 备份与恢复

- 备份：后台「运维 → 备份」，或 `POST /admin/api/ops/backup`，或 `.venv\Scripts\python -m app.backup`。用 SQLite 在线备份 API 写到 `data/backups/complaint-时间.db`，保留最近 `BACKUP_KEEP` 份。**未加密。**
- 备份只含数据库。`data/rules.json`、`data/secret.key`、`data/models/`、`data/samples/`、`data/eval/` 需要另外拷贝；最稳妥的是停服务后整体复制 `server/data/`。
- 恢复：停服务 → 把当前 `data/complaint.db` 改名留存 → 复制备份文件为 `data/complaint.db` → 启动 → 跑 `/health` 和后台看板确认。
- 定时：没有内置调度器，上线需外部定时调用备份（每天）和 `POST /admin/api/sweep`（每 5 分钟）。

## 15. 常见报错

| 现象 | 原因 | 处理 |
|---|---|---|
| 测试或脚本打印时报 `UnicodeEncodeError: 'gbk'` | Windows 控制台编码 | `set PYTHONIOENCODING=utf-8`（`test.bat` 已设） |
| `pip install -r requirements-*.txt` 报 `UnicodeDecodeError ... gbk` | requirements 文件含非 ASCII 字符 | 保持这些文件纯 ASCII |
| pip 装了几个 GB 的 torch | 没先从 CPU 源装 torch | 先执行 3.2 的第一条 |
| 启动日志 `[vectors] 句向量模型加载失败，退回哈希向量` | 没装可选依赖 / 模型目录不存在 / 路径写错 | 检查第 3.2、4 节；路径相对 `server/data` |
| 案件全部进人工，`route_reason` 含「还没配置 LLM_API_KEY」 | 没填 Key | 填 `.env`；或这是预期（测试环境） |
| 案件进人工，原因「今日…预算已用完」 | 日预算 | 调整 `LLM_DAILY_TOKENS_*` |
| 后台空白页 | 浏览器缓存旧 JS / JS 报错 | 强制刷新；看浏览器控制台 |
| 后台 401 | 口令不对或 `.env` 没设 `ADMIN_TOKEN` | 检查 `.env`，重启 |
| `No module named tests.xxx` | 不在 `server` 目录运行 | 先 `cd server` |
| `train_tabular --source db` 提示样本不足 | 没有人工定案的真实案件 | 预期行为，不要改阈值绕过 |
| 模型切 active 报「只用合成数据训练的模型不能上线」 | 设计如此 | 用真实数据重训 |
| 端口占用 | 8790/8791 被占 | 改端口或结束旧进程 |
