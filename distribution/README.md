# Complaint Agent 下载与启动

| 版本 | 下载 | 适用场景 |
|---|---|---|
| 方案 A 原版 | [下载 A 源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/6a85f36d23cc7e755892aabdc8762b756ced4157) | 投诉、举报、申诉、规则治理及后台。 |
| 方案 B 独立版 | [下载 B 源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/distribution/plan-b) | 脱敏快照调查、证据回放、人工补证复查。仅需 Python 标准库。 |
| 方案 A+B 联合版 | [下载 A+B 源码 ZIP](https://codeload.github.com/y6661/complaint-agent/zip/refs/heads/research/plan-ab-distribution) | 在同一个业务事件入口自动分流，使用原后台处理人工复核。 |

这些链接提供可直接解压的源码包。Windows 解压后可双击启动脚本。A 与 A+B 沿用原项目 FastAPI 依赖。首次运行可能需要联网安装依赖。B 独立版无需下载第三方依赖。

## 快速体验

- **A** 双击 `demo.bat` 开启原版免 Key 演示。
- **B** 双击 `run-b.bat`，或运行 `python -m research.plan_b --reasoning-demo`。
- **A+B** 双击 `demo-ab.bat`，或安装原服务依赖后运行 `python -m server.tools.plan_ab_demo`。模拟三个真实签名请求，展示 `A → B → A` 和风险复核编号。使用临时数据目录，无模型调用或真实平台写入。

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

方案 B 将预警或举报主张与已核验事实分开。模型提出解释与可检验预测，程序只用授权观察工具取证。验证状态和引用返回下一轮，模型可以修订假设或请求补证。证据不足时保留 `UNKNOWN` 并交人工。统计扫描和独立复核是模型可使用的工具。

要开启真实模型，在联合版将已授权平台同时列入 `enabled_platforms` 和 `model_platforms`，配置原服务的模型，并明确设置大于 0 的 `LLM_DAILY_TOKENS_INVESTIGATE`。每案最多 5 个模型回合，模型调用复用研判记账。未配置真实模型时，`risk.anomaly` 可运行带明确标记的统计回退，`risk.report_review` 交给人工。

```json
{"enabled_platforms":["sample-platform"],"model_platforms":["sample-platform"]}
```

单条举报通过已经签名的 `POST /v1/events` 提交 `risk.report_review`，`data` 包括已有的 `case_no`，可选 `claim_summary`。提交方需先去标识化。举报摘要只是主张，后端只读调用当前平台的目标存在性、同对象历史举报计数等受限事实。模型不能调用任意数据库或写入工具。举报原文不会被自动抓取上传。既有 `report.created` 仍照常进入 A。

```json
{"event_id":"investigation-001","type":"risk.report_review","data":{"case_no":"AJ123","claim_summary":"举报称某入口出现重复异常，原因待查。"}}
```

响应通过 `engine` 区分 `model_investigation` 与 `statistical_fallback`。真实业务效果、跨来源和因果取证工具仍待授权与验证。

## 自行导出源码包

在联合版 Git 检出目录运行 `python distribution/build.py --output dist`。脚本使用 Git 已提交文件生成三个 ZIP，包含 [MIT 许可证](../LICENSE)。公开下载链接分发的是源码包，正式 GitHub Release 和安装包发布另行确认。

## 验收范围

已验证合成数据和测试租户上的同入口路由、平台隔离、复核交接、冲突和幂等、重试与停用。真实业务效果仍需要平台样本、同案对照、人工盲评和运维验收。真实模型、多平台外部数据工具和因果验证仍须在资源授权之后扩展。工具脚本和演示不需要真实凭据。
