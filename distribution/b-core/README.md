# B 调查内核（独立包）

一个不认识任何平台的举报调查 Agent。给它一起举报的证据、你的规则库和审核口径，它会自己提出“可能是怎么回事”，
逐个查证，最后给出 **违规 / 不违规 / 拿不准**，并附上可以逐字核对的原文引用。

- 只要 Python 3.10 及以上，不需要安装任何第三方包。
- 模型用任何 OpenAI 兼容的接口（默认 DeepSeek）。示例案件每条大约 0.01 元。
- 只读：B 不处罚任何人，结论交给你的系统或审核员决定。

## 先试一下

Windows：双击 `run-example.bat`。它会先做一次不花钱的预览，列出 B 能用的工具和开查前预读到的证据。

要用真实模型跑：把 `.env.example` 复制成 `.env`，填上 `LLM_API_KEY`，再双击一次。

命令行：

```
python -m b_core examples/b_core/harass.json --dry-run        # 预览，不调模型
python -m b_core examples/b_core/harass.json --env .env       # 真跑，打印结论和花费
python -m b_core 你的案件.json --env .env --out 报告.json     # 保存完整调查过程
```

## 接你自己的数据

**最简单的方式是写 JSON 案件文件。** 格式见 `b_core/json_case.py` 开头的说明，例子在 `examples/b_core/`。
一个文件里包含这些内容：

- 本案的帖子和私信（谁发的：被举报人、举报人或其他人）；
- 规则编号和规范原文；
- 审核口径，可以单独放在 `policy.md` 里；
- 判例和相似案例（可选）。

**要直接接平台**，就实现 `b_core/ports.py` 里的几个插口：

| 插口 | 提供什么 |
|---|---|
| `EvidenceSource` | 证据：本案对象、原文、计数信号 |
| `RuleBook` | 规则库和审核口径 |
| `PrecedentStore` | 判例库 |
| `PlatformCases` | 已有的相似案例库或向量库 |

然后调用：

```python
from b_core import CaseInput, investigate
report = investigate(case, evidence=..., rules=..., planner=..., precedents=None, platform_cases=None)
print(report["conclusion"])
```

没接的插口，B 就看不到对应的工具。

## 安全底线（在内核里，接入方放宽不了）

- B 只能查本案清单里的对象，查清单外的对象会被拒绝。
- 结论里引用的原话必须逐字出现在它读过的证据里，否则这个结论会被拒。
- 轮数、调用次数和时间都有上限，到了上限必须给结论。
- 举报描述和证据原文都当作不可信数据，里面像指令的文字一律不执行。

## 目录

| 路径 | 内容 |
|---|---|
| `b_core/` | 内核：调查流程、提示词、插口、JSON 接入、命令行、模型调用 |
| `research/plan_b/` | 推理引擎：假设、检验、证据账本、结论核对 |
| `examples/b_core/` | 两个示例案件和示例审核口径 |
