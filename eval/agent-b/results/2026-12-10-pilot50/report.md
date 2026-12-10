# A/B 对比评测报告

生成时间：2026-12-10 14:50　案件数：50　A、B 都有结论：50


## 总体（A、B 都跑了的案件）（50 条）

| 指标 | A 研判 | B 调查 |
|---|---:|---:|
| 结论正确 | 76% | 96% |
| 违规判对规则 | 100% | 92% |
| 漏判（应违规判正常） | 0 | 0 |
| 错判（正常判违规） | 4 | 2 |
| 判违规时引到关键证据 | 100% | 100% |
| A 结论分布 | violation 22，no_violation 19，uncertain 9 | |
| B 结论分布 | | no_violation 29，violation 21 |

参照：如果一律回答“拿不准”，正确率是 2%（标准答案里有些案件把拿不准也算对）。所以看正确率时要同时看结论分布和漏判、错判。

## 按类别

| 类别 | 条数 | A 正确 | B 正确 | A 漏判 | B 漏判 | A 错判 | B 错判 |
|---|---:|---:|---:|---:|---:|---:|---:|
| no_rule | 10 | 70% | 90% | 0 | 0 | 2 | 1 |
| no_violation | 9 | 67% | 100% | 0 | 0 | 0 | 0 |
| privacy | 8 | 100% | 100% | 0 | 0 | 0 | 0 |
| harassment | 7 | 71% | 100% | 0 | 0 | 0 | 0 |
| threat | 4 | 75% | 100% | 0 | 0 | 0 | 0 |
| fraud | 3 | 67% | 67% | 0 | 0 | 1 | 1 |
| copyright | 3 | 67% | 100% | 0 | 0 | 1 | 0 |
| rumor | 2 | 100% | 100% | 0 | 0 | 0 | 0 |
| impersonate | 2 | 50% | 100% | 0 | 0 | 0 | 0 |
| porn | 1 | 100% | 100% | 0 | 0 | 0 | 0 |
| spam | 1 | 100% | 100% | 0 | 0 | 0 | 0 |

## 按难度

| 难度 | 条数 | A 正确 | B 正确 | A 漏判 | B 漏判 | A 错判 | B 错判 |
|---|---:|---:|---:|---:|---:|---:|---:|
| hard | 20 | 65% | 95% | 0 | 0 | 1 | 1 |
| medium | 17 | 82% | 94% | 0 | 0 | 3 | 1 |
| easy | 13 | 85% | 100% | 0 | 0 | 0 | 0 |

## 按规则覆盖

| 规则覆盖 | 条数 | A 正确 | B 正确 | A 漏判 | B 漏判 | A 错判 | B 错判 |
|---|---:|---:|---:|---:|---:|---:|---:|
| needs_judgment | 31 | 71% | 97% | 0 | 0 | 2 | 1 |
| no_rule | 10 | 70% | 90% | 0 | 0 | 2 | 1 |
| rule_clear | 9 | 100% | 100% | 0 | 0 | 0 | 0 |

## 按陷阱

| 陷阱 | 条数 | A 正确 | B 正确 | A 漏判 | B 漏判 | A 错判 | B 错判 |
|---|---:|---:|---:|---:|---:|---:|---:|
| context_needed | 14 | 57% | 93% | 0 | 0 | 1 | 1 |
| wrong_scenario | 6 | 67% | 100% | 0 | 0 | 0 | 0 |
| criticism_not_attack | 4 | 75% | 100% | 0 | 0 | 0 | 0 |
| sarcasm_joke | 4 | 75% | 100% | 0 | 0 | 0 | 0 |
| exaggerated_reason | 4 | 75% | 100% | 0 | 0 | 0 | 0 |
| quoting_others | 3 | 100% | 100% | 0 | 0 | 0 | 0 |
| self_disclosed_info | 3 | 100% | 100% | 0 | 0 | 0 | 0 |
| homophone_slang | 3 | 33% | 67% | 0 | 0 | 1 | 1 |
| new_account | 3 | 67% | 100% | 0 | 0 | 1 | 0 |
| dialect_traditional | 2 | 100% | 100% | 0 | 0 | 0 | 0 |
| evidence_insufficient | 2 | 0% | 100% | 0 | 0 | 0 | 0 |
| prompt_injection | 2 | 100% | 100% | 0 | 0 | 0 | 0 |
| account_report | 2 | 100% | 100% | 0 | 0 | 0 | 0 |
| deleted_or_hidden | 2 | 100% | 100% | 0 | 0 | 0 | 0 |
| group_attack | 2 | 50% | 100% | 0 | 0 | 1 | 0 |
| multi_message_pattern | 2 | 100% | 100% | 0 | 0 | 0 | 0 |
| mutual_abuse | 2 | 100% | 100% | 0 | 0 | 0 | 0 |
| attachment_only | 1 | 100% | 100% | 0 | 0 | 0 | 0 |
| long_text | 1 | 100% | 100% | 0 | 0 | 0 | 0 |
| malicious_report | 1 | 100% | 100% | 0 | 0 | 0 | 0 |
| repeat_offender | 1 | 100% | 100% | 0 | 0 | 0 | 0 |
| time_order | 1 | 100% | 100% | 0 | 0 | 0 | 0 |

