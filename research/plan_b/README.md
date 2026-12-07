# Plan B · 开放观察与自适应调查实验（v0.1）

用户授权：方案 B 独立实现，不修改现有代码。基线 main `6a85f36d23cc7e755892aabdc8762b756ced4157`。
不接入 FastAPI、DB、规则、工作流、生产配置或处罚链路，不发起模型请求；仅在研究分支运行。

## 原理与取舍

- 既有 investigator.py 按场景取证；现有 capabilities.py 支持 read/llm/write/punish，正式接入仍需独立授权、Scope、RBAC、平台过滤和安全闸门。此实验不直接调用这些能力（连导入也没有）。
- 输入是一份已经授权且脱敏的单租户四组离线快照：发现集前/后、复核集前/后。举报理由不能自动成为已证实事实。允许字段由数据提供者批准，算法不预设诈骗、恶意举报、产品变更等原因。
- 独立开放观察：比较任意获准类别字段的分布；缺失值也是类别；自动生成可检验预测。每组字段保留一个最显著候选，减少同一字段的近义重复。输入假设仅占最多四分之一预算；它不是观察的前提。
- 假设状态：replicated_association（同向达到效应门槛）、not_replicated（未复现，并非证明因果被证伪）、insufficient（样本不足）。保存两批计数、比例差、来源与预算轨迹。
- 重构：单字段阶段无复现关联时，进入双字段交互空间；有复现关联时，仍探索未覆盖记录。剩余记录仅用于排序，不改变比较总体；记录覆盖不是因果归因。
- 停止：不重复同一候选，扫描未探索字段，最多 200 个预算单位。搜索空间耗尽或预算不足即停止。无复现候选输出 UNKNOWN；即使存在复现关联，root_cause_status 仍是 UNKNOWN、必须人工复核。
- 默认 max_ops=40、min_rows=20、min_group=5、min_effect=0.20（比例差20个百分点），均是实验参数，不是生产门槛。每次字段集合扫描或候选复核计一个操作；不是 Token/延时/真实工具调用计量。每组最多5000行、最多12个字段、发现集组合类别超过32则跳过。没有付费调用、网络访问、生产写入或外部处罚。

## 运行

在仓库根目录，Python 3.10+（标准库，不安装依赖）：

```sh
python -m research.plan_b --demo
python -m research.plan_b --all-fail
python -m unittest research.plan_b.test_engine -v
python -m research.plan_b --snapshot /path/to/redacted.json --max-ops 60 --min-effect 0.15
```

输入 JSON 结构（仅示意，样本太少会弃权）：

```json
{"platform_id":"demo","allowed_fields":["channel","version"],"before":[{"id":"b1","platform_id":"demo","fields":{"channel":"web","version":"v1"}}],"after":[],"holdout_before":[],"holdout_after":[]}
```

四组样本 ID 全局不可重复，行平台必须一致；仅接受批准字段中的短类别代码或缺失。未批准字段不参与计算。调用方负责真正的权限校验、时间切分、账号/实体分组、脱敏及快照完整性；不能把这层平台字段校验当作真实 RBAC。不要提交真实数据、个人标识、密钥或报告原文。不要在生产环境调用。

Python 接口 `investigate(snapshot, hints=[{"fields":["channel"],"values":["web"]}])` 可比较输入假设与动态发现的假设。报告包含 discovery/holdout 比例差、扫描覆盖、未扫描/跳过项、预算、未覆盖记录、重构轨迹和 UNKNOWN。CLI 结果写 stdout；没有默认文件写入。

## 验收与下一阶段

内置合成案例：x、y 单字段比例不变，但联合分布变化；bait 在发现集出现虚假变化，在复核集不复现。方案 B 应在失败后发现此前未指定的 x+y 关联；另一个案例所有关联未复现，必须弃权。测试也覆盖预算、租户、样本重叠、未经授权字段、样本不足、重复假设、高基数和不修改输入。

限制：这是**数据驱动研究 MVP，不是通用发散智能或完整生产 Agent**。目前只做单/双类别变量分布发现，没有外部动态工具调用、真实 LLM、数值/图/时序探索、因果干预、自动学习、成本估计；同一复核集多次探索会引入选择偏差，不能称作独立的最终效果评测。完整评估需冻结未见终测集、控制多重比较、使用真实业务暴露分母并核验数据采集过程；与现有 Agent、增强 Prompt、动态假设搜索、开放观察四组在相同预算和权限下比较。不得据此开启自动处罚或替代人工判断。

决策记录：先采用标准库离线原型，避免修改既有任何文件和引入费用。只有独立真实数据评估及权限验收通过、获得用户授权，才考虑设计只读适配器并接入影子工作流。现有主线所有配置原样保留。

## B1–B6 研究开发

B0 的旧入口仍可运行。新增入口和当前验收记录见 [开发与验收](DEVELOPMENT.md)。

```sh
python -m research.plan_b --adaptive-demo
python -m research.plan_b --evaluate
python -m unittest research.plan_b.test_engine research.plan_b.test_adaptive -v
```

使用离线数据时，`--event` 接收合成或已依法授权脱敏的快照，`--scope` 从单独文件读取范围。两个文件的结构见 [开发与验收](DEVELOPMENT.md#输入契约)。这套入口仅用于本地研究。影子适配器仅生成脱敏交接草稿，在模拟环境默认关闭。


## 语义调查与问题修订

研究分支提供根据当前证据生成与调度调查任务的独立入口。运行 `python -m research.plan_b --cognitive-demo` 查看独立观察、反证与问题重构的离线反馈模拟，运行 `python -m research.plan_b --evaluate-cognition` 查看冻结场景的消融。接口约束及结果见 [开发与验收](DEVELOPMENT.md#认知调查闭环)。

联合版模型路由与独立分发共用本目录。服务启动、授权与下载见 [交付说明](https://github.com/y6661/complaint-agent/blob/research/plan-ab-distribution/distribution/README.md)。
