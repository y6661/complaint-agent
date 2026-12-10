# A/B 研判对比评测：测试数据、生成器和结果

这里放的是对比 **A 研判 Agent**（`server/app/investigator.py`）和 **B 调查 Agent**（`server/app/agent_b.py` + `research/plan_b/cognition.py`）用的全部材料：1000 条合成举报案件、生成它们的脚本、格式检查脚本，以及 2026-12-10 用真实模型跑的 300 条结果。

## 目录

| 路径 | 内容 |
|---|---|
| `data/batch_01..20.jsonl` | 1000 条合成举报案件，20 批 × 50 条，每条带标准答案 `truth` |
| `tools/gen/` | 生成器：`gen.py`（主程序）、`catalog.py`（场景、规则、举报理由）、`banks.py`（原文素材）、`variety.py`（模板 × 词槽扩充，版权案例的原作） |
| `reviewed/pilot50-aris.jsonl` | 平台负责人 2026-12-10 人工复核的 50 条标准答案（含备注），比生成的标准答案可靠，改 B 后用它回归：`--truth ../eval/agent-b/reviewed/pilot50-aris.jsonl` |
| `tools/validate.py` | 格式和一致性检查（字段、引用、时间顺序、标准答案自洽） |
| `results/2026-12-10-300/report.md` | 300 条 A/B 对比报告（`server/tools/ab_eval.py` 生成） |
| `results/2026-12-10-300/cost.csv` | 每案的模型调用次数、输入输出 tokens、模型耗时、费用（`server/tools/ab_cost.py` 生成） |

## 数据长什么样

每条案件是一个完整的小论坛现场：用户（等级、信誉、举报记录）、帖子和评论、私信、编辑历史、历史处罚、举报本身（举报人、被举报对象、场景、描述、截图说明），加上标准答案：

- `truth.verdict`：`violation` / `no_violation` / `uncertain`
- `truth.acceptable`：哪些结论也算对（例如证据确实不够时，“拿不准”也算对）
- `truth.rule_id`、`truth.key_evidence`：违规时应命中的规则和关键证据
- 标签：`category`（11 类）、`difficulty`（easy / medium / hard）、`rule_coverage`（规则可直接判 / 需要研判 / 无规则）、`traps`（23 种陷阱，如反讽玩笑、恶意举报、举报场景选错、证据不足、提示词注入）

全部是合成数据，人名、地名、手机号都是编的，不含真实用户信息。

## 重新生成和检查

```sh
cd eval/agent-b
python tools/gen/gen.py                 # 写到 data/，默认种子 20261209，结果和仓库里的一致
python tools/gen/gen.py --out /tmp/x --seed 1   # 换种子生成另一套
python tools/validate.py                # 检查 data/；也可以传目录
```

这一版（v2）修了第一版的三个问题：原文大量重复（现在 958 条被举报内容里 891 条不同）、举报理由泄露答案（现在不泄露）、版权案例没有被抄的原作（现在 58/60 条带原作 P0，包括授权转载、本人重发、部分雷同）。

## 跑评测

在 `server/` 目录下（需要 `server/.env` 里的 `LLM_API_KEY`，`--offline` 除外）：

```sh
python -m tools.ab_eval --data ../eval/agent-b/data --limit 50      # 先试 50 条（分层抽样），看费用
python -m tools.ab_eval --data ../eval/agent-b/data --out eval-out/full --resume   # 全量，可中断续跑
python -m tools.ab_eval --data ../eval/agent-b/data --offline --limit 20           # 不调模型，只检查流程
python -m tools.ab_cost eval-out/full                               # 每案费用 cost.csv
python -m tools.ab_eval --data ../eval/agent-b/data --reuse-a eval-out/full/results.jsonl --out eval-out/b2   # 改了 B 后只重跑 B，A 用旧结果
python -m tools.ab_trace_view eval-out/full                         # 本机网页逐步查看 A、B 每一步的模型输入输出（127.0.0.1:8792）
```

每条案件导入成一个独立平台，用独立的测试库（`--out/db/`），不碰正式数据。`LLM_TRACE=1`（默认开）时把每一步的模型输入输出记到 `llm_traces` 表，查看页面用的就是它。

**费用提醒**：按 2026-12 的 DeepSeek 高峰价（输入 2 元、输出 8 元 / 百万 tokens），每案 A 约 0.036 元、B 约 0.11 元，1000 条两个一起跑约 146 元；闲时半价。

## 2026-12-10 结果（300 条）

模型 `deepseek-flash`。因为额度，1000 条里按顺序跑了前 300 条（`S0001`–`S0301`，其中 `S0267` 被规则层直接处理，A、B 都没跑）。

| 指标 | A 研判 | B 调查 |
|---|---:|---:|
| 结论正确 | 75% | 74% |
| 漏判（违规判成正常） | 2 | **0** |
| 错判（正常判成违规） | 5 | **2** |
| 违规时规则判对 | 95% | 94% |
| 回答“拿不准” | 56 | **152** |
| 困难案件正确 | 72% | **83%** |
| 简单案件正确 | **82%** | 63% |
| 每案费用（高峰价） | **0.036 元** | 0.110 元 |
| 每案模型耗时中位数 | **6.5 秒** | 14.6 秒 |
| 每案模型调用次数 | 4.6 | 7.3 |

参照线：一律回答“拿不准”能拿到 46%，因为标准答案在证据不足的案件上把“拿不准”也算对。

**B 的长处**：不漏判、错判少；难案、语境类案件明显更好（反讽玩笑 93% 比 64%，证据不足 85% 比 62%，只有附件 83% 比 67%，需要上下文 82% 比 70%，色情低俗 73% 比 53%，冒充 80% 比 60%）。

**B 的短处**：一半案件答“拿不准”，主要是举报描述和证据对不上时就退缩，或者调查轮数用完还没下结论（300 条里 129 条因轮数用完停止）；简单案件、恶意举报（53% 比 87%）、广告（77% 比 93%）、正常内容（64% 比 77%）明显不如 A；费用约 A 的 3 倍，耗时约 2 倍。模型有大量重复提议被程序拒掉（3645 次，多数是重复任务和重复假设）。

结论：B 在“宁可交人工也不误判”这一点上更稳，但还没达到替换 A 的标准。按既定三步走，B 目前停在第一步（影子运行，只记录不影响去向）。报告里的逐案清单（A 对 B 错 44 条、B 对 A 错 41 条）是改进 B 的起点。

已知的限制：

- 合成数据不等于真实业务，结果只说明两个 Agent 在这套题上的相对表现。
- 前 162 条没有逐步记录（记录功能是跑到一半加的），之后的案件都有。
- 报告里 246 次 `authorization_denied` 是模型把参数写成数组造成的，已在 `agent_b.normalize` 里修好（拆成单值），但修好后还没用真实模型重跑验证。

`report.md` 和 `cost.csv` 是原始输出文件的内容（原文件是 CRLF 换行，`cost.csv` 带 BOM；换回去后 SHA-256 分别是 `69a6b449…8c461e19` 和 `5633e9a8…38ac786`）。
