# 业务平台接入指南（V2.1）

完整示例和 Python SDK 见 [examples/generic-platform/](../examples/generic-platform/README.md)（只用标准库，拿过去就能用）。微信小程序是第一个接入案例，见 [examples/wechat-miniprogram/](../examples/wechat-miniprogram/README.md)。接口细节见 [API.md](API.md) 的「V2.1」一节。

## 接入流程

1. **创建平台**：管理员在后台「系统 → 业务平台」新建，例如平台 ID 填 `acme`。
   - 页面只显示一次两把密钥：`user_token_secret` 和 `events_secret`。请保存到你们服务器的配置里，不要放进前端或 App。
   - 密钥丢失只能「轮换」。轮换后旧密钥立即失效。
2. **推送数据**：你们的后端调用 `POST /v1/events` 推送数据。
   - 鉴权头：`X-CA-Platform`、`X-CA-Timestamp`、`X-CA-Signature`。
   - 签名：`hex(HMAC-SHA256(events_secret, "<时间戳>.<方法> <路径>\n<原始请求体>"))`，时间戳和服务器相差不能超过 300 秒。
   - 事件类型：`user.upsert`、`content.upsert`、`message.upsert`、`report.created`（会建案）、`appeal.created`。
   - 每个事件必须带 `event_id`。同一个 `event_id` 重复推送：内容相同就返回第一次的结果，内容不同返回 409。
   - 单个请求不能超过 256 KB；每个平台每分钟最多 600 次。
3. **终端用户登录（可选）**：如果你们的用户要直接使用 AI 客服，由你们的后端用 `user_token_secret` 签发 `pt1.` 令牌（最长 24 小时），前端调用 `POST /api/login {"platform_token": ...}` 换取会话。平台被停用后，已登录的会话立即失效。
4. **接收结论**，两种方式二选一：
   - 回调：在平台上填写 HTTPS 回调地址，我们会 POST 签名消息。签名是 `HMAC(events_secret, "<时间戳>.<原始请求体>")`，失败后按 1 / 5 / 30 / 120 / 720 分钟退避重试，6 次都失败就放弃，后台可以手动重新投递。
   - 拉取：不填回调地址，由你们定期调用 `GET /v1/outbox` 拉取，再用 `POST /v1/outbox/ack` 确认。
5. **查询案件**：调用 `GET /v1/cases/{案件号}`，只能查到本平台的案件。

## 回推内容

消息类型：

- `case.recommendation`：人工确认处罚后的建议，带规则和处罚档位；
- `case.status`：其他节点的状态变化，包括不予处罚、撤回处罚、证据不足结案、受理申诉、申诉结论、申诉要求补证；
- `user.notify`：给用户的通知文案。

每条消息都带 `external_write=false`。意思是：我们**只给建议，不会调用你们的处罚接口**，执行与否由你们决定。我们这边所有处罚都经过人工确认（自动处罚关闭）。

## 只读拉取（可选）

如果不方便主动推送，可以提供一个只读的事件列表接口，由我们定时拉取：

- 在后台把平台的适配器改成 `http_readonly`，并在 config 里填：
  - `base_url`：必须是 https，不能带查询串；
  - `token_env`：访问令牌所在的**环境变量名**，令牌本身不存进数据库；
  - `poll_minutes`：0 表示只手动拉取；
  - `page_limit`。
- 我们只会发 GET 请求，只访问 `/events` 这一个路径，不跟随重定向。拉到的事件走和推送完全相同的处理逻辑。

## 实时回查（可选，V2.2）

不想把全部用户、内容、私信都推过来时，可以**只推 `report.created`**，研判时用到哪条数据，再实时到你们的只读接口去查哪条。

流程：

1. 收到 `report.created` 时，先查回被举报的内容（以及它的作者、所在帖子）和举报人，再建案。规则引擎初筛照常进行。
2. 规则筛不掉的案件交给大模型研判。大模型自己决定调用哪些工具，比如查用户资料、帖子上下文、双方私信、历史处罚。每个工具在需要时实时调用你们的接口，查到的数据写进本地副本后，再经过「本案范围」检查交给大模型。
3. 大模型**拿不到任何密钥**，也只能查举报双方和相关内容。超出范围的请求直接拒绝；如果已经从你们那边查回来了，也会从本地删掉。

在后台「系统 → 业务平台 → 回查配置」里填写（也可以调用 `POST /admin/api/platforms/{pid}/lookup`）：

```json
{"enabled": true,
 "sources": [
   {"name": "ucenter", "base_url": "https://uc.example.com/ca", "token_env": "ACME_UC_TOKEN", "resources": ["users"]},
   {"name": "content", "base_url": "https://cms.example.com/ca", "token_env": "ACME_CMS_TOKEN", "resources": ["contents", "messages"]}],
 "timeout_s": 8, "max_calls_per_case": 30, "rate_per_minute": 120}
```

