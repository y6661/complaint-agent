"""内核的插口定义。内核只依赖这些协议，不 import 任何平台或服务端代码。

一次“观察”（Observation）是一个字典：{"signals": {信号名: 值}, "excerpt": 给模型读的原文}。
signals 是可以被检验的计数 / 是否信号（见 prompt.TOOL_SIGNALS），excerpt 由适配器决定怎么呈现原文，
内核按引擎上限截断，并始终把它当成不可信数据。
适配器只提供数据：范围检查、引文核对、轮数上限都在内核，适配器放宽不了。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol

Observation = dict
Planner = Callable[[dict], dict]


@dataclass(frozen=True)
class CaseInput:
    """一起举报。claim 是举报描述（不可信数据）；hints 是平台初筛给的提示（例如命中的硬规则、疑似注入），可为空。"""
    case_no: str
    platform: str
    scenario: str
    target_kind: str          # content / message / user
    reporter: str = ""
    accused: str = ""
    claim: str = ""
    hints: dict = field(default_factory=dict)


class EvidenceSource(Protocol):
    """证据插口：每个平台一个实现。role 是 "accused" / "reporter"；oid 是平台里的对象编号。"""

    def objects(self) -> list[dict]:
        """本案能查的对象，按展示顺序，已去重、已做范围检查。每项：
        {"kind": "content" | "message", "id", "author_role": accused/reporter/other, "created_at", "is_target", "preview"}"""

    def target(self) -> Observation: ...
    def thread(self) -> Observation: ...
    def content(self, oid: str) -> Observation: ...
    def edit_history(self, oid: str) -> Observation: ...
    def message(self, oid: str) -> Observation: ...
    def profile(self, role: str) -> Observation: ...
    def violations(self, role: str) -> Observation: ...
    def interactions(self) -> Observation: ...
    def user_contents(self, role: str) -> Observation: ...
    def similar(self, oid: str) -> Observation: ...


class RuleBook(Protocol):
    """规则库：规则编号清单、按场景检索规范原文、审核口径。"""

    def rules(self) -> dict:
        """规则编号 → 名称"""

    def topics(self) -> dict:
        """场景 → 关注点（给模型的提示，也是 search_rules 的可选参数）"""

    def search(self, topic: str) -> Observation: ...

    def policy(self) -> str:
        """审核口径正文（拼进系统提示词）"""


class PrecedentStore(Protocol):
    """判例库：人工定过的相似案件。没有判例库时调用方传 None，内核就不给模型这个工具。"""

    def similar(self) -> Observation: ...


class PlatformCases(Protocol):
    """平台已有的相似案例库 / 向量库（只作参考）。"""

    def search(self) -> Observation: ...
