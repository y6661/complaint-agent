# 规则与模型迭代手册

## 规则

1. **写规则**：在规则沙箱里从相近规则复制，改条件。可用算子：`eq ne gt gte lt lte in nin truthy falsy contains any_of regex between len_gte exists`；条件可嵌套 `all / any / not`；`requires: ["R3-NEW-ACCOUNT"]` 表示前置规则命中才生效；必须填 `category`（12 类之一）。只能引用特征中心里登记且非泄漏的特征。
2. **试跑**：沙箱看命中数和与人工定案的一致率。样本少于 30 条时数字不可信。
3. **影子上线**：保存规则（新规则自动是影子），观察一到两周的影子命中。
4. **回放实验**：在「评估与实验」把它设为 enforce 跑一次回放，对比误杀率、高危漏放率、自动驳回错误数，三项都不能变差。
5. **转生效**：规则中心改模式；随时可回滚到任一版本。
6. 处罚类规则只能产生「处罚候选」，仍要过十项复核和统一闸门；重处罚永远人工。

## 风险资产

- 来源：人工添加、处罚后自动沉淀（拉黑的号码/域名，默认 180 天过期）、LLM 建议（只进 pending）。
- 每条资产都有命中统计和「被人工确认的精度」；精度低的资产应加例外上下文或停用。

## 模型

1. **准备数据**：后台导出定稿标注（`/labels/export`，已脱敏），或用 `tests/samples*.jsonl` 格式的数据。
2. **训练**：`.venv\Scripts\python -m tools.train_content <数据.jsonl>`。按文本分组划分，自动校准、选阈值、登记为 shadow。
3. **看指标**：模型中心查看 AUC、ECE、阈值下精确率/召回。ECE > 0.1 说明概率不可信。
4. **影子观察**：shadow 版本会在每个案件上推理并记录，不影响结论；融合矩阵记录它会走的路径（`/routing/{cid}`）。
5. **转正条件**：非合成数据训练；真实数据回放中 joint / vector_assist / ml_assist 路径的错误率达标；你同意。然后：模型转 active、`fusion.shadow_signals=false`。
6. **换更强的实现**：`ml.py` 的 `ContentModel` / `TabularModel` 接口保持 `fit / predict_proba / save / load` 即可换成 sklearn 或 LightGBM；向量换句向量模型设 `EMBEDDER=st:<模型路径>`，然后在向量知识库页重建索引。这几项都需要安装依赖或下载模型，要先经你同意。

## 发版检查

- 四套测试全过：`test_v1`、`test_rules_v02`、`test_pipeline`、`test_flow`。
- 回放对比无回退（`python -m tests.metrics_v1 名字=路径 ...`）。
- CHANGELOG 记一条。
