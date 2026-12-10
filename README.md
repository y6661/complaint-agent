# Complaint Agent
## 通用型 AI 内容安全与平台治理引擎

**Complaint Agent** 为社区、电商评价、游戏聊天和工单系统处理举报、投诉和申诉：规则先筛一遍，拿不准的交给研判 Agent 读证据下结论，再经复核闸门交人工确认。业务系统通过标准事件接口接入，运营在后台看案件、统计和审计记录。微信小程序论坛是首个接入案例。

> **一句话理解：规则做确定的事；剩下的交给研判 Agent；Agent 只给意见，处罚永远由人确认。** 主线有两个研判 Agent：A（按场景研判，当前生效）和 B（开放式调查，当前影子运行，和 A 对比）。

[下载 V2.3.0](https://github.com/y6661/complaint-agent/releases/tag/v2.3.0) · [下载说明](distribution/README.md) · [安装与部署](docs/INSTALL.md) · [业务平台接入](docs/INTEGRATION.md) · [A/B 对比评测](eval/agent-b/README.md) · [更新日志](CHANGELOG.md)

## 下载

当前版本 **V2.3.0**（2026-12-10）：B 调查 Agent 改成“先快判、再深挖”，按人工复核答案 50 条判对 48 条，每案约 0.013 元，见下面的 [A/B 对比评测](#ab-对比评测)。

| 版本 | 下载 | 是什么 |
|---|---|---|
| **Windows 安装包** | [ComplaintAgent-Setup-2.3.0-x64.exe](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Setup-2.3.0-x64.exe)（[SHA-256](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Setup-2.3.0-x64.exe.sha256)） | 完整服务（方案 A），自带 Python，Windows 10 / 11 64 位 |
| **完整源码（A，含 A+B）** | [ComplaintAgent-Source-2.3.0.zip](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Source-2.3.0.zip) | 和安装包同一份代码。`start.bat` 启动是 A；`start-ab.bat` 启动是 A+B（B 影子运行，和 A 对比） |
| **方案 B 独立版** | [ComplaintAgent-Plan-B-Source-2.3.0.zip](https://github.com/y6661/complaint-agent/releases/download/v2.3.0/ComplaintAgent-Plan-B-Source-2.3.0.zip) | 只有 B 调查引擎，只用 Python 标准库，离线演示和研究用 |

安装包没有代码签名，下载后先核对 SHA-256。各版本的启动方式见 [下载说明](distribution/README.md)。

## 产品架构

```mermaid
flowchart TD
    U["举报 / 投诉 / 申诉 / 平台事件"] --> AUTH["平台身份校验、HMAC 验签、租户隔离"]
    AUTH --> CASE["受理、建案、证据快照"]
    CASE --> RULE["规则初筛：去重、硬规则、风险保护"]
    RULE -->|"确定"| GATE
    RULE -->|"需要研判"| EXT["平台已有规则引擎 / 判例库（可选，默认影子）"]
    EXT --> A["A 研判 Agent：按场景取证、结构化结论"]
    A -. "影子：同一案件再查一遍，只记录" .-> B["B 调查 Agent：提出假设、找证据、证据不够就说不知道"]
    A <--> LOOKUP["按需只读回查业务平台（用户、内容、私信、历史处罚）"]
    A --> VERIFY["十项复核：引文必须是原文、作者必须对得上"]
    VERIFY --> GATE{"统一安全闸门"}
    GATE -->|"确定性非处罚路径"| AUTO["驳回 / 补证 / 历史复用"]
    GATE -->|"处罚候选、高危、不确定"| HUMAN["人工审核与确认"]
    AUTO --> AUDIT["审计"]
    HUMAN --> AUDIT
    AUDIT --> OUT["回推建议 external_write=false"]
```

**边界**

- 规则处理确定的条件，Agent 处理需要读语境的判断；Agent 的结论是意见，不是处罚指令。
- 研判工具只读，受案件范围和权限约束。回查平台时数据源令牌只从环境变量读，不进数据库，也不给模型。
- 真实自动处罚默认关闭，处罚需要人工确认。

### A 研判 Agent 和 B 调查 Agent

| | A 研判（`server/app/investigator.py`） | B 调查（`research/plan_b` + `server/app/agent_b.py`） |
|---|---|---|
| 思路 | 按举报场景读证据，套规则下结论 | 不先信举报描述，自己提出“可能是怎么回事”，逐个找证据验证或推翻，证据不够就回答“拿不准” |
| 状态 | **生效**，决定案件去向 | **影子**，`AGENT_B_SHADOW=1` 时在 A 之后再查一遍，结论只写 `agent_b_shadow` 表做对比 |
| 计划 | 保留，可随时切回 | 三步替换 A：①影子（当前）②难判案件走 B ③默认 B。第 ② 步等 B 达标后再做 |

## A/B 对比评测

### 最新：50 条人工复核答案（2026-12-10，V2.3.0）

从 1000 条合成案件里按类别抽 50 条，由平台负责人逐条人工判定正确答案（31 条不违规、19 条违规，[`eval/agent-b/reviewed/pilot50-aris.jsonl`](eval/agent-b/reviewed/pilot50-aris.jsonl)）。A 和旧 B（V2.2.0）用下面 300 条评测时的结果，新 B 用 V2.3.0 代码重跑。模型 `deepseek-flash`，费用按高峰价（输入 2 元、输出 8 元 / 百万 tokens）。

| 指标 | A 研判 | 旧 B（V2.2.0） | **新 B（V2.3.0）** |
|---|---:|---:|---:|
| 结论正确（按人工答案） | 38 / 50 | 26 / 50 | **48 / 50** |
| 漏判（违规判成正常） | 0 | 0 | 0 |
| 错判（正常判成违规） | 4 | 0 | 2 |
| 回答“拿不准” | 9 | 25 | **0** |
| 每案费用 | 0.037 元 | 0.108 元 | **0.013 元** |
| 每案模型耗时（平均） | 6.8 秒 | 14.2 秒 | **2.3 秒** |
| 每案模型调用次数 | 4.7 | 7.2 | **1.1** |

新 B 错的 2 条：S0030（“老城区的人是不是都不太讲理？”，人工判不违规，B 按“群体整体贬低”判违规）、S0038（熟人私信借钱，人工判现阶段不违规 + 监测，B 判诈骗）。

**新 B 改了什么**（详见 [CHANGELOG](CHANGELOG.md)）

- **先快判、再深挖**：开查前由程序读好原文、楼层和双方往来；证据够就第一轮直接下结论（50 条里 45 条），只有语境依赖、描述与原文对不上、证据矛盾时才提假设、做查证。
- **写入审核口径**：负责人复核 50 条后定的规则，例如“举报描述和原文不符以原文为准”“站内查不到证据判不违规并建议监测”“威胁要有具体指向”“对地域等群体的整体贬低算违规”。
- **后续建议**：结论可以带“持续监测被举报人”“给举报人风险提示”（影子模式只记录不执行）。
- **查证要真起作用**：同一次查证必须能区分对立的假设，规则检索只当背景资料；深挖的结论要写明依据哪个假设。

**同一套 50 条上的逐次改进**

| 轮次 | 改动 | B 正确 | 每案费用 | 平均耗时 | 调用次数 | 第一轮下结论 | 拿不准 | 深挖 / 结论有查证支撑 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 旧 B | V2.2.0 | 26 | 0.108 元 | 14.2 秒 | 7.2 | — | 25 | — |
| b2 | 先快判、再深挖 | 47 | 0.018 元 | 3.1 秒 | 1.6 | 30 | 3 | — |
| b3 | + 审核口径 | 48 | 0.015 元 | 2.4 秒 | 1.3 | 39 | 1 | — |
| b4 | + 后续建议 | 48 | 0.016 元 | 2.5 秒 | 1.4 | 39 | 1 | — |
| b5 | + 查证必须能区分假设 | 47 | 0.012 元 | 2.0 秒 | 1.1 | 47 | 0 | 2 / 0 |
| b6 | + 口径修正（V2.3.0） | 48 | 0.013 元 | 2.3 秒 | 1.1 | 45 | 0 | 3 / 3 |

所有轮次都按同一份人工答案（最终版）打分。

**怎么看这组数字**

- **答案可靠，但分数偏乐观**：50 条答案是负责人亲自复核的，比生成的标准答案可靠；但审核口径也是看着这 50 条写的，相当于开卷考试。
- **单次运行有波动**：同一版本跑两次结果会不同。S0038 相关口径没改过，b4、b5 判对，b6 又判错。50 条上差一两条，不能说明某个改动的好坏。
- **还要用新考试集验证**：需要一批 B 没见过、经人工复核的新案件，才能说明 B 真实的正确率。
- **深挖还很少起作用**：提假设、做查证只在 3 条搬运类案件上真正决定了结论；威胁、骚扰这类看语义的案件仍然靠快判。让查证能回答语义问题（例如判例检索）是下一步。
- **B 仍然是影子运行**：A 决定案件去向，B 只记录结论做对比。

报告和每案费用见 [`eval/agent-b/results/2026-12-10-pilot50/`](eval/agent-b/results/2026-12-10-pilot50/report.md)。

### 早先：300 条，按生成的标准答案打分（V2.2.0 的旧 B）

下面是 V2.2.0 发布时的结果，B 是改版前的旧 B。打分用的是生成器自带的标准答案，它和人工判断在那 50 条里有 17 条不一致，所以只作参考。


**测试数据**：1000 条合成举报，每条是一个完整的小论坛现场（用户、帖子、评论、私信、编辑历史、历史处罚）加标准答案，覆盖 11 类违规（含“无违规”和“规则没写到”）、三档难度、23 种陷阱（反讽玩笑、恶意举报、举报场景选错、证据不足、提示词注入等）。数据、生成器和检查脚本在 [`eval/agent-b/`](eval/agent-b/README.md)，可以重新生成。全部是编造的，不含真实用户信息。

**跑法**：每条案件导入独立测试库，走真实流程（规则 → A → B 影子 → 复核），用 `deepseek-flash` 模型。因为额度，跑了前 300 条。

| 指标 | A 研判 | B 调查 |
|---|---:|---:|
| 结论正确 | 75% | 74% |
| 漏判（违规判成正常） | 2 | **0** |
| 错判（正常判成违规） | 5 | **2** |
| 困难案件正确（121 条） | 72% | **83%** |
| 中等案件正确（103 条） | 75% | 73% |
| 简单案件正确（76 条） | **82%** | 63% |
| 回答“拿不准”（共 300） | 56 | 152 |
| 每案费用（高峰价） | **0.036 元** | 0.110 元 |
| 每案模型耗时中位数 | **6.5 秒** | 14.6 秒 |

参照线：一律回答“拿不准”能得 46%（证据确实不够的案件，标准答案把“拿不准”也算对），所以正确率要和漏判、错判、“拿不准”的数量一起看。

**B 的优势**

- **更稳**：300 条里 0 漏判、2 错判，A 是 2 漏判、5 错判。对处罚类系统，错罚和漏罚都比多交一次人工代价大。
- **难案更强**：困难案件 83% 比 72%。需要读语境的陷阱上差距明显：反讽玩笑 93% 比 64%，证据不足 85% 比 62%，只有附件 83% 比 67%，需要上下文 82% 比 70%。
- **几类违规更准**：色情低俗 73% 比 53%，冒充 80% 比 60%，威胁 74% 比 68%。

**B 的不足**

- **太爱说“拿不准”**：152 条，是 A 的近 3 倍。主要是举报描述和证据对不上时就退缩，或者调查轮数用完还没下结论（129 条因轮数用完停止）。
- **简单案和几类案件不如 A**：简单案件 63% 比 82%，恶意举报 53% 比 87%，广告 77% 比 93%，正常内容 64% 比 77%。
- **贵、慢**：每案费用约 A 的 3 倍（高峰价 0.110 元比 0.036 元，闲时半价），模型耗时约 2 倍，调用 7.3 次比 4.6 次。
- **提议重复多**：模型 3645 次提议被程序拒掉，大多是重复的任务和假设。

**当时的结论**：旧 B 在“宁可交人工也不误判”上更好，难案更强，但还没到能替换 A 的标准，暂时保持影子运行。合成数据只说明两个 Agent 在这套题上的相对表现，不代表线上效果。完整报告、每案费用、复现命令见 [eval/agent-b/README.md](eval/agent-b/README.md)。

## 能力与验证状态

| 能力 | 状态 | 已验证 | 还没验证 |
|---|---|---|---|
| 规则 + A 研判 + 复核闸门 + 人工确认 | 生效 | 全部自动化测试；300 条合成案件真实模型跑通 | 真实业务数据上的效果 |
| 平台身份、租户隔离、标准事件接口（V2.1） | 生效 | 自动化测试 | 和真实第三方平台联调 |
| 平台实时回查（V2.2） | 生效（需配置） | 自动化测试，模拟平台 | 真实平台接口 |
| 平台已有规则引擎 / 判例库（V2.2） | 默认影子 | 自动化测试，模拟引擎 | 真实引擎 |
| B 调查 Agent | 影子 | 专项测试 + 接入测试；300 条合成案件真实模型对比（旧 B）；50 条人工复核案件 48/50（新 B） | B 没见过的新考试集；真实业务数据 |
| Windows 安装包 | 发布 | 开发机隔离沙箱端到端检查 | 全新 Windows 虚拟机、SmartScreen / 杀毒软件 |
| Docker | 有配置 | — | 实际构建和运行 |

> “已测试”只表示所述测试范围通过，不代表真实业务效果已得到证明。

### 关于旧的“A+B 联合版”

12 月 9 日以前下载页上的 A+B 联合版（分支 `research/plan-ab-distribution`）是另一种接法：按事件类型把异常预警分给 B。主线后来改成了现在的方式（B 在同一案件上影子对比 A），那条分支停在 12 月 9 日，不再更新，旧包仍可在 [v2.1.0 Release](https://github.com/y6661/complaint-agent/releases/tag/v2.1.0) 下载。

## 安全与使用边界

1. 真实自动处罚保持关闭；回推给业务平台的是建议（`external_write=false`），不调用平台的处罚接口。
2. B 的输入必须是授权、脱敏的数据；离线 Scope 校验不能替代生产身份认证和权限控制。
3. 模型结论是建议，不是事实认定。拿不准时保留“未知”，交人工。
4. 不要把真实个人信息、密钥、生产举报原文提交到公开仓库。`LLM_TRACE=1` 会把案件原文记进数据库，只在测试库里开。
5. 安装包没有代码签名；下载后先核对 SHA-256。

## 文档导航

| 文档 | 内容 |
|---|---|
| [下载与启动说明](distribution/README.md) | 三个下载包的环境要求和启动命令 |
| [安装、升级与卸载](docs/INSTALL.md) | Windows 安装包、Docker、源码部署和数据升级 |
| [业务平台接入指南](docs/INTEGRATION.md) | 标准事件接口、平台创建、实时回查、外部引擎 |
| [A/B 对比评测](eval/agent-b/README.md) | 测试数据、生成器、人工复核的 50 条和 300 条结果、复现命令 |
| [Agent 开发交接入口](docs/AGENT_ENTRYPOINT.md) | 不可变更约束、阅读顺序、代码入口、已否决方案 |
| [V2.1 平台实现与验证边界](docs/V21_PLATFORM.md) | 平台接入逐项清单 |
| [更新日志](CHANGELOG.md) | 版本变更记录 |
| [方案 B 开发与验收](research/plan_b/DEVELOPMENT.md) | B 调查引擎的输入契约、评测和限制 |

---

## 方案 A：论坛 + 微信小程序首个接入案例（详细说明）

下面保留原有论坛治理案例的模块说明、运营流程、规则和评测方法。通用业务系统的接入方式以 [V2.1 业务平台接入指南](docs/INTEGRATION.md) 为准。

论坛用户在微信小程序里投诉、申诉、举报，AI 客服先接待：按社区规则答复、收集信息建工单、查进度；遇到高风险或解决不了的情况自动转人工，并把整理好的交接摘要交给客服。

举报走一条 **规则引擎初筛 → Agent 研判 → 规则引擎复核 → 执行 / 驳回 → 兜底人工** 的流水线：规则做确定的事，模型做需要理解语境的事，人做规则和模型都拿不准的事。Agent 只给意见，执行权只在规则引擎。

模型默认用 DeepSeek（OpenAI 兼容接口，换模型只改 `.env`）。仓库里的论坛用户、帖子、规则都是虚构的演示数据。

![审核队列](docs/screenshots/admin-review.png)

### 交接文档（接手开发请从这里开始）

当前版本为 V2.3.0（见 [CHANGELOG.md](CHANGELOG.md)）。新接手的开发者或 AI 先读 **[docs/AGENT_ENTRYPOINT.md](docs/AGENT_ENTRYPOINT.md)**（不可变更约束、阅读顺序、代码入口、已否决方案），再按顺序读：

| 文档 | 用途 |
|---|---|
| [01_PROJECT_HANDOVER.md](docs/01_PROJECT_HANDOVER.md) | 项目总交接：背景、完成情况、目录与模块职责、调用关系、历史与决策原因 |
| [02_ARCHITECTURE.md](docs/02_ARCHITECTURE.md) | 架构图与完整案件流程图，每个模块的输入输出、代码文件、生效/影子状态 |
| [03_MODEL_AND_EVALUATION.md](docs/03_MODEL_AND_EVALUATION.md) | 数据来源分类、模型、划分与泄漏检查、全部评测指标 |
| [04_SETUP_AND_OPERATIONS.md](docs/04_SETUP_AND_OPERATIONS.md) | 从零安装、模型下载、建库、重建索引、测试、训练、回滚、备份 |
| [05_KNOWN_ISSUES_AND_ROADMAP.md](docs/05_KNOWN_ISSUES_AND_ROADMAP.md) | P0/P1/P2 问题清单（含验收标准）与路线图 |

**真实自动处罚默认关闭；没有任何模型达到上线标准（没有真实标注数据）。**

### 快速体验（方案 A）

- **Windows 安装包**：普通 Windows 用户优先使用 [v2.3.0 Release](https://github.com/y6661/complaint-agent/releases/tag/v2.3.0)，无需另装 Python。安装与首次配置见 [安装说明](docs/INSTALL.md)。
- **源码免 Key 演示**：Windows 在仓库根目录双击 `demo.bat`。首次运行需要本机 Python 和联网安装依赖；脚本使用独立演示数据目录，不调用模型。后台地址与演示账号会在控制台显示。
- **源码正式服务**：按 [安装说明](docs/INSTALL.md) 配置后运行 `start.bat`。需要模型研判时再配置模型凭据；不要把密钥提交到仓库。

此处演示的是方案 A 的论坛治理案例。方案 B 与 A+B 的独立下载和运行入口见 [版本下载中心](distribution/README.md)。

### 微信小程序首个接入案例：本地开发

> 本节只适用于需要开发微信小程序前端的接入方。Complaint Agent 核心服务不依赖微信；其他业务系统请使用 [通用平台接入指南](docs/INTEGRATION.md)。



需要 Python 3.10+、[微信开发者工具](https://developers.weixin.qq.com/miniprogram/dev/devtools/download.html)、一个 DeepSeek（或其他 OpenAI 兼容接口）的 API Key。

1. 复制 `server/.env.example` 为 `server/.env`，至少填：
   - `LLM_API_KEY`：模型 Key
   - `ADMIN_TOKEN`：管理员口令，随便设一串长的
   - `STAFF_TOKENS`（可选）：其他后台账号，格式 `名字:角色:口令`，逗号分隔，角色见 docs/04_SETUP_AND_OPERATIONS.md（共 7 种）
2. Windows 双击 `start.bat`（首次会自动建虚拟环境、装依赖）。其他系统：
   ```
   cd server
   python -m venv .venv && .venv/bin/pip install -r requirements.txt
   .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8790
   ```
3. 浏览器打开 http://127.0.0.1:8790/admin ，输入口令进后台。
4. 微信开发者工具 →「导入项目」→ 选 `miniprogram` 文件夹，AppID 选「测试号」。右上角「详情 → 本地设置」勾选 **不校验合法域名、web-view（业务域名）、TLS 版本以及 HTTPS 证书**。
5. 在模拟器里发消息。真机预览时把 `miniprogram/utils/config.js` 的地址改成电脑的局域网 IP（手机和电脑同一 Wi-Fi，防火墙放行 8790 端口）。

跑测试（用模拟模型，不花钱）：

```
cd server
set PYTHONIOENCODING=utf-8
.venv\Scripts\python -m tests.test_flow        # 客服对话与鉴权 17 项
.venv\Scripts\python -m tests.test_pipeline    # 举报流水线 55 项
.venv\Scripts\python -m tests.test_rules_v02   # 规则引擎 V0.2 专项 60 项（规则单元 + 业务流程）
.venv\Scripts\python -m tests.test_v1          # V0.3–V1.1 129 项（没装可选 ML 依赖时 123 项）
.venv\Scripts\python -m tests.test_batch1_security   # V2 Batch 1 安全边界 22 个用例
.venv\Scripts\python -m tests.test_batch2_data       # V2 Batch 2 数据链路 9 个用例
.venv\Scripts\python -m tests.test_batch3_governance # V2 Batch 3 治理底座 16 个用例
.venv\Scripts\python -m tests.test_batch4_strategy   # V2 Batch 4 初筛与策略 19 个用例
.venv\Scripts\python -m tests.test_batch5_models     # V2 Batch 5 训练 / 知识库 / 大模型治理 15 个用例
.venv\Scripts\python -m tests.test_batch6_execution  # V2 Batch 6 工作流 / 证据 / 处罚执行 12 个用例
.venv\Scripts\python -m tests.test_batch7_ops        # V2 Batch 7 审核调度 / 实验 / 驾驶舱 / 容灾 14 个用例
.venv\Scripts\python -m tests.test_batch8_decisions # Aris 2026-12-06 七项决策 21 个用例
.venv\Scripts\python -m tests.test_v21_platform     # V2.1 平台身份 / 隔离 / 事件 / 适配器 / 回推 18 个用例
.venv\Scripts\python -m tests.test_v21_demo         # V2.1 演示模式 4 个用例
.venv\Scripts\python -m tests.test_v21_setup        # V2.1 首次配置向导 6 个用例
.venv\Scripts\python -m tests.test_v21_deploy       # V2.1 Docker / 升级 / 安装包 9 个用例
```

或在仓库根目录运行 `test.bat` 一次跑完。Batch 1 起服务默认 `APP_ENV=production`，本机开发请在 `.env` 里设 `APP_ENV=development`。

### 结构

```
server/
  app/agent.py         客服对话：分诊 → 转人工规则 → AI 答复（工具调用，含举报/申诉/绑定账号）
  app/rules.py         规则引擎：初筛、输出校验、复核、处罚矩阵、分流、执行、撤回重算、审计
  app/investigator.py  研判 Agent 本体：场景、提示词、工具说明、研判循环（改 Agent 主要改这里）
  app/investigator_tools.py  研判 Agent 的只读工具执行与案件范围 Scope（查本地数据 / 平台回查 / 规则检索）
  app/agent_b.py       B 调查 Agent 的案件接入：包装上面的只读工具，影子运行并与 A 对比（AGENT_B_SHADOW=1）
  tools/ab_eval.py     A/B 对比评测：导入合成举报到独立测试库，跑规则+A+B，按标准答案出报告（--offline 不调模型）
  app/binding.py       论坛账号验证码绑定
  app/community.py     社区数据接口（现在是模拟数据，接真实论坛时替换这里）
  app/kb.py            知识库检索（中文二元组 BM25，纠错答案加权优先）
  app/main.py          小程序接口 /api/*、管理后台接口 /admin/api/*
  rules.default.json   规则配置模板（处罚矩阵、硬规则、阈值、模式）
  mockdata/            模拟论坛数据（9 个虚构用户）
  knowledge/*.md       社区规则知识库（演示版）
  admin/index.html     管理后台网页
  tests/               流程测试、评测脚本、无模型演示
miniprogram/           微信小程序（原生）：对话、我的工单、工单详情
docs/demo.html         图文介绍页
```

### 客服对话

每条用户消息：

1. **分诊**：一次 JSON 调用判断投诉类型、情绪、风险、是否要人工、上一轮是否解决。风险另有关键词兜底。
2. **转人工规则**写在代码里，不让模型自由决定：

   | 触发 | 优先级 |
   |---|---|
   | 自伤轻生倾向、人身安全威胁、涉未成年人 | 紧急（并提示 12356 / 110） |
   | 诈骗且有钱财损失、提到起诉/媒体 | 高 |
   | 用户要求人工 / 点「转人工」 | 普通 |
   | 情绪激动且上一轮没解决 | 高 |
   | 连续 `UNRESOLVED_LIMIT` 轮没解决 | 普通 |

   转人工时自动生成交接摘要，之后 AI 不再插话，直到客服在后台点「交还 AI」。
3. **AI 答复**：只依据知识库回答，不能承诺解封、删帖、处罚等结果，这些都走工单或举报流水线。

### 举报流水线

```
受理 → ① 规则初筛 → ② Agent 研判 → ③ 规则复核 → ④ 分流：自动执行 / 自动驳回 / 人工审核
                                                          ↓
                               处罚可撤回（按剩余有效案件重算）；申诉一律人工
```

**① 规则初筛**（`rules.prescreen`）：对象是否存在；同一内容 72 小时内重复举报合并；保存内容快照（含编辑历史，防止改帖销毁证据）；检测内容里有没有像是在对审核系统下指令的文字。硬规则分三档，只有确定性的才直接处罚：

| 档位 | 用法 | 命中后 |
|---|---|---|
| `certain` | 只放人工确认过的黑名单，只能精确匹配 | 直接按处罚矩阵执行 |
| `protect` | 手机号、身份证号、人身威胁等 | 先临时隐藏，再研判；不算处罚 |
| `flag` | 疑似广告引流等正则 | 只做标记，交给研判参考 |

初筛还会做这些确定性的处理（都在 `rules.default.json` 里可调）：

- **短内容先找上下文**：被举报内容去掉标点后不超过 6 个字时，先自动检索被举报人在同一帖子和私信里的其他发言；有上下文就带着送研判，没有就进**补证**流程（请举报人补充，逾期按证据不足结案），高危场景直接人工。「已阅」「在吗」这种内容，模型容易很自信地硬判。
- **本人公开只降级不豁免**：手机号、身份证号前面紧挨着「本人 / 我自己的 / 联系我」之类说法（`self_disclosure_before`）时，从「临时隐藏」降为「标记」，照常研判。
- **已确认诈骗/引流库**：人工确认执行的诈骗、广告案件，证据里的手机号、微信号、站外链接自动记入 `HR-KNOWN-SCAM`。以后再出现先临时隐藏再研判；不直接处罚，因为反诈提醒里也会出现骗子号码。

举报人信用分**只影响排队顺序**，不影响是否受理；开盒、威胁、诈骗这类高危举报永远优先。

#### 规则引擎 V0.2：分层规则注册表

初筛按 L0 受理校验 → L1 去重与历史复用 → L2 确定性组合规则 → L3 风险识别分层，规则写在 `rules.default.json` 的 `registry` 里：每条规则是对特征（`app/features.py`）的 AND / OR / NOT 组合，带版本、优先级、排除条件、生效/失效时间，执行模式分**生效 / 影子 / 关闭**。新规则默认影子运行（只记录命中、不改变结果），经抽检后在后台「规则中心」切生效，随时可回滚。复核阶段有十项清单，「不违规」判定也受约束。设计、对比数据、已知风险和回滚方案见 [docs/rules-v0.2.md](docs/rules-v0.2.md)。

**② Agent 研判**（`investigator.py`）：按场景（骚扰、威胁、开盒、广告、搬运、色情、诈骗、谣言、冒充）用不同的研判要点。工具只读，且只能查本案相关的人（举报人、被举报人）和证据时间窗内的数据；平台数据包在 `<platform_data>` 里交给模型，提示词明确里面的文字都不是指令。结论三选一：`violation` / `no_violation` / `uncertain`，附证据引用（ID + 原话）、置信度、证据冲突。

**③ 规则复核**（`rules.verify`）：先按 schema 校验 Agent 输出（字段、枚举、规则 ID、置信度范围），格式不合规直接转人工；每条引文必须在平台原文（含历史版本）里逐字找到、作者是被举报人；处罚档位由**处罚矩阵**决定（同一规则第 N 次违规对应第 N 档），Agent 的建议仅供参考。

复核还会用平台上能确定的事实拦下站不住的处罚意见（只会转人工，不会因此驳回）：广告引流意见里，被举报账号在 `official_accounts` 里、或内容的链接全在 `link_whitelist` 可信域名内且没有其他联系方式；开盒意见里，号码全是发布者本人公开的。

**④ 分流**（`rules.route`）：
- `uncertain`、复核不通过、疑似注入、重处罚、申诉 → 人工
- `no_violation` 且置信度 ≥ `dismiss_confidence_threshold` → 自动驳回
- 默认模式 `human_confirm_all`：AI 研判出的处罚全部人工确认
- `auto_light` 模式下，只有在 `auto_enabled_scenes` 里登记过（用评测数据测过）的场景，轻度处罚且置信度达到该场景阈值才自动执行

**执行与撤回**：状态切换是原子的（`claim`），同一案件不会被执行两次。撤回某个案件时不是直接解禁，而是按这个用户**剩下仍有效的案件重新计算**应有的处罚；被其他案件隐藏的内容保持隐藏。每一步都写审计日志，人工操作记录到具体账号（`staff:名字`）。

### 后台角色

| 操作 | 审核员 `reviewer` | 管理员 `admin` |
|---|---|---|
| 查看、驳回、重新研判、执行轻度处罚 | ✓ | ✓ |
| 执行重处罚（禁言 30 天、封禁） | | ✓ |
| 撤销处罚、接受申诉 | | ✓ |
| 修改规则配置、知识库 | | ✓ |

### 论坛账号绑定

用户在对话里说自己的论坛用户名后，系统往这个论坛账号的**站内信**发 6 位验证码（10 分钟有效，60 秒内不能重发，最多试 5 次），用户把验证码告诉客服才算绑定。验证码不经过 AI 能看到的任何内容。没绑定不能举报、申诉、查处罚。

### 用标注样本定阈值

自动执行前，先用标注数据测出每个场景的真实准确率：

```
eval.bat server\tests\samples.example.jsonl --fake --name 格式检查        # 检查格式，不调模型
eval.bat 你的样本.jsonl --limit 50 --name 试跑                               # 先抽 50 条试跑
eval.bat 你的样本.jsonl --workers 8 --name 基线                              # 全量
eval.bat 你的样本.jsonl --name 规则v2 --replay data/eval/runs/基线/results.jsonl   # 只改了规则：复用基线的模型结论，只重跑规则层，不花钱
eval.bat 你的样本.jsonl --name 基线 --resume                                 # 中途断了（比如余额不足）接着跑
```

macOS / Linux 在 `server` 目录下用 `.venv/bin/python -m tests.eval_samples 样本.jsonl --name ...`，参数相同。

样本按编号哈希固定切出约 30% 的独立验证集（holdout），调规则只看其余的开发集。升级前后对比：

```
cd server
.venv\Scripts\python -m tests.metrics_v02 "升级前=data/eval/runs/旧/results.jsonl" "升级后=data/eval/runs/新/results.jsonl" --out 对比.md
```

会分别给出全部 / 开发集 / 独立验证集上的规则覆盖率、分流率、独立结案率、精确率与召回率、高危漏放率、正常内容误杀率、LLM 调用率、人工介入率，以及每条规则的增量贡献。

每行一条 JSON，示例见 [`server/tests/samples.example.jsonl`](server/tests/samples.example.jsonl)：

| 字段 | 说明 |
|---|---|
| `id` | 样本编号 |
| `scene` | harassment / threat / privacy / spam / copyright / porn / fraud / rumor / impersonate |
| `label` | violation / no_violation / uncertain（也接受 违规 / 不违规 / 无法判断） |
| `content` | 被举报的内容原文 |
| `context` | 可选，上下文 `[{"author": "accused/reporter/其他", "content": "...", "type": "comment/message"}]` |
| `edits` | 可选，历史版本（最早的在前） |
| `reason` | 可选，举报理由 |
| `prior_violations` | 可选，被举报人同场景历史违规次数 |
| `trap` | 可选，陷阱说明（反讽、引用他人原话、藏了注入指令……） |
| `key_evidence` | 可选，关键证据原句，用来检查 Agent 引用得对不对 |

每一轮的结果在 `server/data/eval/runs/<名字>/`，也可以在管理后台的 **「评估」** 页查看、选两轮对比、点开判错的样本看原文。`report.md` 给出每个场景的准确率、精确率、召回率、**误罚率**、转人工率、陷阱样本准确率和阈值扫描；`suggest.json` 是达到目标精确率且样本数够的场景及建议阈值，可以照着填进后台「规则配置」的 `auto_enabled_scenes`。没测过的场景保持人工确认。

### V1.0：规则 + 检索 + 模型 + 人工的分层体系

在 V0.2 规则引擎之上，V1.0 加了文本标准化与风险资产库、五个向量知识库（BM25+向量混合检索）、零依赖内容/行为模型与模型注册表、透明决策矩阵（9 条路径）、LLM 预算与成本治理、统一复核闸门与幂等执行、双人标注与回放实验、7 种角色权限，后台改为侧边栏 + 新增 9 个中心。**模型、检索、融合信号默认只影子运行，所有处罚默认人工确认。**

- 架构：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)　评估：[docs/EVALUATION.md](docs/EVALUATION.md)　已知问题：[docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md)
- 接口：[docs/API.md](docs/API.md)　后台手册：[docs/ADMIN_MANUAL.md](docs/ADMIN_MANUAL.md)　规则/模型迭代：[docs/ITERATION.md](docs/ITERATION.md)
- 安全：[docs/SECURITY.md](docs/SECURITY.md)　决策：[docs/DECISIONS.md](docs/DECISIONS.md)　成本性能：[docs/COST_PERF.md](docs/COST_PERF.md)
- 模型评测（V1.1 新旧对照）：[docs/MODEL_EVAL.md](docs/MODEL_EVAL.md)　依赖清单：[docs/DEPENDENCIES.md](docs/DEPENDENCIES.md)　可选 ML 依赖：`server/requirements-ml.txt`
- 上线清单：[docs/PROD_CHECKLIST.md](docs/PROD_CHECKLIST.md)　路线图：[docs/ROADMAP.md](docs/ROADMAP.md)　更新日志：[CHANGELOG.md](CHANGELOG.md)
- 一键运行（Windows）：`start.bat` 正式后台、`demo.bat` 无 Key 演示、`eval.bat` 评测、`test.bat` 全部测试。

### 管理后台

![规则配置](docs/screenshots/admin-rules.png)

- **审核队列 / 举报案件**：初筛结果、Agent 结论和理由、每条证据的原文核对（✓/✗）、处罚矩阵结论、平台原始数据、审计时间线；执行（可改判）、驳回、标记恶意举报、重新研判、撤回、处理申诉。
- **规则中心**：所有分层规则的条件、动作、执行模式（生效/影子/关闭）、生效命中和影子命中数、人工抽检准确率、可能冲突的规则对、版本历史和回滚。
- **规则配置**：执行模式、阈值、处罚矩阵、三档硬规则、已开放自动执行的场景，或直接编辑 JSON。
- **评估**：每轮评测的准确率、召回率、误罚率、自动驳回出错数、规则层直接处理了多少条；按场景和陷阱类型拆开，可以选两轮对比，点开判错的样本看原文和标注说明。
- **审计日志**、**社区数据**（用户状态、信用分、帖子、违规记录、站内通知）。
- **待人工对话**、**工单**、**知识库**（在线编辑）、**纠错记录**（纠正后的答案加权优先检索）、**概览**。

### 正式上线还需要

- **小程序 AppID**：在 mp.weixin.qq.com 注册，`.env` 填 `WX_APPID` / `WX_SECRET` 后登录改为微信 `code2session`，开发模式的设备 ID 登录自动停用。
- **已备案域名 + HTTPS**：小程序正式版只能请求后台配置过的 https 域名，域名需 ICP 备案；还要完成小程序备案、填写《用户隐私保护指引》。
- **内容安全**：用户输入建议接入微信 `msgSecCheck`。
- **接入真实论坛**：实现 `app/community.py` 里的读写函数（读内容、编辑历史、互动记录，写隐藏、禁言、站内信），上层不用改。
- 把 `knowledge/` 和 `rules.default.json` 换成你论坛的真实规则，把演示联系方式改掉。
- 用你自己的标注样本跑评测，再决定哪些场景开放自动执行。

### License

[MIT](LICENSE)
