# V2.0 Batch 3：治理底座

对应产品决策 No.001（统一风险事件中心）、No.003（标准接口注册中心）、No.016（平台治理：角色、临时授权、二次验证、职责分离、统一生命周期、变更审计、环境隔离），并为 No.005 / 007 / 009 / 010 / 011 / 012 后续批次提供统一的版本管理底座。

不改主决策流程，不改自动处罚开关（`auto_punish_authorized=false`、`mode=human_confirm_all` 保持不变）。

## 1. 统一版本生命周期（`app/lifecycle.py`）

所有可配置治理对象（`rule`、`rule_tree`、`triage`、`derived_feature`、`workflow`、`fusion_matrix`、`penalty_matrix`、`model`、`prompt`、`llm_model`、`kb_config`、`capability_config`、`golden_set`、`experiment`）共用一套状态机：

```
draft → testing → review →(审批) shadow → canary →(生产发布) production → deprecated → archived
```

- **职责分离**：`review→shadow`（审批，需 `release.approve`）和 `canary→production` / `deprecated→production`（生产发布，需 `release.production`）不能由该版本的创建者操作。
- **自动检查**：进入 `review` 和 `production` 前运行该类对象登记的检查（`register_check`），不通过写入变更审计（result=rejected）并拒绝。规格校验器（`register_validator`）在创建时就运行。
- **灰度**：1–50%，按单元（案件号 / 用户）哈希稳定分流；`resolve(kind, key, unit)` 返回灰度或生产版本。
- **回滚**：当前生产 → 已替换，最近一个已替换版本 → 生产。接口层要求 `release.production` + 二次验证。
- **暂停**：单个对象暂停后 `resolve()` 不返回它，调用方回到内置默认 / 基线。
- **依赖快照**：创建版本时记录依赖对象当时的生产版本号。
- **变更审计** `change_log`：操作者、时间、对象、版本、动作、变更前后、原因、工单、审批记录 ID、结果。

只是版本和状态管理：某类对象的生产版本是否影响线上行为由其消费方决定（后续批次接入）；所有处罚仍经过 `review.gate`；影子版本永远不参与正式处罚。

## 2. 角色与权限（`app/rbac.py`、`app/staff_access.py`）

| 设计角色 | 系统角色 |
|---|---|
| 超级管理员 | `admin` |
| 治理负责人 | `governance_lead`（新增） |
| 策略运营 | `rule_manager` |
| 算法工程师 | `model_manager` |
| 审核员 | `reviewer`（另保留 `labeler` 标注员） |
| 质检人员 | `qa`（新增；质检抽样与纠错闭环在 Batch 7 接入） |
| 运维人员 | `ops` |
| 观察者 | `auditor` |

新增权限点：`release.read/submit/approve/production/pause`、`event.read/manage/patrol`、`capability.read/manage`、`grant.manage`、`changes.read`。

- **临时授权**：管理员给某员工加一个权限点，最长 72 小时，必须写原因，不能给自己，不能临时授予 `release.production`、`grant.manage`、`system.config`。`main.perm()` 同时认角色权限和有效临时授权。
- **二次验证**（`staff_access.step_up`）：生产发布、回滚、临时授权要求重新输入本人口令。
- **环境**：`APP_ENV` 支持 development / test / staging / production。staging 与 production 同样严格（`config.strict()`）；只有 production 的 `config.real_execution()` 为真。目前处罚只作用于内置模拟社区，没有真实论坛写接口；接入真实写接口时必须以 `real_execution()` 为前提（Batch 6 安全闸门检查环境）。

## 3. 接口注册中心（`app/capabilities.py`，No.003）

每个能力登记：名称、标题、说明、输入（类型，`?` 表示可选）、输出、权限点、副作用（read / llm / write / punish）、超时、版本、错误码。

内置 12 个：`content.get`、`message.get`、`user.profile`、`user.violations`、`report.history`、`assets.match`、`features.case`、`ml.infer`、`kb.search`、`llm.investigate`（llm）、`review.enqueue`（write）、`penalty.execute`（punish）。

`invoke()` 的边界：
- 处罚接口只能由系统工作流调用（`ctx.system` 且不是 Agent），并且内部走 `rules.execute(...)`，仍经过统一安全闸门；Agent 和人工接口都不能直接调用。
- 模型调用（有费用）需要显式 `allow_llm`。
- 非系统调用检查权限点；输入按类型校验。
- 只读 / 模型调用放线程池，超时返回 `timeout`；写操作不放线程池（超时后无法安全取消）。
- 每次调用写 `capability_calls`（成功率、耗时统计）。
- 运维配置走生命周期对象 `capability_config`：`enabled`、`timeout_s`（0.1–120）、`on_error`（raise / fallback）、`fallback_value`。

后台只允许试调用只读能力。

## 4. 风险事件中心（`app/events.py`，No.001）

统一字段：编号（EV…）、模式（主动 / 被动）、来源、指纹、对象、事件时间、证据、风险标签、严重程度、状态（open / linked / merged / closed）、关联案件、处理记录。

- 被动：举报、申诉由 `sync_cases()` 幂等同步（不改举报主流程）；人工提交线索。
- 主动：`patrol()` 巡检发帖量异常、跨账号近似重复簇、新内容命中有效黑名单资产。**只生成事件，不建案、不处罚。**
- 指纹去重；支持检索、合并、关联案件、关闭（必须写原因）。

## 5. 后台

新增「治理平台」分组：风险事件中心、版本与发布（含变更审计）、接口注册中心、临时授权。接口见 `docs/API.md`。

## 6. 测试

`tests/test_batch3_governance.py`（16 个用例）：生命周期合法 / 非法流转、职责分离、灰度分流、生产发布替换、回滚、暂停、变更审计字段、检查拦截、依赖快照、临时授权限制与过期、二次验证、接口登记字段完整、处罚接口拒绝 Agent 和人工、模型费用需显式允许、输入校验、超时与降级、停用、后台只能试调用只读能力、事件同步幂等、合并 / 关联 / 关闭、巡检只生成事件、事件接口权限、8 类角色、自动处罚仍关闭。

Batch 1 的 GET 权限矩阵测试扩展覆盖 6 个新 GET 路由和两个新角色。

## 7. 状态说明（Part 7 口径）

| 项 | 状态 |
|---|---|
| 统一生命周期 / 审批 / 灰度 / 回滚 / 暂停 / 审计 | 已实现（底座）；各类对象的消费方在 Batch 4–7 接入 |
| 8 类角色、临时授权、二次验证、职责分离 | 已实现 |
| 数据范围（按场景 / 环境限定权限） | 部分：审核员按分配隔离（Batch 1）；按场景限定在 Batch 7 补 |
| 环境隔离 | 部分：环境区分与严格校验已实现；各环境独立部署由运维保证 |
| 接口注册中心 | 已实现（内置能力）；真实论坛接口未接入 |
| 风险事件中心 | 已实现；主动巡检只用模拟社区数据验证过 |
