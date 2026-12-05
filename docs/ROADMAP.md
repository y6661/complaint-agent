# 路线图

## 已完成（V1.0，2026-12-05）

V0.3–V1.0 全部阶段，详见 [CHANGELOG](../CHANGELOG.md)。当前状态：规则层生效；模型、检索、融合矩阵是影子；所有处罚人工确认。

## 下一步（按依赖顺序，都需要你拍板）

| 顺序 | 事项 | 需要你 |
|---|---|---|
| 1 | 接入真实论坛数据，双人标注 ≥ 500 条 | 提供数据 / 安排标注 |
| 2 | LLM 指标测试（准确率、时延、单次成本） | 同意费用 |
| 3 | 安装句向量模型、sklearn/LightGBM，用真实数据重训 | 同意下载依赖和模型 |
| 4 | 真实数据回放：影子路径（joint / vector_assist / ml_assist）逐条评估 | 看报告决定哪条转正 |
| 5 | 开启轻处罚自动执行（`mode=auto_light`，限定场景） | 明确同意 |
| 6 | 生产化：PostgreSQL、SSO、HTTPS、监控、灰度 | 提供环境 |

## 断点与恢复

- 代码：GitHub `main` 分支即最新；本地 `server/data/` 不在仓库里（数据库、样本、评测明细、模型），换机器需要单独拷贝。
- 评测：`eval.bat 样本.jsonl --name 名字 --resume` 可续跑中断的评测；`--replay 旧结果.jsonl` 只重跑规则层、不花钱。
- 模型：`python -m tools.train_content data/samples/samples.jsonl` 重新训练并登记为影子。
- 测试：`test.bat` 跑全部四套。
