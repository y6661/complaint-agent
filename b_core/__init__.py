"""B 调查内核：不认识任何平台的举报调查 Agent。

平台只通过插口接进来（见 ports.py）：
- 证据插口 EvidenceSource：本案能查哪些对象、每个对象的原文和计数信号。每个平台一个适配器。
- 知识插口 RuleBook（规则库 + 审核口径）、PrecedentStore（判例库）、PlatformCases（平台已有的相似案例库）。
- 模型插口 Planner：给一轮上下文，返回一轮动作。
内核负责调查流程（快判 / 深挖 / 收尾）、提示词、本案对象别名和越界检查、引文核对、轮数和费用上限。
内核只读、不执行任何处罚，结论交给调用方（动作插口在第 ③ 步加入）。

推理引擎目前仍在 research/plan_b（纯标准库），内核通过 b_core.engine 引用它；第 ③ 步再整体搬进来。
用法：

    from b_core import CaseInput, investigate
    report = investigate(case, evidence=..., rules=..., planner=..., precedents=None, platform_cases=None)
"""
from .investigator import MAX_IDLE, MAX_OBJECTS, PREFETCH, BACKGROUND, ROLES, ROUNDS, investigate, normalize
from .ports import CaseInput, EvidenceSource, PlatformCases, PrecedentStore, RuleBook
from .prompt import TOOL_SIGNALS, system_prompt

__all__ = ["CaseInput", "EvidenceSource", "RuleBook", "PrecedentStore", "PlatformCases", "investigate", "normalize",
           "system_prompt", "TOOL_SIGNALS", "PREFETCH", "BACKGROUND", "ROLES", "ROUNDS", "MAX_IDLE", "MAX_OBJECTS"]
