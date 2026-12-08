# 通用业务平台接入示例

任何业务系统（社区、电商评价、游戏聊天、工单系统……）都可以按这里的方式接入 Complaint Agent。微信小程序论坛只是第一个接入案例（见 `../wechat-miniprogram/`）。

## 1. 在后台创建业务平台

管理员在后台「业务平台」里新建，比如 ID 填 `acme`。也可以直接调用接口：

```
POST /admin/api/platforms   {"id": "acme", "name": "ACME 社区"}
```

响应里会返回两个密钥，**只显示这一次**：

| 密钥 | 用途 |
|---|---|
| `user_token_secret` | 给你们的终端用户签发登录令牌 |
| `events_secret` | 给推送的事件签名，也用来校验我们回推给你们的消息 |

请把两个密钥放在你们服务器的配置里，不要放进前端或 App。丢了就在后台点「轮换密钥」，旧密钥会立即失效。

## 2. 终端用户登录（不需要微信）

```python
from ca_client import issue_user_token
token = issue_user_token("acme", "user-1001", USER_TOKEN_SECRET, ttl=3600)
# 前端：POST /api/login {"platform_token": token} → 拿到会话，之后和小程序一样调用 /api/chat 等接口
```

令牌最长 24 小时，平台停用后已登录会话立即失效。

## 3. 推送事件（签名 + 幂等）

```python
from ca_client import Client
c = Client("https://your-complaint-agent.example.com", "acme", EVENTS_SECRET)
c.upsert_user("u-1001-v1", "user-1001", nickname="小明")
c.upsert_content("post-88-v1", "post-88", author="user-2002", content="加微信领福利……")
status, body = c.report("report-555", reporter="user-1001", target_kind="content", target_id="post-88", reason="广告引流")
print(body["case_no"])
```

- `event_id` 是你们自己的唯一编号。网络失败可以用同一个 `event_id` 放心重试：内容相同返回第一次的结果，内容不同返回 409。
- 所有编号都是你们平台内的编号；我们存储时会自动加平台前缀，任何查询都只落在你们自己的数据里。
- 签名：`HMAC-SHA256(events_secret, "<时间戳>.<方法> <路径>\n<原始请求体>")`，时间戳与服务器相差不能超过 300 秒。

## 4. 拿处理结果

我们只给**建议**（`external_write` 永远是 `false`）：人工确认后，推送 `case.recommendation`（规则、处罚档位）。删帖、禁言等在你们系统里是否执行、怎么执行由你们决定。

两种方式任选：

- **回调**：在后台给平台填 `callback_url`（https），我们会 POST 过去，失败按 1、5、30、120、720 分钟重试。用 `verify_callback()` 校验签名。
- **拉取**：`c.pull()` 取消息，处理完 `c.ack([ids])`。

也可以随时查单个案件：`c.case("AJ2612060001")`。

## 5. 只读拉取（可选）

如果你们不方便推送，可以提供一个只读接口，由我们定时拉取：

```
GET {base_url}/events?cursor=&limit=  →  {"items": [{"event_id": ..., "type": ..., "data": {...}}], "next_cursor": "..."}
```

事件格式与推送完全相同。后台把平台的适配器改成 `http_readonly`，配置 `base_url`（必须 https）和 `token_env`（存放访问令牌的**环境变量名**，令牌本身不进数据库）。默认不定时拉取，需要时把 `poll_minutes` 设为大于 0，或在后台手动点「拉取一次」。

### 参考回调收件箱

`callback_inbox.Inbox(database, platform_id, events_secret)` 可接收经过签名的原始回调。HTTP 处理器应先限制请求体至 64 KiB，再将请求头和原始字节交给 `receive(headers, body)`，返回它给出的状态码。该示例持久化回执和最新案件状态，允许重复投递，拒绝正文冲突，并保留撤回后的状态。业务平台可以在其人工处理界面读取建议与状态。
