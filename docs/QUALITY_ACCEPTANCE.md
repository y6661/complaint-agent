# A+B 联合版质量验收

## 调查报告与交接

风险事件中心与「异常调查与补证」复用同一份报告。报告分为初始假设、改变判断的证据、当前发现和待补资料。证据按钮打开本轮的观察记录，保留来源、可见指标和原始复核参数。续查保留每一轮报告，证据编号只在来源轮次内使用。根因仍待人工复核。

## 四组同案盲评

从仓库根目录运行以下命令。文件应存入授权的离线工作区，确认已去除可识别信息和真实凭据。示例路径有意放在仓库之外。

```sh
python -m server.tools.blind_review prepare /private/cases.json /private/arm-results.json /private/private-key.json /private/judge-packet.json
python -m server.tools.blind_review score /private/private-key.json /private/judge-packet.json /private/adjudicated-judgments.json /private/score.json
```

| 文件 | JSON 内容 |
|---|---|
| cases.json | `{"data_kind":"synthetic","cases":[{"case_id":"c1","case_text":"统一脱敏案情与取证条件","findings":["f1"],"root_cause":"UNKNOWN"}]}`。真实脱敏数据使用 `deidentified_real`。案件参考结论由独立人员提前冻结，并记录经过验证的线索 ID。 |
| arm-results.json | 四组输出的数组。每项包含 `case_id`、`arm`、`root_cause`、`findings: [{"id":"f1","evidence":"复核位置或证据描述"}]`，以及可空的 `human_seconds` 和 `cost_cny`。组名为 `human`、`plan_a`、`prompt_plus`、`plan_b`。 |
| private-key.json | 协调人独占。含组别映射、冻结包哈希、参考结论、人工耗时和费用。 |
| judge-packet.json | 随机顺序的匿名材料。只向盲审人员提供此文件。协调人应先清除证据文字里的作者签名、模型名、运行日志和组别自述。 |
| adjudicated-judgments.json | 复核定稿数组。每项含 `blind_id`、`accepted_findings`（有证据支持的线索 ID）和布尔值 `cause_supported`。可由两名独立审核人核对，分歧交第三人仲裁后再评分。 |
| score.json | 各组的有效线索发现率、错误归因率、正确弃权率、可解案件误弃权率，以及人工时长和费用。分母为零时写空值，耗时和金额同时给出实际提供数与应提供数。 |

每案四组都要齐全。工具拒绝重复报告、缺组、缺评审和被改动的冻结材料。四组使用相同的脱敏案件、证据范围、真实标签时点和调查截止条件。模型组固定模型和预算。Plan A 与增强提示词组记录所用 Prompt 及模型版本，B 组记录版本和实际工具用量，把这些信息留在协调人工作区。有时间信息时，冻结在各版本训练或调参截止日之后的新案件。运行器只组包和评分，执行真实案件和调用模型须使用已授权环境。

## 反诈难例与成本

对反诈警示、被骗求助、第三方转述、本人发出付款要求及混合话术增加合成难例。规则层记录被举报内容中的语境线索，研判提示要求核对发言者、引语归属、付款主体和证据冲突。继续使用原有高危检查、人工复核和处罚授权。安全提醒和付款指令同时出现时两类线索都会保留。

目前的测试验证规则标记和提示词接通。真实误杀率、真实召回率、分级调用的成本变化和人工时长应使用上面的同案盲评统计。数据与真实模型调用环境仍待提供。

## 空闲清扫与检索负载

- 计时清扫在独立线程里运行，补证逾期、保护升级和到期处理不依赖新案件，也不等待 SMTP 或平台回推。高危保护仍需人工决定解除。
- `CASE_WORKERS` 默认 1，重启时可设置 1–4。入队去重和普通案件的模型调用仍串行，防止重复处理和预算竞争。其余案件阶段允许并行。SQLite 仍采用单机、单进程连接。
- 检索在 SQLite 先按租户和公共库过滤，再加载向量；BM25 使用作用域内的倒排词项，因此私有条目不会影响其他租户的词频统计。向量还是精确比较，扫描范围为获准作用域。缓存有条目、候选量和到期边界。
- 本地合成压测可运行 `python -m server.tools.bench_tenants --tenants 8 --rows-per-tenant 1250 --iterations 20`。8 个租户各 1,250 条、160 次检索和 160 次写入的同条件下，合并前基线 `7106efd` 的检索 p95 **614.21 ms**，本次 **48.10 ms**。写入 p95 从 **362.81 ms** 降到 **168.15 ms**。并发操作同时访问本地单进程 SQLite，未测线上流量与业务目标规模。

## 浏览器、Windows 与容器

工作流 [combined-acceptance.yml](../.github/workflows/combined-acceptance.yml) 提供三个独立任务。本地 Linux 与 Chromium 案例已通过。Windows 安装包和 Docker 的结果以对应任务日志为准。

- 本地浏览器用例 `python -m server.tests.browser_plan_ab`。需要 Playwright 和 Chromium。用临时数据库与假名案例，实际点击查询调查、填补证据、查看续查和原始报告。
- Docker 在有 Docker Compose 的机器运行 `bash deploy/check_compose.sh`。脚本用隔离项目构建并验证健康端口、只读程序目录、非 root 权限、B 导入和容器重建后数据卷保留。结束后只清理由该次运行创建的项目和数据卷。
- Windows 用全新托管运行器构建，再运行现有安装验证脚本，覆盖安装、启动、配置、升级、V2.0 数据迁移、卸载与重装。SmartScreen 下载标记和个人 Windows 本机实测仍独立验收。
- 真实业务方的签名回调和撤回必须在对方域名与测试租户上验证，参考 [平台接入与生产配套](PLATFORM_OPERATIONS.md)。回推继续提供建议与状态，真实自动处罚保持关闭。

## 交付状态

本页是联合版当前验收口径。旧交接中的 V1.1 风险分级和 V2 开发阶段记录保留作历史。Windows 发布包、真实第三方平台和生产指标按各自的实测记录标记。
