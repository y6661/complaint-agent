# 安全说明

## 鉴权与权限

V2.0 Batch 1 当前行为以 [Batch 1 安全说明](BATCH1_SECURITY.md) 为准。下文保留 V1.1 交接基线。

- 后台口令：`ADMIN_TOKEN`（管理员）+ `STAFF_TOKENS`（`名字:角色:口令`，逗号分隔）。口令只放 `server/.env`，该文件在 `.gitignore` 里。
- 7 种角色：admin、reviewer（审核员）、labeler（标注员）、rule_manager（规则管理）、model_manager（模型管理）、ops（运维）、auditor（审计）。权限表见 `app/rbac.py`，也可用 `GET /admin/api/roles` 查看。
- 关键约束：
  - 重处罚、撤销处罚只有 admin；
  - 风险资产不能自己审核自己提交的；标注仲裁人不能是初标人；
  - 审计日志只有 admin / auditor / ops 能看；
  - 标注数据导出只有 admin / model_manager，导出内容经过 PII 脱敏。
- 案件和配置的写操作记审计（操作人、动作、对象、明细）。

## 数据与隐私

- 入向量库、导出标注集前做 PII 脱敏（手机号、证件号、邮箱、微信/QQ 号）。
- 原文作为证据存在案件里。本地评测明细（`data/eval/runs/*/report.md`）会列判错样本原文，只在本机，不进 Git；仓库里的报告只含汇总数字。
- `server/data/`（数据库、样本、评测明细、模型）不进 Git。
- LLM 调用只发送研判需要的字段；提示词里对用户内容做了注入隔离，命中注入特征的案件禁止自动驳回并转人工。

## 自动动作的保险

- 统一复核闸门：阻断级复核项失败、全局暂停、重处罚、每人每日自动上限（默认 3）、高风险/保护/注入时禁止自动驳回。
- 全局暂停开关：后台「运维」页或 `POST /admin/api/ops/pause`，立即停止所有自动处罚和自动驳回。
- 执行幂等 + 补偿：同一案件同一动作只执行一次；任一步失败逆序回滚。
- **自动处罚授权（V1.1）**：`auto_punish_authorized` 默认 false，只有管理员能改（修改写审计）。它在统一复核闸门里检查，与 `mode` 是两道独立的锁：两者都放开（授权=true 且 mode=auto_light）才可能自动处罚，而且仍只限轻处罚、已开放的场景、复核全部通过。
- 默认配置 `mode=human_confirm_all` + `auto_punish_authorized=false`：所有处罚人工确认，没有启用真实自动处罚。

## 密钥

- DeepSeek 等模型 Key 只放 `server/.env`；代码和文档里没有任何 Key。
- LLM 按用途设日预算，超额直接拒绝调用并转人工。

## 残余风险

1. 口令是静态 Bearer token，存在浏览器 localStorage；上线应换成企业 SSO / 短期会话 + HTTPS + IP 白名单。
2. 没有登录失败限速。
3. `tests/demo_server.py` 的 `/demo-login` 免口令入口只在演示服务器里注册，绝不能用于生产。
4. 备份文件（`data/backups`）未加密。
5. 小程序端会话依赖微信登录态，未做设备指纹。
