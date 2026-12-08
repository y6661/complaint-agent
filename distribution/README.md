# Complaint Agent 下载与启动

| 版本 | 下载 | 适用场景 |
|---|---|---|
| 方案 A 原版 | [下载 A 源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/6a85f36d23cc7e755892aabdc8762b756ced4157) | 投诉、举报、申诉、规则治理及后台。 |
| 方案 B 独立版 | [下载 B 源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/distribution/plan-b) | 脱敏快照调查、证据回放、人工补证复查。仅需 Python 标准库。 |
| 方案 A+B 联合版 | [下载 A+B 源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/research/plan-ab-distribution) | 在同一个业务事件入口自动分流，使用原后台处理人工复核。 |

这些链接提供可直接解压的源码包。Windows 解压后可双击启动脚本。A 与 A+B 沿用原项目 FastAPI 依赖。首次运行可能需要联网安装依赖。B 独立版无需下载第三方依赖。

## 快速体验

- **A** 双击 `demo.bat` 开启原版免 Key 演示。
- **B** 双击 `run-b.bat`，或运行 `python -m research.plan_b --cognitive-demo`。
- **A+B** 双击 `demo-ab.bat`，或安装原服务依赖后运行 `python -m server.tools.plan_ab_demo`。模拟三个真实签名请求，展示 `A → B → A`、旧假设被反证、问题重构和风险复核编号。演示在临时数据目录使用离线模拟模型，无付费请求或真实平台写入。

## 联合版自动切换

联合版使用原有的签名 `POST /v1/events` 接口。来自业务平台的常规事件由方案 A 继续处理。异常事件使用 `risk.anomaly`，启用了调查的租户由 B 自动调查。B 停用、数据缺失或调查失败时，预警转到人工风险事件队列。返回中的 `plan` 为 `A`、`B` 或 `human`。拥堵时返回 `503`，按响应中的 `Retry-After` 重投原事件。

服务端启动方式如下。Windows 使用 `start-ab.bat`。

```sh
python -m pip install -r server/requirements.txt -c server/requirements-core-lock.txt
python -m uvicorn server.app.main:app --host 127.0.0.1 --port 8790
```

授权管理员在实际运行的 `DATA_DIR` 下创建 `plan-ab.json`，填写允许调查的已注册平台 ID。配置无须重启。文件缺失、格式错误或平台未登记时，异常预警按人工流程留痕。暂停平台调查时从列表移除对应平台，新预警转人工。已接收的事件保持幂等。

```json
{"enabled_platforms": ["sample-platform"]}
```

异常预警示例。时间沿用服务端数据库的时区，两个窗口等长、前后分开，均包含起点并排除终点。内置适配器当前支持举报记录数 `record_count` 和去重举报人数 `unique_entity_count`。

```json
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
```

B 只读取该平台已接收的举报计数、举报人伪名和允许的类别元数据。事件接入方无需发送原文或自定义查询。登记结果可在后台 **风险事件中心** 中按返回的 `risk_event_no` 搜索。具备事件读取权限的员工也可通过 `GET /admin/api/plan-ab/reviews?platform=平台ID` 查看授权范围内的列表，通过 `GET /admin/api/plan-ab/reviews/{no}?platform=平台ID` 查看详情。方案 B 生成关联证据和复核材料，既有审核与处罚授权继续生效。平台签名格式见 [接入手册](../docs/INTEGRATION.md)。

## 方案 B 的模型调查主线

研究分支、B 独立分发和联合版共用从 `957d1a5` 同步的 `cognition.investigate_cognitively()`。方案 B 将原始主张与已核验事实分开。独立观察和模型提议各自调度，反证及未解释现象可以推动问题重构，历史问题和证据随交接保留。联合版继续使用原模型客户端、日预算计量、租户权限和审核接口。

要开启真实模型，在联合版将已授权平台同时列入 `enabled_platforms` 和 `model_platforms`，配置原服务的模型，并明确设置大于 0 的 `LLM_DAILY_TOKENS_INVESTIGATE`。每案最多 5 个模型回合、24 秒调查时间和 24 个工具额度。模型请求还检查研判日 Token 预算，单次请求的超时为 4 秒与剩余时间中的较小值。未配置真实模型时，`risk.anomaly` 可运行带明确标记的统计回退，`risk.report_review` 交给人工。

```json
{"enabled_platforms":["sample-platform"],"model_platforms":["sample-platform"]}
```

