# 接口文档

鉴权：小程序接口使用登录后返回的 Bearer token；生产后台通过 `POST /admin/api/login` 换取同源 HttpOnly Cookie，`POST /admin/api/logout` 注销。开发环境兼容 `X-Admin-Token`。敏感读写同时按角色和对象授权，参见 [Batch 1 安全说明](BATCH1_SECURITY.md)。

## 小程序 / 用户端

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/login` | 微信登录，换会话 |
| POST | `/api/chat` | 客服对话（先走快速通道：转人工 / 查工单 / 纠错 FAQ，再走 LLM） |
| GET | `/api/messages` | 当前会话消息 |
| POST | `/api/human` | 转人工 |
| POST | `/api/session/new` | 新会话 |
| GET | `/api/tickets` `/api/tickets/{no}` | 我的工单 |
| POST | `/api/tickets/{no}/supplement` | 补充证据（待补证案件会重新研判） |
| GET | `/health` | 健康检查 |

## 后台：案件与客服（`/admin/api`）

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/me` | 当前身份、角色、权限列表 |
| GET | `/stats` `/community` | 看板只读；社区原始数据仅管理员 |
| GET | `/cases` `/cases/{cid}` | 管理员可以查看，审核员仅能看已分配案件 |
| PUT | `/assignments/{kind}/{object_id}` | 管理员分配审核员，kind 为 case/session/ticket，请求体为 `{"name":"审核员账号"}` |
| POST | `/cases/{cid}/approve` `/dismiss` `/appeal` `/rerun` | case.review（重处罚需 case.heavy） |
| POST | `/cases/{cid}/revoke` | case.revoke |
| POST | `/reports` | case.review（后台代提举报） |
| GET/POST | `/sessions…` `/tickets…` `/corrections` | 案件、会话、工单按分配读取和处理；纠错列表仅管理员 |
| GET/PUT | `/knowledge/{name}` | 写：管理员 |
| GET | `/search` | 政策检索，客服纠错结果仅管理员可读 |
| GET | `/audit` | audit.view |

## 后台：策略

| 方法 | 路径 | 权限 |
|---|---|---|
| GET/PUT | `/rules` | 写：管理员（新增规则强制影子；`auto_punish_authorized` 也在这里改，写审计） |
| GET | `/registry` `/registry/{rule_id}/versions` | 只读 |
| POST | `/registry/{rule_id}/mode` `/rollback` | rules.edit |
| POST | `/registry/sandbox` | rules.sandbox，body `{rule, limit, compare_with}`，不写数据 |
| GET | `/features` | 特征注册表（含泄漏标记） |
| GET/POST | `/assets` `/assets/{aid}` | 写：assets.edit |
| POST | `/assets/{aid}/review` | assets.review，不能审自己提交的 |
| GET | `/assets/{aid}/history`；POST `/assets/{aid}/rollback` | 回滚：assets.edit |
| GET | `/assets-export`；POST `/assets-import` | assets.edit；导入一律进 pending |
| POST | `/sweep` | ops.run |

## 后台：模型与检索

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/vectors` `/vectors/{kb}` `/vectors-search?q=&mode=hybrid|bm25|vector` | 只读 |
| POST | `/vectors`；`/vectors/item/{id}/status`；`/vectors-policy-reload` | kb.edit；手动入库来源为 imported，状态为 pending；转 active 也不能成为路由信号 |
| POST | `/vectors-reindex` | kb.edit；换向量化器后重算向量（V1.1） |
| GET | `/ml-backends` | 已安装的可选库版本和当前向量化器（V1.1） |
| GET | `/models` `/models-inferences` `/anomalies` | 只读 |
| POST | `/models/{name}/status` `/models/{name}/rollback` | model.manage；synthetic_only 版本不能转 active |
| GET | `/routing/{cid}` | 融合矩阵影子路径与理由 |

## 后台：标注、实验、LLM、运维

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/labels/queue` `/labels/case/{cid}` `/labels/hard` | 分别受标注队列、标注证据和标注质量权限约束 |
| POST | `/labels/case/{cid}` | label.first |
| POST | `/labels/case/{cid}/arbitrate` | label.arbitrate，仲裁人不能是初标人 |
| GET | `/labels/export` | label.export，已脱敏，默认只导出有效结案、人工定稿且有目标快照的真实举报 |
| GET/POST | `/experiments` | 发起：experiment.run，body 为规则补丁，后台跑回放，不调模型 |
| GET | `/eval/runs` `/eval/runs/{name}` `/rows` `/sample/{sid}` | 评测明细 |
| GET | `/llm/costs` | 按用途/日期的调用量、token、费用、失败率 |
| POST | `/ops/recover` | ops.run，恢复卡住的执行 |
| POST | `/ops/pause` | ops.pause，`{paused: true}` 立即停止所有自动动作 |
| POST | `/ops/backup` | ops.run，SQLite 在线备份 |
| GET | `/dashboard` `/roles` | 统一漏斗、角色权限表 |

