"""最简单的接入方式：一个 JSON 案件文件 = 本案证据 + 规则库 + 审核口径 +（可选）判例 / 平台案例。

适合离线评测、把别的系统导出的案件交给 B 判，或者照着它写自己平台的适配器。格式（只有 case 和 objects 必填）：

{
  "community": "某某社区",
  "case": {"no": "T1", "platform": "demo", "scenario": "harassment", "target_kind": "content",   // content / message / user
           "reporter": "alice", "accused": "bob", "claim": "举报描述（不可信）", "hints": {}},
  "objects": [                       // 本案能查的帖子 / 评论（kind=content）和私信（kind=message）
    {"id": "p1", "kind": "content", "author": "accused", "created_at": "2026-12-10 10:00:00", "text": "原文",
     "is_target": true,              // 被举报的那一条
     "in_thread": true,              // 是否在被举报内容所在的帖子里（read_thread 读这些）；默认 true
     "interaction": false,           // 是否属于举报人和被举报人之间的往来（read_interactions 读这些）
     "edits": ["旧版本原文"], "hidden": false,
     "similar": [{"text": "别处的相似内容", "author": "other", "earlier": true}]}
  ],
  "users": {"accused": {"profile": "注册 3 年，等级 5", "level": 5, "credibility": 100, "violations": ["2026-01 辱骂，警告"]},
            "reporter": {...}},
  "rules": {"R-HARASS": "人身攻击"},                         // 规则编号 → 名称
  "topics": {"harassment": "是否针对人"},                     // 场景 → 关注点
  "rule_texts": {"harassment": "【R-HARASS】不得……"},          // 场景 → 规范原文
  "policy": "审核口径（一段文字）", "policy_file": "policy.md",   // 二选一；文件路径相对于案件文件
  "precedents": [{"label": "violation", "rule": "R-HARASS", "text": "当时的原文", "reason": "当时的理由", "similarity": 0.8}],
  "platform_cases": [{"text": "...", "outcome": "..."}]
}

author 只能是 accused / reporter / other：内核只看身份，不看真实用户名。
"""
from __future__ import annotations

import json
from pathlib import Path

from .ports import CaseInput

ROLES = ("accused", "reporter", "other")


def _obs(signals: dict, text: str) -> dict:
    return {"signals": {"found": True, **signals}, "excerpt": text}


def _line(o: dict) -> str:
    who = {"accused": "被举报人", "reporter": "举报人"}.get(o.get("author"), "其他用户")
    return f"[{o.get('created_at') or ''}] {who}：{o.get('text') or ''}"


class JsonCase:
    """从一个 JSON 字典构造全部插口：evidence / rules / precedents / platform_cases。"""

    def __init__(self, data: dict, base: Path | None = None):
        self.data = data
        c = data.get("case") or {}
        self.case = CaseInput(case_no=str(c.get("no") or "case"), platform=str(c.get("platform") or "default"),
                              scenario=c.get("scenario") or "", target_kind=c.get("target_kind") or "content",
                              reporter=c.get("reporter") or "", accused=c.get("accused") or "",
                              claim=c.get("claim") or "", hints=dict(c.get("hints") or {}))
        self.community = data.get("community") or "本平台"
        self.objs = []
        for o in data.get("objects") or []:
            if o.get("kind") not in ("content", "message") or not o.get("id"):
                raise ValueError(f"对象缺 id 或 kind 不是 content/message：{o!r}"[:200])
            if o.get("author", "other") not in ROLES:
                raise ValueError(f"author 只能是 {ROLES}：{o.get('id')}")
            self.objs.append(o)
        self.by_id = {o["id"]: o for o in self.objs}
        policy = data.get("policy") or ""
        if data.get("policy_file"):
            policy = (Path(base or ".") / data["policy_file"]).read_text(encoding="utf-8")
        self._policy = policy
        self.evidence, self.rules = _Evidence(self), _Rules(self)
        self.precedents = _Precedents(data["precedents"]) if data.get("precedents") else None
        self.platform_cases = _PlatformCases(data["platform_cases"]) if data.get("platform_cases") else None

    @classmethod
    def load(cls, path: str | Path) -> "JsonCase":
        path = Path(path)
        return cls(json.loads(path.read_text(encoding="utf-8")), path.parent)