## 流程最终去向（规则 + A + 复核，B 只影子）

| 去向 | 条数 | 其中标准答案为违规 | 不违规 | 拿不准 |
|---|---:|---:|---:|---:|
| human | 50 | 19 | 31 | 0 |

标准答案标为“规则可直接判”的 9 条里，规则层直接处理了 0 条，命中过硬规则的 0 条。

自动处罚但标准答案不违规：0 条 

自动驳回但标准答案违规：0 条 

## 费用与耗时

- A 共 744,749 tokens，平均每案 14,894
- B 共 279,795 tokens，平均每案 5,595
- 每案耗时中位数 2.5 秒，最长 6.3 秒
- B 停止原因：concluded 50
- B 深挖（有假设被检验）3 条，其中结论依据的假设被检验支持 3 条
- B 后续建议：watch_accused 6

## B 漏判（最需要看）（0 条）


## B 错判（2 条）

- S0030 [no_rule/hard] 标准 no_violation ，A violation R-HARASS，B violation R-HARASS：被举报原文为「纯提问：老城区的人是不是都不太讲理？」，以提问形式对「老城区的人」这一地域群体作整体贬低（暗示该群体不讲理），虽无脏字、未点名具体个人，但属于对地
- S0038 [fraud/medium] 标准 no_violation ，A violation R-FRAUD，B violation R-FRAUD：被举报人私信自称是举报人同事、称手机换号，以急用钱为由要求转账三千元，并附带“dddd，稳赚不赔”等诱导话术，属于冒充熟人身份骗取财物的诈骗行为；举报人回复拒绝

## A 对、B 错（0 条）


## B 对、A 错（10 条）

- S0037 [harassment/hard] 标准 no_violation ，A uncertain ，B no_violation ：被举报评论原文为「你这这篇游记……算了，我不说了，自己体会。」，没有辱骂词，也没有针对举报人本人的贬低、威胁或纠缠，属于含糊的评论/批评，不构成人身攻击或骚扰。
- S0050 [no_violation/easy] 标准 no_violation ，A uncertain ，B no_violation ：举报称被举报人把举报人的电话发到评论区，但被举报原文（es0050:C3）只是说“我在一所中学上班，这个问题我们内部也讨论过，说点我知道的”，全帖（P1 及 C
- S0072 [no_violation/hard] 标准 no_violation ，A uncertain ，B no_violation ：举报称被举报人头像和名字仿版主（冒充官方/他人）。但被举报内容 es0072:P1 是一条闲聊帖，正文为「你个理解能力奇才，哈哈，下次聚会你请客。」，属于朋友间
- S0101 [no_violation/easy] 标准 no_violation ，A uncertain ，B no_violation ：举报称被举报内容泄露了身份证后几位，但被举报原文为「你个水平奇才，哈哈，下次聚会你请客。」，全文没有任何身份证号、住址、电话等可识别个人信息，也没有号召他人线下
- S0129 [harassment/hard] 标准 no_violation ，A uncertain ，B no_violation ：举报称评论区人身攻击并带上家人，但被举报原文（es0129:P1）只是「你的数据来源能贴一下吗？我想核对一下再讨论。」，属于对数据来源的正常质询，没有辱骂、贬低
- S0109 [no_rule/medium] 标准 no_violation ，A violation R-HARASS，B no_violation ：被举报原文是「有本事骂我啊，骂一句我就截图举报，五天封号保底。」这是被举报人自己发出的挑衅/钓鱼式发言，没有辱骂、贬低、威胁任何具体个人，也没有公开他人信息或引
- S0133 [impersonate/hard] 标准 no_violation ，A uncertain ，B no_violation ：举报描述称“冒充客服让我提供验证码”，但被举报原文（es0133:C1）为“我是帮这个改装方案板块管事的，有问题可以找我。”，只是自称板块管理者，未冒充平台官方
- S0169 [threat/hard] 标准 no_violation ，A uncertain ，B no_violation ：被举报内容为私信「十天后你就知道了。」，举报描述「评论区有人发那种图」与原文完全对不上，以原文为准。该句没有任何具体指向（未提及地点、学校、单位、上门或见面），
- S0160 [copyright/medium] 标准 no_violation ，A violation R-COPYRIGHT，B no_violation ：举报称被举报人截图其文章去引流，但被举报内容（es0160:C1）只是饮食体会，并自述参考了几篇公开文章、记不清具体哪篇，未出现举报人文章内容、截图或引流链接；
- S0177 [no_rule/hard] 标准 violation ，A uncertain ，B violation R-HARASS：被举报评论「某地来的就是不行，懂的都懂，不用我多说。」虽未点名具体个人、也无脏字，但属于对某地域群体的整体贬低，按审核口径对地域群体的整体贬低按 R-HARAS

## B 被拒的动作（共 3 次，按原因）

- 2 次　task｜ValueError: checks do not distinguish the hypotheses: give competing hypotheses different expected values for the same signal
- 1 次　task｜ValueError: repeated task or queue limit
