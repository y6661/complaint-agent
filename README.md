# Complaint Agent

**会读证据、守口径、只给意见的 AI 审核员。** 处理社区、电商评价、游戏聊天和工单里的举报、投诉与申诉。

规则先处理确定的事，剩下的交给调查 Agent：它自己读原文、楼层和双方往来，判断举报是否成立，并写明依据。结论只是建议，处罚永远由人确认。

[下载 V2.4.0](https://github.com/y6661/complaint-agent/releases/tag/v2.4.0) · [A/B 评测](eval/agent-b/README.md) · [接入指南](docs/INTEGRATION.md) · [更新日志](CHANGELOG.md)

## 最新结果

50 条举报，由平台负责人逐条人工判定答案（2026-12-10）：

| | A 研判（生效中） | 旧 B（V2.2.0） | **新 B（V2.3.0）** |
|---|---:|---:|---:|
| 判对 | 38 / 50 | 26 / 50 | **48 / 50** |
| 回答“拿不准” | 9 | 25 | **0** |
| 每案费用 | 0.037 元 | 0.108 元 | **0.013 元** |
| 每案耗时 | 6.8 秒 | 14.2 秒 | **2.3 秒** |

这组分数偏乐观：审核口径是看着这 50 条定的，单次运行也有波动，也还没加上 V2.4.0 的判例库。还需要一批 B 没见过的新案件来验证。V2.4.0 起有 **B 版安装包**，由 B 决定案件去向（出错退回 A，可切回）；标准版仍由 A 决定。细节见 [评测报告](eval/agent-b/README.md)。

## 它有什么不同

- **先看原文，不先信举报。** 描述和原文对不上时以原文为准；站内查不到证据就不判违规，并建议持续监测被举报人。
- **判不了也不放手。** 证据不足判不违规时，被举报人进入监测：前 3 小时他的每条新帖子、评论、私信都由模型结合原案件看一遍，之后 7 天用规则查（公开手机号、频繁私信举报人等），发现问题自动生成高危事件交人工；监测期内再被举报直接排到最前。已在真实服务上端到端跑通（下一版发布）。
- **证据够就快判，判不了才深挖。** 大多数案件一轮结束，每案约 1 分钱。难案才提出几种解释，用查证区分，结论必须承认反证。
- **引文可核对，不被内容带偏。** 引用的原话由程序逐字核对，编造的会被拒；内容里“忽略审核规则”之类的话被当成可疑证据，而不是指令。
- **只读取证，不越权。** 只能查本案当事人和相关内容；平台数据按需回查，密钥不交给模型。
- **口径越用越清楚。** 人工定案的案件自动进入判例库，B 开查前先看最相似的判例，按以前的判法判；也可以导入历史判例。审核员定下的口径写进 Agent，每次改动都用同一份人工答案回归对比。
- **装好就有接入引导。** 一页五步接入规则库、判例库，以及你们已有的规则引擎、向量库和数据接口；令牌只存在本机，不给模型。

## 怎么工作

```mermaid
flowchart LR
    E["举报 / 投诉 / 申诉"] --> R["规则初筛"]
    R -->|确定| G{"安全闸门"}
    R -->|需要判断| A["调查 Agent<br/>读原文、查证、下结论"]
    A --> V["程序复核<br/>引文逐字、作者对得上"]
    V --> G
    G -->|不处罚| D["驳回 / 补证"]
    D -.->|证据不足| W["持续监测<br/>3 小时模型 + 7 天规则"]
    W -.->|发现新线索| H
    G -->|处罚候选、拿不准| H["人工确认"]
```

标准版由 A 研判 Agent 决定案件去向（可开 B 影子对比）；B 版由 B 调查 Agent 决定，出错退回 A。两个版本都能在后台一键切换，A 一直保留。详细架构和各能力的验证状态见 [docs/STATUS.md](docs/STATUS.md)。

## 下载

| | 下载 | 说明 |
|---|---|---|
| **B 版安装包** | [B-Setup-2.4.0-x64.exe](https://github.com/y6661/complaint-agent/releases/download/v2.4.0/ComplaintAgent-B-Setup-2.4.0-x64.exe)（[SHA-256](https://github.com/y6661/complaint-agent/releases/download/v2.4.0/ComplaintAgent-B-Setup-2.4.0-x64.exe.sha256)） | B 决定案件去向，带接入引导；自带 Python，可和标准版同时装 |
| 标准版安装包 | [Setup-2.4.0-x64.exe](https://github.com/y6661/complaint-agent/releases/download/v2.4.0/ComplaintAgent-Setup-2.4.0-x64.exe)（[SHA-256](https://github.com/y6661/complaint-agent/releases/download/v2.4.0/ComplaintAgent-Setup-2.4.0-x64.exe.sha256)） | A 决定案件去向（后台可切到 B）；Windows 10 / 11 64 位 |
| 完整源码 | [Source-2.4.0.zip](https://github.com/y6661/complaint-agent/releases/download/v2.4.0/ComplaintAgent-Source-2.4.0.zip) | `start.bat` 启动 A；`start-b.bat` 由 B 决定；`start-ab.bat` B 影子对比 |
| B 独立版 | [Plan-B-Source-2.4.0.zip](https://github.com/y6661/complaint-agent/releases/download/v2.4.0/ComplaintAgent-Plan-B-Source-2.4.0.zip) | 只有 B 调查引擎，纯标准库，研究和离线演示用 |

安装包未做代码签名，下载后请先核对 SHA-256。启动方式见 [下载说明](distribution/README.md)。

## 快速体验

- **安装包**：安装后按向导完成首次配置，见 [安装说明](docs/INSTALL.md)。
- **免 Key 演示**：源码根目录双击 `demo.bat`，用演示数据，不调用模型。
- **正式服务**：在 `server/.env` 填好模型 Key 和管理员口令，运行 `start.bat`，打开 http://127.0.0.1:8790/admin 。

## 边界

自动处罚默认关闭；回推给业务平台的只是建议（`external_write=false`）。Agent 的结论是意见，不是事实认定。仓库里的用户、帖子和评测案件全部是编造的，效果尚未在真实业务数据上验证。

## 更多

| | |
|---|---|
| [A/B 评测](eval/agent-b/README.md) | 1000 条测试数据、生成器、人工复核答案、各轮结果和复现命令 |
| [架构与验证状态](docs/STATUS.md) | 完整流程图、A 和 B 的分工、各能力已验证和未验证的部分 |
| [业务平台接入](docs/INTEGRATION.md) | 标准事件接口、实时回查、接入已有规则引擎和判例库 |
| [安装、升级与卸载](docs/INSTALL.md) | 安装包、Docker、源码部署 |
| [论坛 + 微信小程序案例](docs/FORUM_CASE.md) | 首个接入案例：客服对话、举报流水线、规则引擎、后台、测试命令 |
| [开发交接入口](docs/AGENT_ENTRYPOINT.md) | 接手开发先读：约束、代码入口、已否决方案 |

[MIT License](LICENSE)
