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

## 数据隔离

- 你们推送的所有编号，存储时都会自动加上「平台:」前缀。所以别的平台用同一个编号也不会冲突。
- 你们的数据只会出现在本平台的检索、研判、风险资产、导出和后台视图里，别的平台看不到。
- 社区规则文档这类公共政策知识，所有平台共用。

详见 [V21_PLATFORM.md](V21_PLATFORM.md) 第 2 节。
