# Complaint Agent
## 通用型 AI 内容安全与平台治理引擎

**Complaint Agent** 面向社区、电商评价、游戏聊天、工单系统等业务场景，提供规则治理、证据研判、自适应风险调查和人工审核协作能力。微信小程序论坛是第一个接入案例，核心服务通过标准事件接口与业务平台解耦。

> **一句话理解：Plan A 处理已知规则下的治理事件；Plan B 调查规则尚未描述清楚的异常；A+B 在同一事件入口中按授权和事件类型协同。**

[版本下载中心](distribution/README.md) · [Windows 安装包 v2.1.0](https://github.com/y6661/complaint-agent/releases/tag/v2.1.0) · [安装与部署](docs/INSTALL.md) · [业务平台接入](docs/INTEGRATION.md) · [V2.1 实现与验证边界](docs/V21_PLATFORM.md) · [更新日志](CHANGELOG.md)

## 先选版本

| 版本 | 解决的问题 | 获取方式 | 适合谁 |
|---|---|---|---|
| **Plan A｜治理引擎** | 投诉、举报、申诉、规则初筛、证据研判、复核与后台管理 | [Windows 安装包](https://github.com/y6661/complaint-agent/releases/tag/v2.1.0) · [A 源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/6a85f36d23cc7e755892aabdc8762b756ced4157) | 想部署完整治理服务的团队 |
| **Plan B｜自适应调查引擎** | 对授权、脱敏数据做开放观察、动态假设、反证、问题重构和证据回放 | [B 独立版 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/distribution/plan-b) | 想单独研究或运行风险调查能力的开发者 |
| **Plan A+B｜联合版** | 在统一事件入口中分流 A 与 B，并复用租户权限、模型治理和人工审核交接 | [A+B 联合版 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/research/plan-ab-distribution) | 想体验或集成完整联合链路的团队 |

下载包、启动脚本、环境要求及版本对应关系见 [独立下载说明](distribution/README.md)。当前只有 Plan A 发布了 Windows 安装包；Plan B 和 A+B 提供源码 ZIP，不应将它们误认为已有独立安装程序。

## 产品架构

### Plan A｜确定性治理与受限研判

Plan A 面向已有明确业务规则和处置规范的场景。规则引擎负责确定性筛查、去重、分流和安全兜底；Agent 在授权范围内读取证据并给出结构化研判意见；规则复核与人工审核负责把关。

\`\`\`mermaid
flowchart TD
    U["投诉 / 举报 / 申诉 / 平台事件"] --> AUTH["平台身份校验、HMAC 验签与租户隔离"]
    AUTH --> CASE["受理、案件创建与证据快照"]
    CASE --> RULE["规则初筛、去重、风险保护"]
    RULE --> JUDGE["受限只读取证与 LLM 研判"]
    JUDGE --> VERIFY["结论校验、证据核验与复核清单"]
    VERIFY --> GATE{"统一安全闸门"}
    GATE -->|"确定性非处罚路径"| RULEOUT["规则处理 / 历史复用 / 补证"]
    GATE -->|"处罚候选、高危或不确定"| HUMAN["人工审核与确认"]
    RULEOUT --> AUDIT["审计、状态记录"]
    HUMAN --> AUDIT
    AUDIT --> OUTBOX["回推建议 external_write=false"]
\`\`\`

**核心边界**
- 规则与模型分工：规则处理确定性条件，LLM 处理需要语境理解的研判。
- 研判工具受案件范围和权限约束，模型意见不是处罚指令。
- 真实自动处罚默认关闭；处罚需要人工确认。
- V2.1 的标准事件接口、租户隔离和回推 Outbox 见 [V2.1 平台说明](docs/V21_PLATFORM.md)。

### Plan B｜开放观察与自适应调查

Plan B 面向“已经发现异常，但还不知道异常由什么机制造成”的调查任务。它不把输入的举报理由或初始假设直接当成事实，而是从已授权、已脱敏的快照和字段目录出发，独立寻找线索，持续提出可检验假设，调用获准的观察工具，并根据反证或未解释现象修订调查问题。

\`\`\`mermaid
flowchart TD
    INPUT["已授权、脱敏快照 + Scope"] --> CHECK["核对来源、分母、时间窗与字段权限"]
    CHECK --> OBS["独立观察：分布、实体分组与交互线索"]
    OBS --> HYP["动态假设与候选预测"]
    HYP --> PLAN["调查调度：区分假设、覆盖缺口与预算"]
    PLAN --> TOOLS["调用白名单观察工具（只读）"]
    TOOLS --> EVIDENCE["证据账本：支持、反证、冲突或不足"]
    EVIDENCE --> NEXT{"是否仍有值得验证的现象？"}
    NEXT -->|"继续"| PLAN
    NEXT -->|"证据要求改变问题"| REFRAME["问题重构，保留父子版本与历史证据"]
    REFRAME --> OBS
    NEXT -->|"预算耗尽 / 搜索空间耗尽"| REPORT["证据报告 + UNKNOWN / PARTIAL"]
    REPORT --> HUMAN["人工复核；不自动处罚"]
\`\`\`

**核心边界**
- 独立观察不依赖用户预先给出的假设；模型提出的调查动作仍须经过程序校验和授权目录约束。
- 反证、证据冲突、样本不足和未解释现象会被分别记录；证据不足时允许输出 \`UNKNOWN\`，不强行归因。
- 独立分发版是本地研究 / 离线调查工具，不等同于完整生产治理服务。当前演示使用模拟回调；真实模型、真实业务数据和盲评效果仍需单独验证。
- 入口、输入契约和专项验收见 [Plan B 开发与验收文档](https://github.com/y6661/complaint-agent/blob/distribution/plan-b/research/plan_b/DEVELOPMENT.md)。

### Plan A+B｜统一事件入口与双引擎协同

联合版保留 Plan A 的既有治理链路，并将最新版 Plan B 认知调查能力接入实际事件链路。常规举报继续由 A 处理；被授权平台的异常预警和指定调查事件可路由到 B；当 B 未启用、数据不完整或调查失败时，事件转入人工风险队列。

\`\`\`mermaid
flowchart TD
    EVENT["POST /v1/events：签名业务事件"] --> TENANT["HMAC 验签、租户识别、幂等校验"]
    TENANT --> ROUTER{"事件类型 + 平台授权配置"}
    ROUTER -->|"常规举报 / report.created"| A["Plan A：规则治理与案件研判"]
    ROUTER -->|"risk.anomaly / risk.report_review 且已授权"| B["Plan B：认知调查与证据生成"]
    ROUTER -->|"未启用 / 缺少数据 / 调查失败"| HUMANQ["人工风险事件队列"]
    B --> FALLBACK{"调查引擎结果"}
    FALLBACK -->|"认知调查成功"| REVIEW["风险事件中心 / 人工复核"]
    FALLBACK -->|"允许的统计回退"| REVIEW
    FALLBACK -->|"无法继续"| HUMANQ
    A --> REVIEW
    HUMANQ --> REVIEW
    REVIEW --> AUDIT["审核记录与审计"]
    AUDIT --> PUSH["签名回推建议 external_write=false"]
\`\`\`

**协同规则**
- 统一入口是已有签名接口 \`POST /v1/events\`，不是把两个独立程序简单放在同一目录。
- 路由结果区分 \`A\`、\`B\` 和 \`human\`；异常调查受平台级授权控制。
- B 停用、数据缺失或调查失败时保留人工兜底；拥堵时按接口响应的 \`Retry-After\` 重投。
- 联合版复用原模型客户端、日预算计量、租户权限和风险事件中心；具体配置见 [联合版下载与运行说明](distribution/README.md)。

## 三个版本的能力与成熟度

| 维度 | Plan A | Plan B 独立版 | Plan A+B 联合版 |
|---|---|---|---|
| 主要任务 | 已知规则下的内容治理 | 未知风险线索调查 | 治理与调查协同 |
| 主要输入 | 业务事件、案件及授权平台数据 | 已授权、脱敏快照与 Scope | 签名事件及平台授权数据 |
| 核心机制 | 规则、受限 LLM 研判、复核闸门 | 独立观察、动态假设、反证、重构、弃权 | 事件分流、A/B 引擎、统一人工交接 |
| 运行形态 | Windows 安装包、源码、Docker 配置 | 独立源码 ZIP；Python 标准库 | 联合源码 ZIP；沿用服务端依赖 |
| 当前验证 | V2.1 自动化测试；Windows 安装包沙箱端到端验证 | 合成场景专项测试与离线演示 | 集成测试、B 专项测试和原项目回归 |
| 尚待验证 | 全新 Windows 虚拟机、真实 Docker、真实第三方平台 | 真实模型盲评、生产数据、因果识别与外部工具 | 真实付费模型、真实生产数据、真实第三方端到端联调 |

### 已实现、已测试、待真实环境验证

- **Plan A**
  - 已实现：V2.1 平台身份、租户逻辑隔离、标准事件接口、只读拉取适配器、建议回推、演示模式、首次配置向导和 Windows 安装包。
  - 已测试：自动化测试；Windows 安装包在开发机隔离沙箱中完成 44 项端到端检查。
  - 待验证：全新 Windows 虚拟机、SmartScreen / 杀毒软件行为、真实 Docker 构建运行、真实第三方平台互通和公网部署。安装包没有代码签名。

- **Plan B**
  - 已实现：自适应调查闭环、独立观察、动态调查、反证、问题重构、预算限制、证据回放和 UNKNOWN / PARTIAL。
  - 已测试：45 项方案 B 专项测试；评测基于冻结合成场景和模拟回调。
  - 待验证：真实模型在陌生业务域的能力、真实生产数据效果、独立盲评、因果识别和真实外部数据源适配。合成数据结果不能代表生产效果。

- **Plan A+B**
  - 已实现：联合事件分流、真实模型客户端适配、模型预算、租户权限和人工审核交接；Plan B 的 \`cognition.investigate_cognitively()\` 已进入联合调查链路。
  - 已测试：16 项联合版集成测试、45 项 Plan B 专项测试及 16 套原项目回归；集成测试使用模拟模型传输和测试租户。
  - 待验证：真实付费模型调用、真实生产数据同案对照、真实第三方平台联调和生产环境运行。

> **重要：**“已实现”表示代码已在对应分支；“已测试”表示所述测试范围通过，不代表真实业务效果已得到证明。真实模型和生产数据测试没有被本地模拟测试替代。

## 安全与使用边界

1. 真实自动处罚保持关闭；A+B 回推给业务平台的是建议，\`external_write=false\`，不调用业务平台处罚接口。
2. Plan B 的输入必须是经过授权和脱敏的数据；离线 Scope 校验不能替代生产身份认证与 RBAC。
3. 模型输出是调查建议，不是事实认定。根因不确定时保留 \`UNKNOWN\`，交由人工复核。
4. 不要把真实个人信息、密钥、生产举报原文或未脱敏数据提交到公开仓库。
5. A 的 Windows 安装包没有代码签名；下载后请先核对 SHA-256。

## 文档导航

| 文档 | 内容 |
|---|---|
| [独立下载与启动说明](distribution/README.md) | 三个版本的下载、环境要求、启动命令和联合版配置 |
| [安装、升级与卸载](docs/INSTALL.md) | A 的 Windows 安装包、Docker、源码部署和数据升级 |
| [业务平台接入指南](docs/INTEGRATION.md) | 标准事件接口、平台创建和 SDK 接入 |
| [V2.1 平台实现与验证边界](docs/V21_PLATFORM.md) | 已实现、已测试、待真实环境验证的逐项清单 |
| [Agent 开发交接入口](docs/AGENT_ENTRYPOINT.md) | 不可变更约束、阅读顺序、代码入口和已否决方案 |
| [更新日志](CHANGELOG.md) | 版本变更记录 |
| [Plan B 独立版开发与验收](https://github.com/y6661/complaint-agent/blob/distribution/plan-b/research/plan_b/DEVELOPMENT.md) | B 的认知调查闭环、输入契约、评测和限制 |

---

## 方案 A：论坛 + 微信小程序首个接入案例（详细说明）

下面保留原有论坛治理案例的模块说明、运营流程、规则和评测方法。通用业务系统的接入方式以 [V2.1 业务平台接入指南](docs/INTEGRATION.md) 为准。


> V2.1 起，任何业务系统（社区、电商评价、游戏聊天、工单系统等）都可以通过标准事件接口 `/v1/events` 接入，各平台的数据按平台隔离。微信小程序论坛是第一个接入案例，核心服务不再依赖微信。
> 安装：[Windows 安装包 / Docker / 源码](docs/INSTALL.md) · 接入：[业务平台接入指南](docs/INTEGRATION.md) · 交接：[V2.1 说明（已实现 / 已测试 / 需真实环境验证）](docs/V21_PLATFORM.md)
> 真实自动处罚始终关闭，所有处罚都需要人工确认；回推给业务平台的只是建议（`external_write=false`）。

以下是第一个接入案例（论坛 + 微信小程序）的说明。

论坛用户在微信小程序里投诉、申诉、举报，AI 客服先接待：按社区规则答复、收集信息建工单、查进度；遇到高风险或解决不了的情况自动转人工，并把整理好的交接摘要交给客服。

举报走一条 **规则引擎初筛 → Agent 研判 → 规则引擎复核 → 执行 / 驳回 → 兜底人工** 的流水线：规则做确定的事，模型做需要理解语境的事，人做规则和模型都拿不准的事。Agent 只给意见，执行权只在规则引擎。

模型默认用 DeepSeek（OpenAI 兼容接口，换模型只改 `.env`）。仓库里的论坛用户、帖子、规则都是虚构的演示数据。

![审核队列](docs/screenshots/admin-review.png)

### 交接文档（接手开发请从这里开始）

当前版本 V2.1.0（见 [CHANGELOG.md](CHANGELOG.md)）。新接手的开发者或 AI 先读 **[docs/AGENT_ENTRYPOINT.md](docs/AGENT_ENTRYPOINT.md)**（不可变更约束、阅读顺序、代码入口、已否决方案），再按顺序读：

| 文档 | 用途 |
|---|---|
| [01_PROJECT_HANDOVER.md](docs/01_PROJECT_HANDOVER.md) | 项目总交接：背景、完成情况、目录与模块职责、调用关系、历史与决策原因 |
| [02_ARCHITECTURE.md](docs/02_ARCHITECTURE.md) | 架构图与完整案件流程图，每个模块的输入输出、代码文件、生效/影子状态 |
| [03_MODEL_AND_EVALUATION.md](docs/03_MODEL_AND_EVALUATION.md) | 数据来源分类、模型、划分与泄漏检查、全部评测指标 |
| [04_SETUP_AND_OPERATIONS.md](docs/04_SETUP_AND_OPERATIONS.md) | 从零安装、模型下载、建库、重建索引、测试、训练、回滚、备份 |
| [05_KNOWN_ISSUES_AND_ROADMAP.md](docs/05_KNOWN_ISSUES_AND_ROADMAP.md) | P0/P1/P2 问题清单（含验收标准）与路线图 |

**真实自动处罚默认关闭；没有任何模型达到上线标准（没有真实标注数据）。**

### 快速体验（方案 A）

- **Windows 安装包**：普通 Windows 用户优先使用 [v2.1.0 Release](https://github.com/y6661/complaint-agent/releases/tag/v2.1.0)，无需另装 Python。安装与首次配置见 [安装说明](docs/INSTALL.md)。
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
  app/investigator.py  研判 Agent：分场景调取证据，给出处理意见（只读、限定在案件范围内）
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