## V2 Batch 2：样本、数据集、评测

`/admin/api/data/*`、`/admin/api/datasets*`、`/admin/api/evaluations*` 的完整清单、方法和权限见 [BATCH2_DATA.md](BATCH2_DATA.md) 第 9 节。

## V2 Batch 3：治理底座

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/admin/api/governance/objects?kind=&status=` | release.read | 治理对象版本列表、状态、可流转目标 |
| GET | `/admin/api/governance/objects/{oid}` | release.read | 详情、审批记录、历史版本、检查预览 |
| POST | `/admin/api/governance/objects` | release.submit + 对象类型权限 | 新建版本（草稿） |
| PUT | `/admin/api/governance/objects/{oid}` | release.submit + 对象类型权限 | 修改草稿 |
| POST | `/admin/api/governance/objects/{oid}/transition` | 普通流转 release.submit；审批 release.approve；生产 release.production + 二次验证 | 状态流转（`to`、`reason`、`ticket`、`canary_percent`、`password`） |
| POST | `/admin/api/governance/rollback` | release.production + 二次验证 | 回滚到上一个稳定版本 |
| POST | `/admin/api/governance/pause` | release.pause | 暂停 / 恢复单个生产对象 |
| GET | `/admin/api/governance/changes?kind=&key=` | changes.read | 变更审计 |
| GET / POST | `/admin/api/grants` | grant.manage（POST 需二次验证） | 临时授权列表 / 新增 |
| POST | `/admin/api/grants/{gid}/revoke` | grant.manage | 撤销临时授权 |
| GET | `/admin/api/events?mode=&source=&status=&subject=&q=` | event.read | 风险事件检索（先同步举报 / 申诉） |
| GET | `/admin/api/events/{eid}` | event.read | 事件详情与处理记录 |
| POST | `/admin/api/events` | event.manage | 人工提交线索 |
| POST | `/admin/api/events/{eid}/link`、`/merge`、`/close` | event.manage | 关联案件 / 合并 / 关闭（需原因） |
| POST | `/admin/api/events/patrol` | event.patrol | 主动巡检（只生成事件） |
| GET | `/admin/api/capabilities` | capability.read | 接口注册中心清单与调用统计 |
| POST | `/admin/api/capabilities/{name}/invoke` | capability.read + 该能力权限 | 试调用，只允许只读能力 |

## V2 Batch 4：规则编排、衍生特征、资产生命周期

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/admin/api/rules/palette` | rules.read | 编辑器选项：特征（含衍生特征）、算子、动作、阶段、衍生算子、初筛配置 |
| POST | `/admin/api/rules/preview` | rules.sandbox | 规则试跑：校验、冲突、历史回放（不写库） |
| POST | `/admin/api/derived/preview` | rules.sandbox | 衍生特征试算（不写库） |
| POST | `/admin/api/assets/{aid}/verify` | assets.edit | 重新跑资产自动校验 |
| POST | `/admin/api/assets/{aid}/disable` | assets.review | 停用资产（需原因） |
| POST | `/admin/api/assets/{aid}/enable` | assets.edit | 重新启用（转候选，需他人审核） |

规则、衍生特征、初筛配置的创建、流转、审批、发布都用 `/admin/api/governance/*`（kind = `rule` / `derived_feature` / `triage`）。`POST /admin/api/assets/{aid}/review` 对黑名单资产生效额外要求 `assets.activate`。

