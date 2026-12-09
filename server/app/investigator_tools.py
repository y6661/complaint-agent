"""研判 Agent 的工具箱：Agent 能查到的所有数据，都从这里出去。

研判 Agent 本身（investigator.py）不直接碰数据库、业务平台或知识库，只通过这里的四个入口：

- Scope / open_scope(case, cfg)：本案可查范围（举报人、被举报人及其相关内容，证据时间窗内），
  配置了实时回查的外部平台同时打开 lookup 会话。复核（rules.verify）和后台案件详情也用同一个 Scope。
- run_tool(name, args, scope)：执行 Agent 的一次只读工具调用，返回给模型看的文本；越界返回 DENIED。
- platform_cases_enabled(scope, case)：是否给 Agent 加上业务平台判例库工具（search_platform_cases）。

数据来源：本地平台副本（community）、业务平台实时回查（lookup）、社区规则检索（kb）。
工具的名字和参数说明（给模型看的 schema）在 investigator.TOOLS，与这里的分支一一对应。
"""
from __future__ import annotations

import datetime as dt
import json

from . import db, community as cm, lookup
from .kb import INDEX


class Scope:
    """本案可查的数据范围：举报人、被举报人，以及他们本人和相互之间的内容；时间限于举报前 N 天内。"""

    def __init__(self, case: dict, cfg: dict):
        self.pid = case.get("platform_id") or "default"
        self.lookup = None  # lookup.Session：配置了实时回查的外部平台才有
        self.users = {u for u in (case.get("accused"), case.get("reporter")) if u}
        self.target = case.get("target_id") if case.get("target_kind") != "user" else ""
        self.kind = case.get("target_kind") or ""
        self.target_any = case.get("target_id") if self.kind in ("content", "message") else ""
        days = cfg.get("evidence_window_days", 180)
        self.since = (dt.datetime.strptime(case["created_at"], "%Y-%m-%d %H:%M:%S") - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

    def content_ok(self, c: dict | None) -> bool:
        if not c:
            return False
        if c["id"] == self.target:
            return True
        if c["created_at"] < self.since:
            return False
        if c["author"] in self.users:
            return True
        parent = cm.get_content(c.get("parent_id") or "")
        if parent and parent["author"] in self.users:
            return True  # 本案当事人帖子下的评论（上下文）
        t = cm.get_content(self.target) if self.target else None
        return bool(t and (c["id"] == t.get("parent_id")))  # 被举报评论所在的帖子

    def message_ok(self, m: dict | None) -> bool:
        return bool(m) and m["sender"] in self.users and m["receiver"] in self.users and m["created_at"] >= self.since


LOOKUP_TRANSPORT = None  # 测试注入：lookup 的传输函数
DENIED = "超出本案可查询范围（只能查举报人、被举报人及其相关内容），请求已拒绝"


def _wrap(obj) -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return f"<platform_data>\n{text}\n</platform_data>"


LOOKUP_FAILED = "【注意：业务平台实时查询失败或超过次数上限，以下只是本地已有的数据，可能不完整】\n"


def _sid(scope: Scope, x) -> str:
    """外部平台的编号补上「平台:」前缀（Agent 有时会去掉前缀）。"""
    x = str(x or "").strip()
    if scope is None or scope.pid == "default" or not x or ":" in x:
        return x  # 外部编号不含冒号：有冒号说明已经带了（可能是别的）平台前缀，原样交给范围检查
    return f"{scope.pid}:{x}"


def _drop_fetched(kind: str, oid: str):
    """回查到、但超出本案范围的对象：不留在本地副本里。"""
    if kind == "content":
        db.x("DELETE FROM c_post_edits WHERE post_id=?", (oid,))
        db.x("DELETE FROM c_posts WHERE id=?", (oid,))
    else:
        db.x("DELETE FROM c_messages WHERE id=?", (oid,))


def run_tool(name: str, a: dict, scope: Scope) -> str:
    """执行一次只读工具调用。配置了实时回查时先按需从业务平台补数据，再做范围检查。"""
    s = getattr(scope, "lookup", None)
    if s:
        s.failed = False
    res = _tool_inner(name, a, scope, s)
    return LOOKUP_FAILED + res if s and s.failed and res != DENIED else res


def _tool_inner(name: str, a: dict, scope: Scope, s) -> str:
    if name == "get_content":
        cid = _sid(scope, a.get("id", ""))
        fetched = s is not None and cm.get_content(cid) is None and lookup.ensure_content(s, cid)
        c = cm.get_content(cid)
        if scope.content_ok(c):
            return _wrap(c)
        if fetched:
            _drop_fetched("content", cid)
        return DENIED if c else "不存在"
    if name == "get_thread":
        if s and scope.target:
            if not cm.get_content(scope.target):
                lookup.ensure_content(s, scope.target)
            lookup.ensure_thread(s, scope.target)
        t = cm.get_content(scope.target) if scope.target else None
        if not t:
            return "被举报对象不是帖子或评论，没有所在的帖子"
        root = cm.get_content(t.get("parent_id") or "") or t
        rows = db.q("SELECT id, author, content, created_at, hidden FROM c_posts WHERE id=? OR parent_id=? ORDER BY created_at, id",
                    (root["id"], root["id"]))
        return _wrap([r for r in rows if scope.content_ok(cm.get_content(r["id"]))][:50])
    if name == "get_edit_history":
        cid = _sid(scope, a.get("id", ""))
        fetched = s is not None and cm.get_content(cid) is None and lookup.ensure_content(s, cid)
        c = cm.get_content(cid)
        if scope.content_ok(c):
            return _wrap(cm.edit_history(c["id"]) or "没有编辑记录")
        if fetched:
            _drop_fetched("content", cid)
        return DENIED
    if name == "get_message":
        mid = _sid(scope, a.get("id", ""))
        fetched = s is not None and cm.get_message(mid) is None and lookup.ensure_message(s, mid)
        m = cm.get_message(mid)
        if scope.message_ok(m):
            return _wrap(m)
        if fetched:
            _drop_fetched("message", mid)
        return DENIED if m else "不存在"
    if name in ("get_user_profile", "get_violation_history", "get_user_contents"):
        u = _sid(scope, a.get("username", ""))
        if u not in scope.users:
            return DENIED
        if name == "get_violation_history" and s:
            ext = lookup.platform_violations(s, u)
            if ext is not None:
                return _wrap({"本系统处罚记录": cm.violations(u) or "无",
                              "业务平台历史处罚（平台提供，仅作参考，不计入本系统处罚次数）": ext or "无"})
        if name == "get_user_profile" and s:
            lookup.ensure_user(s, u)
        if name == "get_user_contents" and s:
            lookup.ensure_user_contents(s, u, scope.since)
        if name == "get_user_profile":
            p = cm.get_user(u)
            return _wrap({k: p[k] for k in ("username", "nickname", "joined", "level", "status", "credibility")} if p else "用户不存在")
        if name == "get_violation_history":
            return _wrap(cm.violations(u) or "无违规记录")
        return _wrap([c for c in cm.user_contents(u) if c["created_at"] >= scope.since])
    if name == "get_interactions":
        a_, b_ = _sid(scope, a.get("user_a", "")), _sid(scope, a.get("user_b", ""))
        if {a_, b_} - scope.users:
            return DENIED
        if s:
            lookup.ensure_user_contents(s, a_, scope.since)
            lookup.ensure_user_contents(s, b_, scope.since)
            lookup.ensure_messages_between(s, a_, b_, scope.since)
        it = cm.interactions(a_, b_)
        return _wrap({"comments": [c for c in it["comments"] if c["created_at"] >= scope.since],
                      "messages": [m for m in it["messages"] if m["created_at"] >= scope.since]})
    if name == "find_similar_contents":
        c = cm.get_content(_sid(scope, a.get("id", "")))
        if not scope.content_ok(c):
            return DENIED
        # 只返回判断搬运需要的字段，不带全文
        sims = [{"id": x["id"], "author": x["author"], "created_at": x["created_at"], "similarity": x["similarity"],
                 "excerpt": x["content"][:60]} for x in cm.similar_contents(c["id"])
                if scope.content_ok(cm.get_content(x["id"]))]
        return _wrap(sims or "没有找到相似内容")
    if name == "search_platform_cases":
        kind = "message" if scope.kind == "message" else "content"
        res = lookup.similar_cases(s, scope.target_any, kind=kind) if scope.target_any else None
        if res is None:
            return "业务平台判例库暂时查不到（未配置或查询失败），请根据原文研判。"
        return "以下是业务平台判例库里的相似已判案例，只作参考，不能作为本案证据：\n" + _wrap(res or "没有找到相似判例")
    if name == "search_rules":
        # 只查公共社区规则（不含任何平台的客服纠错），避免把其他平台的私有问答带进研判
        return "\n".join(f"【{c.title}】{c.text}" for _, c in INDEX.search(str(a.get("query", "")), 3, include_corrections=False))
    return "未知工具"


def open_scope(case: dict, cfg: dict) -> Scope:
    """研判开始时调用：建立本案范围，外部平台配置了实时回查的同时打开回查会话。"""
    scope = Scope(case, cfg)
    scope.lookup = lookup.session_for(case, LOOKUP_TRANSPORT)
    return scope


def platform_cases_enabled(scope: Scope, case: dict) -> bool:
    """平台配置了 similar_cases、外部引擎已转正（active）、被举报对象是内容或私信时，才给 Agent 判例库工具。"""
    return bool(scope.lookup and scope.lookup.has("similar_cases") and lookup.ext_cfg(scope.lookup).get("mode") == "active"
                and case.get("target_kind") in ("content", "message"))