class _Evidence:
    def __init__(self, jc: JsonCase):
        self.jc = jc

    def _get(self, oid, kind):
        o = self.jc.by_id.get(oid)
        if not o or o["kind"] != kind:
            raise PermissionError("object not in this case")
        return o

    def objects(self):
        return [{"kind": o["kind"], "id": o["id"], "author_role": o.get("author", "other"), "created_at": o.get("created_at"),
                 "is_target": bool(o.get("is_target")), "preview": (o.get("text") or "")[:40]} for o in self.jc.objs]

    def _content_obs(self, o):
        return _obs({"author_role": o.get("author", "other"), "edited": bool(o.get("edits")), "hidden": bool(o.get("hidden"))},
                    o.get("text") or "")

    def target(self):
        t = next((o for o in self.jc.objs if o.get("is_target")), None)
        kind = self.jc.case.target_kind
        if kind == "user":
            u = (self.jc.data.get("users") or {}).get("accused") or {}
            posts = [o for o in self.jc.objs if o["kind"] == "content" and o.get("author") == "accused"]
            return _obs({}, "\n".join([u.get("profile") or ""] + [_line(o) for o in posts]).strip())
        if not t:
            return {"signals": {"found": False}, "excerpt": "找不到被举报对象"}
        if t["kind"] == "message":
            return _obs({"sender_role": t.get("author", "other")}, t.get("text") or "")
        return self._content_obs(t)

    def thread(self):
        rows = [o for o in self.jc.objs if o["kind"] == "content" and o.get("in_thread", True)]
        return {"signals": {"found": self.jc.case.target_kind == "content", "posts": len(rows),
                            "accused_posts": sum(o.get("author") == "accused" for o in rows)},
                "excerpt": "\n".join(_line(o) for o in rows)}

    def content(self, oid):
        return self._content_obs(self._get(oid, "content"))

    def edit_history(self, oid):
        o = self._get(oid, "content")
        versions = list(o.get("edits") or []) + [o.get("text") or ""]
        return _obs({"versions": len(versions)}, "\n".join(f"版本 {i}：{v}" for i, v in enumerate(versions, 1)))

    def message(self, oid):
        o = self._get(oid, "message")
        return _obs({"sender_role": o.get("author", "other")}, o.get("text") or "")

    def _user(self, role):
        return (self.jc.data.get("users") or {}).get(role) or {}

    def profile(self, role):
        u = self._user(role)
        return {"signals": {"found": bool(u), "level": u.get("level"), "credibility": u.get("credibility")},
                "excerpt": u.get("profile") or ""}

    def violations(self, role):
        v = list(self._user(role).get("violations") or [])
        return _obs({"prior_violations": len(v)}, "\n".join(v) or "没有违规记录")

    def interactions(self):
        rows = [o for o in self.jc.objs if o.get("interaction")]
        msgs = [o for o in rows if o["kind"] == "message"]
        return _obs({"comments": sum(o["kind"] == "content" for o in rows), "messages": len(msgs),
                     "accused_messages": sum(o.get("author") == "accused" for o in msgs)},
                    "\n".join(_line(o) for o in rows) or "双方没有往来记录")

    def user_contents(self, role):
        rows = [o for o in self.jc.objs if o["kind"] == "content" and o.get("author") == role]
        return _obs({"posts": len(rows)}, "\n".join(_line(o) for o in rows))

    def similar(self, oid):
        sims = list(self._get(oid, "content").get("similar") or [])
        earlier = any(s.get("earlier") and s.get("author", "other") != self.jc.by_id[oid].get("author") for s in sims)
        return _obs({"matches": len(sims), "earlier_by_other": earlier},
                    "\n".join(f"{'更早' if s.get('earlier') else '更晚'}，{s.get('author', 'other')}：{s.get('text') or ''}"
                              for s in sims) or "没有相似内容")


class _Rules:
    def __init__(self, jc: JsonCase):
        self.jc = jc

    def rules(self):
        return dict(self.jc.data.get("rules") or {})

    def topics(self):
        return dict(self.jc.data.get("topics") or {}) or {"general": "按规则清单判断"}

    def search(self, topic):
        text = (self.jc.data.get("rule_texts") or {}).get(topic) or ""
        return {"signals": {"found": bool(text), "matches": text.count("【")}, "excerpt": text}

    def policy(self):
        return self.jc._policy


class _Precedents:
    def __init__(self, rows):
        self.rows = list(rows)

    def similar(self):
        lines = [f"【判例 {i}】人工结论：{'违规' if r.get('label') == 'violation' else '不违规'}"
                 + (f"（{r['rule']}）" if r.get("rule") else "")
                 + (f"，相似度 {float(r['similarity']):.2f}" if r.get("similarity") is not None else "")
                 + f"\n{r.get('text') or ''}" + (f"\n当时的理由：{r['reason']}" if r.get("reason") else "")
                 for i, r in enumerate(self.rows, 1)]
        return {"signals": {"found": bool(self.rows), "cases": len(self.rows)}, "excerpt": "\n\n".join(lines)}


class _PlatformCases:
    def __init__(self, rows):
        self.rows = list(rows)

    def search(self):
        return {"signals": {"found": bool(self.rows), "cases": len(self.rows)},
                "excerpt": json.dumps(self.rows, ensure_ascii=False)}
