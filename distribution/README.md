# Complaint Agent 下载与启动

本页是三个交付版本的独立下载入口。**先按使用目标选择版本，再下载对应源码包或安装包。** 三个版本不是三个同样成熟度的 Windows 安装程序：目前只有 Plan A 发布了 Windows 安装包，Plan B 与 A+B 提供源码 ZIP。

## 1. 下载矩阵

| 版本 | 下载 | 当前交付快照 | 适用场景 |
|---|---|---|---|
| **Plan A｜治理引擎** | [Windows 安装包 v2.1.0](https://github.com/y6661/complaint-agent/releases/tag/v2.1.0) · [A 源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/6a85f36d23cc7e755892aabdc8762b756ced4157) | 源码 main \`6a85f36\`；安装包 Release \`v2.1.0\` | 投诉、举报、申诉、规则治理、案件研判与管理后台 |
| **Plan B｜独立调查引擎** | [B 独立版源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/distribution/plan-b) | \`distribution/plan-b\` · \`68ed9a7\` | 对授权、脱敏快照开展开放观察、动态假设、反证和证据回放 |
| **Plan A+B｜联合版** | [A+B 联合版源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/research/plan-ab-distribution) | \`research/plan-ab-distribution\` · \`caf601d\` | 同一业务事件入口中分流 A 与 B，复用权限、模型治理和人工审核 |

所有源码 ZIP 均包含 MIT License。B 独立分发分支、B 研究分支与 A+B 联合分支的 \`research/plan_b\` 目录树已核对一致（tree \`f226e990\`），避免独立版与联合版使用不同的 Plan B 核心代码。

### Plan A Windows 安装包

- [下载 ComplaintAgent-Setup-2.1.0-x64.exe](https://github.com/y6661/complaint-agent/releases/download/v2.1.0/ComplaintAgent-Setup-2.1.0-x64.exe)
- [下载 SHA-256 文件](https://github.com/y6661/complaint-agent/releases/download/v2.1.0/ComplaintAgent-Setup-2.1.0-x64.exe.sha256)
- [查看 Release 说明](https://github.com/y6661/complaint-agent/releases/tag/v2.1.0)

SHA-256：

\`\`\`text
e30885a3485e340e72c66cc758a7c2af8d988caee7126aeab794520b00ac4aac
\`\`\`

支持 Windows 10 / 11 64 位，安装包自带 Python，不需要另装 Python。**安装包没有代码签名**，Windows 可能提示未知发布者；请先核对 SHA-256，再决定是否运行。

A 源码 ZIP 固定在 main 提交 \`6a85f36\`。Release 标签 \`v2.1.0\` 指向其前一提交；两者比较只有 \`installer/verify_install.py\` 验证脚本有差异，应用运行代码未变。需要与安装包完全同标签源码时，可在 GitHub Release 页面查看标签源码。

## 2. 环境要求与启动

### Plan A

**普通 Windows 用户：** 优先使用上面的安装包，按 [安装说明](../docs/INSTALL.md) 完成首次配置。

**源码开发 / 免 Key 演示：**

- Python 3.10+
- Windows 在仓库根目录双击 \`demo.bat\`：首次运行会创建 \`server/.venv\` 并安装依赖；演示使用独立数据目录，不调用模型。
- 正式本机服务运行 \`start.bat\`；运行测试使用 \`test.bat\`。
- 通用业务系统接入见 [业务平台接入指南](../docs/INTEGRATION.md)。

### Plan B 独立版

- Python 3.10+；仅使用 Python 标准库，无需安装第三方依赖。
- Windows 解压后双击 \`run-b.bat\`。
- 其他系统在解压目录运行：

\`\`\`sh
python -m research.plan_b --cognitive-demo
python -m research.plan_b --evaluate-cognition
python -m unittest research.plan_b.test_engine research.plan_b.test_adaptive research.plan_b.test_reasoning research.plan_b.test_cognition -v
\`\`\`

**离线快照调查：**

\`\`\`sh
python -m research.plan_b --event alert-and-snapshot.json --scope approved-scope.json --journal reviews.sqlite
\`\`\`

输入结构、字段权限、Scope 责任和证据回放说明见 [Plan B 开发与验收文档](https://github.com/y6661/complaint-agent/blob/distribution/plan-b/research/plan_b/DEVELOPMENT.md)。独立版的演示和评测使用离线数据与模拟回调；它不是完整的 FastAPI 投诉治理服务，也不提供自动处罚。

### Plan A+B 联合版

- Python 3.10+；沿用原服务 FastAPI 依赖。
- Windows 双击 \`demo-ab.bat\`：首次运行自动创建 \`server/.venv\` 并安装服务依赖。演示使用临时数据目录和离线模拟模型，不发起付费模型请求、不写入真实业务平台。
- 正式启动使用 \`start-ab.bat\`，默认后台地址为 \`http://127.0.0.1:8790/admin\`。
- 也可以在仓库根目录执行：

\`\`\`sh
python -m pip install -r server/requirements.txt -c server/requirements-core-lock.txt
python -m uvicorn server.app.main:app --host 127.0.0.1 --port 8790
\`\`\`

正式服务的模型配置、授权和预算必须由管理员明确完成；不配置真实模型时，不能把离线演示结果当作真实模型研判结果。

## 3. A+B 联合版如何分流

联合版使用既有签名 \`POST /v1/events\` 接口：

- 常规业务事件（例如 \`report.created\`）由 Plan A 继续处理。
- 异常事件 \`risk.anomaly\` 和单条调查事件 \`risk.report_review\`，只有在对应平台启用调查后才进入 Plan B。
- B 停用、平台未授权、数据缺失或调查失败时，事件进入人工风险事件队列。
- 响应中的 \`plan\` 标识本次走 \`A\`、\`B\` 或 \`human\`；拥堵时返回 \`503\`，调用方按 \`Retry-After\` 重投原事件。

### 开启某个平台的调查

管理员在实际运行的 \`DATA_DIR\` 下创建或更新 \`plan-ab.json\`，填写已注册的平台 ID。只启用调查时：

\`\`\`json
{"enabled_platforms":["sample-platform"]}
\`\`\`

要允许该平台使用真实模型，还需同时配置模型客户端，并把平台加入 \`model_platforms\`；明确设置大于 0 的 \`LLM_DAILY_TOKENS_INVESTIGATE\`。示例：

\`\`\`json
{"enabled_platforms":["sample-platform"],"model_platforms":["sample-platform"]}
\`\`\`

每案最多 5 个模型回合、24 秒调查时间和 24 个工具额度；模型请求受日 Token 预算限制，单次请求超时不超过 4 秒与剩余时间中的较小值。真实模型调用会产生费用，只有获得授权并配置预算后才会发生。**不要将模型密钥、租户密钥或生产数据提交到 Git。**

### 异常预警事件示例

内置适配器目前支持举报记录数 \`record_count\` 和去重举报人数 \`unique_entity_count\`。两个窗口等长、前后分开，均包含起点并排除终点；时间使用服务端数据库时区。

\`\`\`json
{
  "event_id": "alert-001",
  "type": "risk.anomaly",
  "data": {
    "metric": "record_count",
    "baseline": 120,
    "current": 240,
    "before": ["2026-01-01 00:00:00", "2026-01-02 00:00:00"],
    "after": ["2026-01-02 00:00:00", "2026-01-03 00:00:00"]
  }
}
\`\`\`

B 只读取当前平台已接收的举报计数、举报人伪名和允许的类别元数据。事件接入方无需提交举报原文或任意查询。结果可在后台 **风险事件中心** 按返回的 \`risk_event_no\` 搜索；具备事件读取权限的员工也可通过：

- \`GET /admin/api/plan-ab/reviews?platform=平台ID\`
- \`GET /admin/api/plan-ab/reviews/{no}?platform=平台ID\`

查看授权范围内的复核列表与详情。单条调查事件使用签名 \`POST /v1/events\` 提交 \`risk.report_review\`，\`data\` 包含已有的 \`case_no\`，可选 \`claim_summary\`。提交方必须先去标识化；摘要是待核验主张，不是已证实事实。模型只读调用当前平台的受限事实，不会任意查询数据库或调用写工具。

## 4. 验收范围与未完成验证

| 版本 | 已有验证 | 仍未完成 |
|---|---|---|
| A | V2.1 自动化测试；Windows 安装包在开发机隔离沙箱完成 44 项端到端验证 | 全新 Windows 虚拟机、SmartScreen / 杀毒软件、真实 Docker 构建运行、真实第三方平台联调 |
| B | 45 项专项测试；冻结合成场景、离线模拟回调、证据与预算检查 | 真实模型盲评、真实生产数据、因果识别、真实外部数据源与人工基线对照 |
| A+B | 16 项联合版集成测试、45 项 B 专项测试、16 套原项目回归；模拟模型传输与测试租户 | 真实付费模型、生产数据同案对照、真实第三方端到端联调和生产运行 |

集成测试覆盖签名事件、租户隔离、事件分流、动态假设、独立观察、反证、问题重构、UNKNOWN、预算、撤权、幂等和人工交接。**测试通过只证明对应测试范围内的工程行为，不等于真实业务效果已被验证。**

## 5. 自行构建与分支同步检查

在 A+B 联合版 Git 检出目录运行：

\`\`\`sh
python distribution/build.py --output dist
\`\`\`

脚本从已提交的 Git 文件导出 A、B、A+B 三个源码 ZIP，不打包工作区临时文件。检查三个交付分支中的 Plan B 代码树是否一致：

\`\`\`sh
python distribution/build.py --combined-ref origin/research/plan-ab-distribution --check-plan-b origin/research/plan-b-adaptive-investigation origin/distribution/plan-b
\`\`\`

A 源码包固定从原 A 基线提交导出；B 与 A+B 的 Plan B 核心目录必须保持同一 Git tree。

## 6. 相关文档

- [主 README：产品定位与三套架构](../README.md)
- [安装、升级与卸载](../docs/INSTALL.md)
- [业务平台接入指南](../docs/INTEGRATION.md)
- [V2.1 平台实现与验证边界](../docs/V21_PLATFORM.md)
- [Plan B 独立版 README](https://github.com/y6661/complaint-agent/blob/distribution/plan-b/README.md)
- [Plan B 开发与验收](https://github.com/y6661/complaint-agent/blob/distribution/plan-b/research/plan_b/DEVELOPMENT.md)
- [A+B 联合版开发与分发文档](https://github.com/y6661/complaint-agent/blob/research/plan-ab-distribution/distribution/README.md)
