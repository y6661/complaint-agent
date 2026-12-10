"""B 调查内核（b_core）的第一个适配器：本系统内置的论坛数据 + 外部平台实时回查。

内核只认插口（b_core/ports.py）；这里把服务端已有的只读工具（investigator_tools.run_tool，受本案 Scope 限制）、
社区数据（community）、规则配置、判例库（vectors）接上去。2026-12 从 agent_b.py 原样搬来，行为不变。
"""
from __future__ import annotations

from b_core import CaseInput

from . import community as cm
from . import db, investigator, investigator_tools as tools_impl
from .policy import JUDGE_POLICY

MAX_OBJECTS = 60  # 和内核一致：每类最多几个对象（帖子楼层计数按这个上限算）


def case_input(case: dict) -> CaseInput:
    pre = case.get("prescreen") or {}
    return CaseInput(case_no=case["no"], platform=case.get("platform_id") or "default", scenario=case.get("scenario") or "",
                     target_kind=case.get("target_kind"), reporter=case.get("reporter") or "",
                     accused=case.get("accused") or "", claim=case.get("reason") or "",
                     hints={k: v for k, v in pre.items() if k in ("hard_hits", "injection_suspect")})


def _read(name: str, args: dict, scope) -> str:
    res = tools_impl.run_tool(name, args, scope)
    if res == tools_impl.DENIED:
        raise PermissionError("outside case scope")
    return res


class ForumEvidence:
    """证据插口：本系统社区库；外部平台接了实时回查时，先把本案上下文拉到本地再读。"""

    def __init__(self, case: dict, scope):
        self.case, self.scope = case, scope
        self.who = {"accused": case.get("accused"), "reporter": case.get("reporter")}
        self._objects: list[dict] | None = None

    def role(self, user: str) -> str:
        if user and user == self.case.get("accused"):
            return "accused"
        if user and user == self.case.get("reporter"):
            return "reporter"
        return "other"

    def objects(self) -> list[dict]:
        if self._objects is None:
            self._objects = self._list()
        return self._objects

    def _list(self) -> list[dict]:
        case, scope = self.case, self.scope
        if scope.lookup:  # 外部平台按需回查：先把上下文拉到本地，再列清单
            for name, args in (("get_thread", {}), ("get_interactions", {"user_a": case["accused"], "user_b": case["reporter"]})):
                if case.get("accused") and case.get("reporter") or name == "get_thread":
                    tools_impl.run_tool(name, args, scope)
            for u in (case.get("accused"), case.get("reporter")):
                if u:
                    tools_impl.run_tool("get_user_contents", {"username": u}, scope)
        contents, messages = [], []
        if scope.kind == "content" and scope.target:
            contents.append(scope.target)
            t = cm.get_content(scope.target)
            if t:
                root = cm.get_content(t.get("parent_id") or "") or t
                contents.append(root["id"])
                contents += [r["id"] for r in db.q("SELECT id FROM c_posts WHERE parent_id=? ORDER BY created_at, id", (root["id"],))]
        if scope.kind == "message" and scope.target:
            messages.append(scope.target)
        users = [u for u in (case.get("accused"), case.get("reporter")) if u]
        for u in users:
            contents += [c["id"] for c in cm.user_contents(u, 40)]
        if len(users) == 2:
            it = cm.interactions(*users)
            contents += [c["id"] for c in it["comments"]]
            messages += [m["id"] for m in it["messages"]]
        out = []
        for kind, ids, getter, ok in (("content", contents, cm.get_content, scope.content_ok),
                                      ("message", messages, cm.get_message, scope.message_ok)):
            n = 0
            for oid in dict.fromkeys(ids):
                obj = getter(oid)
                if not ok(obj) or n >= MAX_OBJECTS:
                    continue
                n += 1
                author = obj.get("author") if kind == "content" else obj.get("sender")
                out.append({"kind": kind, "id": obj["id"], "author_role": self.role(author),
                            "created_at": obj.get("created_at"), "is_target": obj["id"] == scope.target,
                            "preview": (obj.get("content") or "")[:40]})
        return out

    def _content_signals(self, c):
        return {"found": True, "author_role": self.role(c["author"]), "edited": bool(cm.edit_history(c["id"])),
                "hidden": bool(c.get("hidden"))}

    def target(self):
        scope, case = self.scope, self.case
        if scope.kind == "content":
            text, c = _read("get_content", {"id": scope.target}, scope), cm.get_content(scope.target)
            return {"signals": self._content_signals(c) if c else {"found": False}, "excerpt": text}
        if scope.kind == "message":
            text, m = _read("get_message", {"id": scope.target}, scope), cm.get_message(scope.target)
            return {"signals": {"found": bool(m), "sender_role": self.role(m["sender"]) if m else None}, "excerpt": text}
        text = _read("get_user_profile", {"username": case.get("accused") or ""}, scope)
        if case.get("accused"):  # 举报对象是账号：把他在本案范围内发过的内容一起读出来，否则第一轮看不到被举报的发言
            text += "\n" + _read("get_user_contents", {"username": case["accused"]}, scope)
        return {"signals": {"found": True}, "excerpt": text}

    def content(self, oid):
        return {"signals": self._content_signals(cm.get_content(oid)), "excerpt": _read("get_content", {"id": oid}, self.scope)}

    def thread(self):
        text = _read("get_thread", {}, self.scope)
        rows = [o for o in self.objects() if o["kind"] == "content"]
        return {"signals": {"found": self.scope.kind == "content", "posts": len(rows),
                            "accused_posts": sum(o["author_role"] == "accused" for o in rows)}, "excerpt": text}

    def edit_history(self, oid):
        return {"signals": {"found": True, "versions": len(cm.edit_history(oid)) + 1},
                "excerpt": _read("get_edit_history", {"id": oid}, self.scope)}

    def message(self, oid):
        m = cm.get_message(oid)
        return {"signals": {"found": True, "sender_role": self.role(m["sender"])},
                "excerpt": _read("get_message", {"id": m["id"]}, self.scope)}

    def profile(self, role):
        u = cm.get_user(self.who[role]) or {}
        return {"signals": {"found": bool(u), "level": u.get("level"), "credibility": u.get("credibility")},
                "excerpt": _read("get_user_profile", {"username": self.who[role]}, self.scope)}

    def violations(self, role):
        return {"signals": {"found": True, "prior_violations": len(cm.violations(self.who[role]))},
                "excerpt": _read("get_violation_history", {"username": self.who[role]}, self.scope)}

    def interactions(self):
        who, since = self.who, self.scope.since
        it = cm.interactions(who["accused"], who["reporter"])
        msgs = [m for m in it["messages"] if m["created_at"] >= since]
        return {"signals": {"found": True, "comments": sum(c["created_at"] >= since for c in it["comments"]),
                            "messages": len(msgs), "accused_messages": sum(m["sender"] == who["accused"] for m in msgs)},
                "excerpt": _read("get_interactions", {"user_a": who["accused"], "user_b": who["reporter"]}, self.scope)}

    def user_contents(self, role):
        rows = [c for c in cm.user_contents(self.who[role]) if c["created_at"] >= self.scope.since]
        return {"signals": {"found": True, "posts": len(rows)},
                "excerpt": _read("get_user_contents", {"username": self.who[role]}, self.scope)}

    def similar(self, oid):
        c = cm.get_content(oid)
        sims = [x for x in cm.similar_contents(oid) if self.scope.content_ok(cm.get_content(x["id"]))]
        earlier = any(x["created_at"] < c["created_at"] and x["author"] != c["author"] for x in sims)
        return {"signals": {"found": True, "matches": len(sims), "earlier_by_other": earlier},
                "excerpt": _read("find_similar_contents", {"id": oid}, self.scope)}


