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

## V2 Batch 2：样本、数据集、评测（分支 feat/v2-batch2）

`/admin/api/data/*`、`/admin/api/datasets*`、`/admin/api/evaluations*` 的完整清单、方法和权限见 [BATCH2_DATA.md](BATCH2_DATA.md) 第 9 节。
