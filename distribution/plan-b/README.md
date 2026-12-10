# Complaint Agent 方案 B 独立版

方案 B 是开放式调查引擎：从已授权、已脱敏的数据出发，自己提出可检验的假设，调用获准的只读观察工具，记录支持和反证，证据不够时回答“未知”，交给人工复核。需要 Python 3.10 或以上版本，只用 Python 标准库。

## 快速体验

Windows 解压后双击 `run-b.bat`。Windows、macOS、Linux 都能在解压目录执行：

```sh
python -m research.plan_b --cognitive-demo
python -m research.plan_b --evaluate-cognition
python -m unittest research.plan_b.test_engine research.plan_b.test_adaptive research.plan_b.test_reasoning research.plan_b.test_cognition -v
```

演示使用离线模拟回调，不调用付费模型。本包的 `research/plan_b` 和主线 `main` 完全一致（V2.2.0），48 项专项测试通过。

## 离线快照调查

```sh
python -m research.plan_b --event alert-and-snapshot.json --scope approved-scope.json --journal reviews.sqlite
```

输入格式见 `research/plan_b/DEVELOPMENT.md` 的“输入契约”。`--scope` 由可信的离线操作者提供；`--journal` 保留前后版本和证据。

## 和完整服务的关系

本包只有调查引擎本身。把 B 接到举报案件上（读取案件、帖子、私信、历史处罚，和 A 研判 Agent 对比）的适配层在完整服务里：`server/app/agent_b.py`，用 `start-ab.bat`（或环境变量 `AGENT_B_SHADOW=1`）开启影子运行。

2026-12-10 在 300 条合成举报上和 A 对比：B 正确率 74%（A 75%），不漏判、错判 2 条（A 漏 2、错 5），难案 83%（A 72%），但一半案件回答“拿不准”，每案费用约是 A 的 3 倍。完整报告见主仓库 `eval/agent-b/`。

报告里的关联需要人工复核；B 不做自动处罚，也不写外部系统。