class ForumRuleBook:
    """规则库插口：规则配置 + 研判场景 + 共用审核口径（app/policy.py）。"""

    def __init__(self, scope):
        self.scope = scope

    def rules(self) -> dict:
        from .rules import load_cfg
        return {k: v["name"] for k, v in load_cfg()["rules"].items()}

    def topics(self) -> dict:
        return {k: v["focus"] for k, v in investigator.SCENARIOS.items()}

    def search(self, topic):
        scen = investigator.SCENARIOS[topic]
        text = _read("search_rules", {"query": scen["name"] + " " + scen["focus"]}, self.scope)
        return {"signals": {"found": bool(text), "matches": text.count("【")}, "excerpt": text}

    def policy(self) -> str:
        return JUDGE_POLICY


class Precedents:
    """判例库插口：本平台人工定过的相似案件（agent_b.precedents）。"""

    def __init__(self, case: dict, finder):
        self.case, self.finder = case, finder

    def similar(self):
        rows = self.finder(self.case)
        lines = [f"【判例 {i}】人工结论：{'违规' if r['label'] == 'violation' else '不违规'}"
                 + (f"（{r['rule_id']}）" if r.get("rule_id") else "") + f"，相似度 {r['cosine']:.2f}"
                 + ("，导入的历史判例" if r["data_source"] == "imported" else "") + f"\n{r['text']}"
                 + (f"\n当时的理由：{r['reason']}" if r.get("reason") else "")
                 for i, r in enumerate(rows, 1)]
        return {"signals": {"found": bool(rows), "cases": len(rows)},
                "excerpt": "\n\n".join(lines) or "判例库里没有相似案件"}


class PlatformCases:
    """业务平台自己的相似案例库（实时回查 search_platform_cases）。"""

    def __init__(self, scope):
        self.scope = scope

    def search(self):
        text = _read("search_platform_cases", {}, self.scope)
        return {"signals": {"found": "查不到" not in text, "cases": text.count('"excerpt"')}, "excerpt": text}