单条举报通过已经签名的 `POST /v1/events` 提交 `risk.report_review`，`data` 包括已有的 `case_no`，可选 `claim_summary`。提交方需先去标识化。举报摘要只是主张，后端只读调用当前平台的目标存在性、同对象历史举报计数等受限事实。模型不能调用任意数据库或写入工具。举报原文不会被自动抓取上传。既有 `report.created` 仍照常进入 A。

```json
{"event_id":"investigation-001","type":"risk.report_review","data":{"case_no":"AJ123","claim_summary":"举报称某入口出现重复异常，原因待查。"}}
```

响应通过 `engine` 区分 `cognitive_investigation` 与 `statistical_fallback`。真实业务效果、跨来源和因果取证工具仍待授权与验证。

## 自行导出源码包

在联合版 Git 检出目录运行 `python distribution/build.py --output dist`。脚本使用 Git 已提交文件生成三个 ZIP，包含 [MIT 许可证](../LICENSE)。公开下载链接提供源码包。可在 Git 检出目录执行以下命令，比较三个交付分支中 `research/plan_b` 的 Git 树哈希。方案 A 源码包始终由原提交导出。

```sh
python distribution/build.py --combined-ref origin/research/plan-ab-distribution --check-plan-b origin/research/plan-b-adaptive-investigation origin/distribution/plan-b
```

## 验收范围

在合成数据和测试租户上回归了签名事件、假设反馈、独立观察、反证、重构、UNKNOWN、预算、撤权、幂等与人工复核详情。16 项联合版集成测试、45 项方案 B 专项测试及 16 套原项目回归通过。集成测试保留实际模型适配器并使用模拟传输层。真实付费模型和真实业务同案对照待授权后验证。

## 异常预警补证与跨来源调查

在联合版的 `DATA_DIR/plan-ab.json` 中，用 `aggregate_platforms` 为已经启用
Plan B 的平台注册聚合数据权限。没有此权限的平台继续按原方式处理举报和预警。

```json
{"enabled_platforms":["sample-platform"],"aggregate_platforms":["sample-platform"]}
```

已授权平台可以在签名 `risk.anomaly` 事件的 `data` 内提供可选的 `observations`。也可以先提交原始预警，再由具有
`event.read` 和 `event.manage` 权限的审核员在后台「异常调查与补证」按平台 ID 查询、补填数据并续查。

```json
{
  "before": {
    "comments": {"exposures": 9000, "reports": 144},
    "private_messages": {"exposures": 3000, "reports": 48},
    "other": {"exposures": 0, "reports": 0}
  },
  "after": {
    "comments": {"exposures": 9000, "reports": 48},
    "private_messages": {"exposures": 3000, "reports": 144},
    "other": {"exposures": 0, "reports": 0}
  }
}
```

- 数据契约仅接受固定渠道和聚合计数。两窗口继承原始预警的起止时间、服务端时间口径和边界。提供方须使用可相加的曝光定义、互斥的渠道和一致的举报覆盖范围。无曝光且无举报的渠道填零。
- 系统并列展示案件数、去重举报人、同一人首条以外的举报数、曝光及每千次曝光举报数。后两类举报计数用于发现线索，不能证明举报重复或有恶意。
- 两窗口的渠道举报合计必须和平台案件统计一致才计算渠道率；缺分母的窗口或渠道保留未知。合计一致仅检查总量，证据不能证明跨渠道个体迁移、违规率或因果关系。取证工具只读并保留根因 `UNKNOWN`。
- 可通过 `POST /admin/api/plan-ab/reviews/{no}/supplements?platform=sample-platform` 提交
  `{"expected_revision":0,"observations":{...}}`。首次调查为版本 0，最多追加 3 轮。同版本同内容重试复用结果，旧版修改返回 409，忙时返回 503。
- 续查在同一风险事件下保存原始调查、补证内容、提交人、关联版本和本轮结果。引擎根据更新后的数据重新核查；启用模型时会提供上一轮的假设、问题和补证请求以供复核。历史证据仍可在上一轮中查看；每轮的引用在该轮内有效。
- 无模型时也提供可复核的汇总对照和缺失项。模型权限和 token 预算配置沿用原联合版规则。实际接入业务方的数据采集与独立验证仍需在对应平台验收。

回归测试（离线）：`python -m unittest server.tests.test_plan_ab -q`。包含租户授权、聚合口径冲突、同事件续查、历史保留、过期提交和重复提交。

## 生产配套与平台回推验收

企业单点登录、SMTP 告警、本地图片识别，以及真实平台接入前的回推重试与撤回验收，见 [联合版接入与生产配套](../docs/PLATFORM_OPERATIONS.md)。

联合版调查界面、四组盲评、反诈语境、队列和部署验收见 [质量验收](../docs/QUALITY_ACCEPTANCE.md)。