## V2 Batch 5：训练任务、知识库治理、大模型治理

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/admin/api/training/jobs` | model.read | 训练任务列表、可用算法 |
| POST | `/admin/api/training/jobs` | model.train | 提交训练任务（冻结数据集 + 算法 + 对照评测）；登记的版本永远先是影子 |
| GET | `/admin/api/training/jobs/{jid}` | model.read | 任务详情与日志 |
| GET | `/admin/api/kb/overview` | kb.read | 各库生效检索配置、版本快照、待审核条目数 |
| GET | `/admin/api/kb/evals` | kb.read | 检索评测记录 |
| POST | `/admin/api/kb/eval` | kb.edit | 运行检索评测（留一法，不改配置） |
| GET | `/admin/api/llm/governance` | llm.costs.read | 允许的模型、分层登记、调度策略、Prompt 版本、按模型 / 调度层的成本与质量统计 |

模型（`model`）、检索配置（`kb_config`）、大模型登记（`llm_model`）、Prompt（`prompt`）、分级调度（`llm_dispatch`）的创建、流转、审批、发布都用 `/admin/api/governance/*`。`POST /admin/api/vectors/item/{id}/status` 激活待审核条目时，新增人不能审核自己的条目。

## V2 Batch 6：工作流编排、融合决策与证据、处罚矩阵与执行

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/admin/api/workflows/catalog` | workflow.read | 节点类型、可用能力、表达式算子、已有工作流 |
| POST | `/admin/api/workflows/validate` | workflow.test | 校验规格（强制安全闸门），返回分层 |
| POST | `/admin/api/workflows/run` | workflow.test（live 另需 workflow.live） | 试跑（不执行写、处罚、大模型）；live 只允许生产版本 |
| GET | `/admin/api/workflows/runs` | workflow.read | 运行记录与逐节点追踪 |
| GET | `/admin/api/fusion/overview` | fusion.read | 证据分级、通用原则、场景矩阵、近 30 天统计 |
| GET | `/admin/api/cases/{cid}/decisions` | case.read | 案件的决策记录与当前证据评估 |
| GET | `/admin/api/penalty/overview` | penalty.read | 标准动作库、各规则生效处罚矩阵、开关状态 |
| GET | `/admin/api/executions` | execution.read | 执行记录、执行计划、结果核验 |
| POST | `/admin/api/executions/{eid}/verify` | execution.read | 重新核验执行结果 |

工作流（`workflow`）、场景矩阵（`fusion_matrix`）、处罚矩阵（`penalty_matrix`）的版本管理用 `/admin/api/governance/*`。`POST /admin/api/cases/{cid}/approve` 在人工执行前安全检查未通过时返回 409 和原因。

## V2 Batch 7：审核调度与质检、策略实验、驾驶舱、数据范围与容灾

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/admin/api/review/overview` | review.queue | 审核策略、复核方式、质检类型、纠错候选统计 |
| GET | `/admin/api/review/queue` | review.queue | 智能排序的待审队列（审核员只看分给自己的） |
| GET | `/admin/api/review/cases/{cid}/suggest` | review.assign | 推荐审核员（技能、负载，排除原定案人） |
| POST | `/admin/api/review/auto-assign` | review.assign | 按技能和负载自动分配 |
| GET | `/admin/api/review/cases/{cid}/votes` | case.read | 双人复核意见（盲审时未投票者看不到） |
| GET | `/admin/api/appeals/{cid}/context` | case.read | 申诉原案快照、决策记录、执行记录、需回避的人 |
| GET | `/admin/api/qa/samples` | qa.read | 质检抽检记录与合格率 |
| POST | `/admin/api/qa/sample` | qa.sample | 按六类抽样 |
| POST | `/admin/api/qa/samples/{sid}/judge` | qa.judge | 质检判定（不合格生成纠错候选） |
| GET | `/admin/api/corrections/candidates` | correction.read | 纠错候选 |
| POST | `/admin/api/corrections/candidates/{kid}/promote` | correction.manage（另需 release.submit 和对象类型权限） | 生成生命周期草稿 |
| POST | `/admin/api/corrections/candidates/{kid}/close` | correction.manage | 不采纳 / 已上线后标记采纳 |
| GET | `/admin/api/strategy-experiments` | experiment.read | 策略实验列表 |
| POST | `/admin/api/strategy-experiments` | experiment.run | 运行实验（replay / shadow / ab / canary / production） |
| POST | `/admin/api/strategy-experiments/{eid}/approve` | experiment.approve | 审批实验（创建者不能审批） |
| GET | `/admin/api/golden` | dataset.read | 黄金集列表 |
| POST | `/admin/api/datasets/{did}/golden` | dataset.manage | 设为黄金集（不可取消） |
| GET | `/admin/api/golden/leakage?train=&golden=` | dataset.read | 训练数据与黄金集的泄漏检查 |
| GET | `/admin/api/cockpit` | cockpit.read | 驾驶舱五视图 + 告警 + 指标字典（days / scenario / rule 筛选） |
| GET | `/admin/api/cockpit/trend` | cockpit.read | 本期与上期对比 |
| GET | `/admin/api/cockpit/drill?kind=` | cockpit.read | 指标下钻到案件 |
| GET | `/admin/api/cockpit/alerts` | cockpit.read | 智能告警 |
| GET | `/admin/api/metrics/dictionary` | cockpit.read | 统一指标字典 |
| GET | `/admin/api/scopes` | scope.manage | 账号数据范围 |
| PUT | `/admin/api/scopes/{name}` | scope.manage | 设置 / 取消数据范围 |
| GET | `/admin/api/dr/status` | dr.read | 备份列表、RPO / RTO 目标与实测、演练记录 |
| POST | `/admin/api/dr/backup` | dr.run | 全量备份（不含密钥） |
| POST | `/admin/api/dr/{name}/verify` | dr.run | 哈希校验 |
| POST | `/admin/api/dr/{name}/drill` | dr.run | 恢复演练（临时目录，不碰线上） |

变更的已有接口：

- `POST /admin/api/cases/{cid}/approve` 和 `/dismiss`：审核策略要求双人复核时，返回 `{"ok": true, "pending": {...}}`，表示还需要其他人；同一人重复给意见返回 403；高危升级时，非 admin 返回 403。
- `POST /admin/api/cases/{cid}/appeal`：新增 `outcome`（uphold / partial / revoke / need_evidence）和 `penalty`（部分撤销后的档位）两个字段，原 `accept` 字段仍然可用。原定案人复核返回 403。
- `POST /admin/api/eval/run`：新增 `golden_id` 字段，用于额外在黄金集上评测。

审核策略（`review_policy / default`）的版本管理用 `/admin/api/governance/*`。

## Aris 2026-12-06 七项决策（运维参数、SLA、告警、异地备份）

详见 `BATCH8_DECISIONS.md`。

| 接口 | 权限 | 说明 |
|---|---|---|
| `GET /admin/api/ops/settings` | ops.settings.read | 六项运维参数（review_sla、dr_targets、dr_schedule、dr_offsite、alert_channels、alert_policy）的当前值、默认值、修改人，以及最近的定时任务记录 |
| `PUT /admin/api/ops/settings/{key}` | ops.settings（admin） | body `{"value": {...}}`，只改传入的字段；校验失败返回 400；写审计 |
| `POST /admin/api/review/sla/sweep` | review.assign | 立即执行 SLA 超时升级（只写审计，不改案件状态） |
| `GET /admin/api/alerts/channels` | alert.manage | 通道状态（不回显 Webhook）、告警策略、外发记录、告警状态 |
| `POST /admin/api/alerts/dispatch` | alert.manage | 立即比较告警并按通道配置外发；通道没开启时只记 disabled |
| `POST /admin/api/dr/{name}/offsite` | dr.run | 写异地加密副本；未配置或不可用时返回 400 |
| `POST /admin/api/dr/{name}/offsite/verify` | dr.run | 解密异地副本，核对哈希 |
| `POST /admin/api/dr/{name}/offsite/drill` | dr.run | 从异地加密副本做恢复演练（临时目录，不碰线上数据） |

接口变化：

- `GET /admin/api/dr/status`：
  - `targets` 默认是 1 小时和 120 分钟；
  - `meets` 含 rpo、rto、schedule、offsite 四项，没有数据时是 false（以前是 null）；
  - 新增 `compliant`、`gaps`、`schedule`、`offsite` 四个字段。
- `GET /admin/api/review/queue` 的每一项新增以下字段（`waited_h`、`sla_h`、`remaining_h` 保留，按处理时限计算）：
  - SLA：`risk_cn`、`response_min`、`handle_min`、`waited_min`、`responded_at`；
  - 超时与升级：`response_overdue`、`handle_overdue`、`escalate`；
  - 强制双审原因：`forced`。
- `GET /admin/api/review/queue` 返回的 `policy` 不再有 `sla_hours`，改为 `sla`。审核策略里写 `sla_hours` 或关闭强制双审会返回 400。
- `POST /admin/api/cases/{cid}/appeal`：重处罚申诉要两人独立给出一致意见，第一人返回 `{"ok": true, "pending": {...}}`；原定案人返回 403。
- 转生产（`/admin/api/governance/objects/{id}/transition`，to=production）：八项发布校验任何一项不通过返回 400，并给出未通过的项。

## V2.1：业务平台接入（`/v1`）与平台管理

说明见 [V21_PLATFORM.md](V21_PLATFORM.md)、[INTEGRATION.md](INTEGRATION.md)。

### 业务平台调用的接口（`/v1`）

鉴权头三个都必填：

- `X-CA-Platform`：平台 ID；
- `X-CA-Timestamp`：Unix 秒，和服务器相差不能超过 300 秒；
- `X-CA-Signature`：`hex(HMAC-SHA256(events_secret, "<时间戳>.<方法> <路径>\n<原始请求体>"))`。路径含查询串；GET 的请求体是空字符串。

限制：请求体不超过 256 KB；每个平台每分钟最多 600 次。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/events` | 推送一个事件 `{"event_id", "type", "data"}`。type 可以是 `user.upsert`、`content.upsert`、`message.upsert`、`report.created`、`appeal.created`。同一个 event_id 重复推送：内容相同返回第一次的结果，内容不同返回 409。签名错误、时间戳过期、平台不存在或已停用都返回 401（不区分原因）；超过大小返回 413 |
| GET | `/v1/cases/{no}` | 查询本平台的案件状态和处理建议。别的平台的案件返回 404 |
| GET | `/v1/outbox` | 拉取待接收的回推消息（不填回调地址的平台用） |
| POST | `/v1/outbox/ack` | `{"ids": [...]}` 确认已收到 |

回调：配置了 `callback_url` 的平台会收到 POST 请求。签名头和上面一样，签名内容是 `"<时间戳>.<原始请求体>"`。消息类型有 `case.recommendation`、`case.status`、`user.notify`，每条都带 `external_write=false`。

### 终端用户

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/login` | 新增 `{"platform_token": "pt1...."}`，用平台签发的令牌登录（最长 24 小时）。微信登录（`code`）不变；开发环境的设备登录不变 |

### 后台

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/admin/api/platforms` | platform.read | 平台列表（含每个平台的案件数、用户数）、可用的登录方式、回推统计 |
| POST | `/admin/api/platforms` | platform.manage | 新建 `{id, name, callback_url?, adapter?}`，响应里的两把密钥只出现这一次 |
| POST | `/admin/api/platforms/{pid}` | platform.manage | 修改 name、status、callback_url、adapter、config。默认平台不能停用 |
| POST | `/admin/api/platforms/{pid}/rotate` | platform.manage | 轮换密钥，旧密钥立即失效 |
| POST | `/admin/api/platforms/{pid}/sync` | platform.manage | 只读拉取平台立即拉一次 |
| GET | `/admin/api/platforms/outbox` | platform.read | 回推记录，可按 `platform`、`status` 筛选 |
| POST | `/admin/api/platforms/outbox/{oid}/retry` | platform.manage | 重新投递已放弃的消息 |
| POST | `/admin/api/platforms/{pid}/lookup` | platform.manage | V2.2 设置实时回查 `{"lookup": {...}}`，格式见 [INTEGRATION.md](INTEGRATION.md)「实时回查」。`{}` 表示关闭 |
| GET | `/admin/api/platforms/lookup-calls` | platform.read | V2.2 实时回查记录，可按 `platform` 筛选；V2.2.1 起附带 `agreement`（平台规则引擎与人工结论的一致率） |

platform.read 授予 admin、ops、governance_lead、auditor；platform.manage 只授予 admin。

被数据范围限定了平台的员工，只能访问已经做了平台过滤的接口，其他接口一律返回 403。

带 `platform` 参数的接口：风险资产列表和导出、向量条目列表、标注导出、风险事件、审核队列（这些接口都在白名单里）。

### 首次配置与演示

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/setup` | 首次配置页面。只在没有任何后台口令时开放，只允许本机访问 |
| GET | `/setup/api/status` | 配置状态 |
| POST | `/setup/api/complete` | 提交配置 `{code, admin_password, app_env, ...}`。连续 5 次错误后配置码作废并重新生成 |
| GET | `/demo` `/demo-login/{admin\|reviewer}` | 只在演示模式（DEMO_MODE=1）下存在 |
| GET | `/health` | 新增 `version`、`demo`、`setup_required` |