- 一个平台可以配 1–5 个数据源。用户中心、内容服务、私信服务如果是分开的，就各配一个，各用各的令牌；只有一个网关就配一个。每种资源只能归一个数据源。
- `token_env` 填的是**环境变量名**。令牌本身放在服务器的环境变量里，不落库，不进审计，也不交给大模型。请求时以 `Authorization: Bearer <令牌>` 发送。
- 填 `{}` 表示关闭回查。

你们需要提供的只读接口（全部是 GET，返回 JSON，字段和 `/v1/events` 里对应的事件相同）：

| 资源 | 路径 | 返回 |
|---|---|---|
| users | `/users/{id}` | `{id, nickname?, joined?, level?}` |
| users | `/users/{id}/contents?since=` | `{items: [内容]}`：该用户最近的帖子和评论 |
| users | `/users/{id}/violations` | `{items: [{rule, penalty, note?, created_at?}]}`：你们自己的历史处罚 |
| contents | `/contents/{id}` | `{id, kind, author, content, created_at?, parent?, board?, title?, edits?: [{content, edited_at}]}` |
| contents | `/contents/{id}/thread` | `{items: [内容]}`：主帖和楼里的评论 |
| messages | `/messages/{id}` | `{id, sender, receiver, content, created_at?}` |
| messages | `/messages?user_a=&user_b=&since=` | `{items: [私信]}`：两个用户之间的私信 |

- 对象不存在时返回 404。每次请求都带 `X-CA-Platform`、`X-CA-Case`（案件号）和 `X-CA-Purpose: investigate` 三个请求头，方便你们做审计和授权。
- 安全限制：只访问上表中的路径，编号做 URL 编码，不跟随重定向，响应不超过 1 MB；必须 https（开发环境允许本机 http）；每个案件最多回查 `max_calls_per_case` 次，每个平台每分钟最多 `rate_per_minute` 次。
- 回查失败或超过次数上限时，研判照常进行：工具退回本地已有的数据，并告诉大模型「数据可能不完整」。
- 你们的历史处罚只作为研判参考，不写入本系统的违规表，也不计入处罚矩阵的违规次数。
- 每次回查都有记录（平台、案件、数据源、接口、对象编号、结果、耗时），在后台「业务平台」页可以查看，接口是 `GET /admin/api/platforms/lookup-calls`。

## 接入平台已有的规则引擎和判例库（可选，V2.2.1）

如果业务平台已经有训练好的规则引擎 / 审核模型和历史判例库（向量库），可以直接接进来，不用把数据搬过来重新训练。
它们作为「实时回查」的两种资源配置，和用户、内容接口一样走只读 GET、各用各的令牌：

| 资源 | 接口 | 返回 |
|---|---|---|
| `rules_engine` | `GET /moderation/contents/{id}`、`GET /moderation/messages/{id}` | `{"decision": "violation｜normal｜uncertain", "labels": [{"label": "threat", "score": 0.98}]}` |
| `similar_cases` | `GET /similar-cases?content_id=&limit=`（私信用 `message_id`） | `{"items": [{"excerpt", "label", "decision", "decided_at", "score"}]}` |

回查配置里加一个 `external` 块：

```json
{"sources": [{"name": "risk", "base_url": "https://risk.example.com/ca", "token_env": "ACME_RISK_TOKEN",
              "resources": ["rules_engine", "similar_cases"]}],
 "external": {"mode": "shadow", "label_map": {"threat": "R-THREAT", "abuse": "R-HARASS"},
              "certain_threshold": 0.95, "clear_threshold": 0.05}}
```

- `label_map`：平台标签对应本系统哪条规则。对不上的标签不会被当成「确定违规」。
- **确定违规**：结论是 violation、最高标签能对上规则、分数 ≥ `certain_threshold`。**确定正常**：结论是 normal、最高分 ≤ `clear_threshold`。其余都是「拿不准」。
- 只在本系统初筛判为「需要研判」时才问平台引擎（本系统自己的硬规则、补证、合并等照旧优先）。

两种模式：

- `shadow`（默认）：只记录平台引擎的结论，案件照常交给大模型研判，大模型也看不到这个结论。后台「业务平台」页会统计它和人工最终结论的一致率。
- `active`（一致率够高后再改）：
  - 确定违规 → 直接转人工确认，预填规则和建议处罚，不调用大模型。**不会自动处罚**。
  - 确定正常 → 作为驳回候选，仍要过十项复核、统一闸门（高风险、临时保护、注入嫌疑都会拦）和驳回置信度线，被拦就交给大模型。
  - 拿不准 → 交给大模型，大模型能看到平台引擎的结论（标注为参考、不是证据），并多一个工具「在平台判例库里找相似案例」。
- 平台引擎或判例库调用失败时，按本系统原有流程继续，不影响结案。

## 数据隔离

- 你们推送的所有编号，存储时都会自动加上「平台:」前缀。所以别的平台用同一个编号也不会冲突。
- 你们的数据只会出现在本平台的检索、研判、风险资产、导出和后台视图里，别的平台看不到。
- 社区规则文档这类公共政策知识，所有平台共用。

详见 [V21_PLATFORM.md](V21_PLATFORM.md) 第 2 节。
