# Complaint Agent 方案 B 独立版

方案 B 是开放式风险调查工具。它核对预警口径、从授权快照寻找关联、用独立的实体分组复核，输出可回放证据与人工复核材料。需要 Python 3.10 或以上版本，运行只使用 Python 标准库。

## 快速体验

Windows 解压后双击 `run-b.bat`。Windows、macOS、Linux 都能在解压目录执行以下命令。

```sh
python -m research.plan_b --reasoning-demo
python -m research.plan_b --evaluate
python -m unittest research.plan_b.test_engine research.plan_b.test_adaptive research.plan_b.test_reasoning -v
```

回放演示展示假设被反证、修订和请求补证。独立版可以通过 `research.plan_b.reasoning.investigate_with_model` 接入可信模型回调。回调接收当前调查的结构化上下文，并返回一项候选动作。程序执行授权验证。真实模型的集成入口和使用条件见联合版说明。

## 调查已有脱敏快照

```sh
python -m research.plan_b --event alert-and-snapshot.json --scope approved-scope.json --journal reviews.sqlite
```

输入格式见 [输入契约](research/plan_b/DEVELOPMENT.md#输入契约)。`--scope` 由可信的离线操作者提供。收到补证后，可以使用同一案件范围和更新后的快照再次执行，`--journal` 会保留前后版本和证据。

`--proposals` 可选，读取回放的结构化调查动作。动作只允许引用当前调查已登记的证据、调用受控观察目录。

报告中的关联需要人工复核，聚合统计和未知状态不会触发业务处置。模拟数据结果仅代表离线实验。完整投诉、治理和后台请下载 [方案 A 或联合版](https://github.com/y6661/complaint-agent/blob/research/plan-ab-distribution/distribution/README.md)。
