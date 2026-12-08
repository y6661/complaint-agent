# 联合版接入与生产配套

以下能力按部署显式配置。现有论坛治理流程和人工处置授权继续适用。默认不会发告警、调用身份平台或识别案件图片。

## 平台只读接入与回推验收

1. 平台方在测试环境提供只读的 `GET {base_url}/events` 和接收建议的 HTTPS 回调。按 [接入指南](INTEGRATION.md) 创建测试平台，设置轮换后的事件密钥、拉取令牌所在的环境变量及回调地址。两边使用测试租户和脱敏样本。
2. 可以在后台「业务平台」手动拉取。记录退避前后的游标和事件 ID。临时错误（408、429、5xx）保留当前页游标，重试用原事件 ID，已处理事件会幂等跳过。永久拒收留痕并继续。
3. 由人工处理测试案件。在平台回调侧验证租户、时间戳和正文签名，持久化回执再返回 2xx。相同投递 ID 应返回 2xx；同一投递 ID 对应不同正文时拒绝。参考接收器见 [callback_inbox.py](../examples/generic-platform/callback_inbox.py)。
4. 测试「平台已保存回执但首个响应失败」和「撤回后迟到的旧建议」。参考接收器按投递 ID 保留最新案件状态，避免旧建议覆盖撤回。长期生产接入需确认发送端数据恢复后投递 ID 不会重新使用。
5. 回推是供平台复核的建议与状态，保持 `external_write=false`。实际隐藏、禁言、封号和恢复由平台自身的授权流程处理。接外部写接口需另行明确操作契约、授权、撤回和审计规则。

本仓库有基于实际本机 HTTP 的离线验收，覆盖拉取、临时重试、人工确认、签名回调、重复回调和撤回。真实平台还需提供测试环境和接入配置。

## 后台企业单点登录

在进行安装或升级的联合版环境中，按需安装 `server/requirements-platform-ops.txt`。如只启用一项，可以只安装对应包（OIDC 用 PyJWT 的 crypto 扩展，OCR 用 Pillow）。这些包没有加入核心安装包。

OIDC 使用授权码、PKCE S256、state、nonce 和 RS256 签名校验。当前支持 `client_secret_basic` 认证的机密客户端。

| 环境变量 | 内容 |
|---|---|
| `STAFF_OIDC_ENABLED` | 设为 `1` 启用 |
| `STAFF_OIDC_ISSUER` | 企业 IdP 的精确 issuer |
| `STAFF_OIDC_AUTHORIZATION_URL`、`STAFF_OIDC_TOKEN_URL`、`STAFF_OIDC_JWKS_URL` | 企业 IdP 提供的 HTTPS 端点 |
| `STAFF_OIDC_CLIENT_ID`、`STAFF_OIDC_CLIENT_SECRET` | 测试或生产应用注册颁发的配置 |
| `STAFF_OIDC_REDIRECT_URI` | 已登记的 HTTPS 回调地址，路径为 `/admin/sso/callback` |
| `STAFF_OIDC_BINDINGS` | IdP 的 `sub` 到既有员工名的 JSON 映射，例如 `{"directory-subject":"reviewer-name"}` |

先在已有员工配置里为人员分配角色，再登记绑定。角色、案件权限和二次口令确认沿用原后台。停用 SSO 或撤销员工的 IdP 绑定会使其 SSO 会话失效。反向代理和应用访问日志应省略 SSO 回调的查询参数，避免记录一次性授权码和 state。保留本地应急管理员登录。

## 邮件告警

在运维参数 `alert_channels.email` 配置 `{"enabled":true,"min_level":"warning"}`。SMTP 设置从部署环境变量读取：

- `ALERT_SMTP_HOST`、`ALERT_SMTP_PORT`、`ALERT_SMTP_TLS`。TLS 模式为 `starttls`（默认端口 587）或 `implicit`（默认端口 465）。
- `ALERT_SMTP_FROM`、`ALERT_SMTP_TO`。使用单独的告警邮箱和逗号分隔的固定收件地址。
- SMTP 要求认证时同时配置 `ALERT_SMTP_USERNAME`、`ALERT_SMTP_PASSWORD`。

邮件沿用脱敏、分级、限频和恢复机制。发送记录不包含认证配置。企业微信和异地加密备份继续使用原配置；短信没有供应商适配，本次交付的替代告警通道是 SMTP 邮件。

## 审核图片识别

PDF、动图与超限图片请在受控环境处理。当前案件页面支持审核员手动上传 PNG/JPEG 并查看 OCR 文本，限制单帧、5 MB、800 万像素和 10 秒。本地运行 Tesseract，识别内容不进入审核模型或自动处罚链路；系统只记录识别动作，识别文本与图片不会自动存入案件。审核员仍需对照原图核验。

- 安装部署环境对应的 Tesseract 和所需语言包。然后配置 `CASE_OCR_ENABLED=1`。
- `CASE_OCR_EXECUTABLE` 默认是 `tesseract`，可配置成安装的可执行文件路径。 `CASE_OCR_LANGUAGES` 默认是 `eng`，已安装简体中文语言包时可配置为 `chi_sim+eng`。
- 平台文件安全与租户访问控制沿用正式部署规范，案件图片只在有案件权限的后台页面读取并送入当前实例的识别进程。

## 回归命令

从联合版仓库根目录运行：

```text
python -m unittest server.tests.test_platform_operations -q
python -m unittest server.tests.test_plan_ab -q
```

专项测试用真实本机 HTTP、签名的模拟 IdP 令牌、模拟 SMTP 传输和本地英文 OCR。部署后的企业 IdP、邮箱、中文 OCR、浏览器点击操作以及第三方业务平台联调分别实测。
