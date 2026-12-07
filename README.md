# Complaint Agent 方案 B 独立版

方案 B 是开放式风险调查工具。它核对预警口径、从授权快照寻找关联、用独立的实体分组复核，输出可回放证据与人工复核材料。需要 Python 3.10 或以上版本，运行只使用 Python 标准库。

## 快速体验

Windows 解压后双击 `run-b.bat`。Windows、macOS、Linux 都能在解压目录执行以下命令。

```sh
python -m research.plan_b --cognitive-demo
python -m research.plan_b --evaluate-cognition
python -m unittest research.plan_b.test_engine research.plan_b.test_adaptive research.plan_b.test_reasoning research.plan_b.test_cognition -v
```

演示展示独立观察、假设被反证和问题重构。独立版与研究分支、联合版共用 `957d1a5` 基线的 `research.plan_b.cognition.investigate_cognitively`。可接入可信模型回调，向回调提供当前证据、待验证假设和工具授权。回调返回一个动作批次，由程序验证并实际调度。真实模型客户端配置见联合版说明。

## 运行统计基线并保存离线报告

```sh
python -m research.plan_b --event alert-and-snapshot.json --scope approved-scope.json --journal reviews.sqlite
```

输入格式见 [输入契约](research/plan_b/DEVELOPMENT.md#输入契约)。`--scope` 由可信的离线操作者提供。收到补证后，可以使用同一案件范围和更新后的快照再次执行，`--journal` 会保留前后版本和证据。

`--proposals` 可选，读取回放的结构化调查动作。动作只允许引用当前调查已登记的证据、调用受控观察目录。

本次同步验证通过 45 项方案 B 专项测试。离线演示使用模拟模型。报告中的关联需要人工复核，聚合统计和未知状态不会触发业务处置。模拟数据结果仅代表离线实验。完整投诉、治理和后台请下载 [方案 A 或联合版](https://github.com/y6661/complaint-agent/blob/research/plan-ab-distribution/distribution/README.md)。
