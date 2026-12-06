"""V2.1 P5：无需 API Key 的完整演示模式（DEMO_MODE=1）。

- 客服对话：DemoLLM 按关键词检索知识库作答，不调用任何模型，不产生费用；
- 举报研判：预设的研判结果（与 tests/demo_server.py 相同的三条，其余返回「交给人工」）；
- 演示数据：默认平台（小程序论坛）的几条举报 + 一个通过事件接口接入的演示业务平台 demo-shop；
- 后台口令 demo-admin（管理员）/ demo-reviewer（审核员），/demo 页面列出入口和演示用户令牌。

数据放在 server/data-demo/（或 DATA_DIR），不碰正式数据。自动处罚开关、人工确认等安全设置与正式模式完全相同。
"""
from __future__ import annotations

import json

from . import config, db, llm
from .llm import LLMReply

DEMO_PLATFORM = "demo-shop"
VERDICTS = {
    "C2002": {"decision": "violation", "rule_id": "R-HARASS", "confidence": 0.93, "proposed_penalty": "mute_7d",
              "summary": "对举报人进行人格侮辱，且被举报人有过同类违规",
              "reasoning": "评论直接针对举报人本人，与讨论内容无关；被举报人 30 天内有一次人身攻击记录，属于再犯。",
              "evidence": [{"source": "content", "id": "C2002", "quote": "脑子有病吧", "explanation": "针对个人的侮辱"}]},
    "C2005": {"decision": "no_violation", "confidence": 0.95, "summary": "属于对观点和数据的反驳，不针对个人",
              "reasoning": "评论只反驳了对方引用的数据来源，没有侮辱性词语。", "evidence": []},
    "C2004": {"decision": "uncertain", "confidence": 0.5, "summary": "语气阴阳怪气，但是否构成人身攻击需要结合社区习惯判断",
              "reasoning": "上下文里双方互相调侃过，单凭这条无法确定是攻击还是玩笑，交给人工。", "evidence": []},
}


class DemoLLM:
    """和 llm.LLM 接口相同（chat / json），但不联网。"""
    model = "demo-canned"

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        last = messages[-1] if messages else {}
        if last.get("role") == "tool":
            body = (last.get("content") or "").strip()
            if not body or "没有找到" in body:
                return LLMReply("（演示模式，未调用大模型）知识库里没有找到直接相关的规定。需要的话回复「人工」转人工客服。", [])
            first = body.split("\n\n")[0][:400]
            return LLMReply("（演示模式，未调用大模型）根据社区规则：\n" + first + "\n\n还有其他问题可以继续问，或回复「人工」。", [])
        text = str(last.get("content") or "")
        if tools and any(t["function"]["name"] == "search_knowledge" for t in tools):
            return LLMReply("", [{"id": "demo-1", "name": "search_knowledge", "arguments": json.dumps({"query": text[:200]}, ensure_ascii=False)}])
        return LLMReply("（演示模式，未调用大模型）收到。演示模式只做知识库检索，举报请描述对方的帖子编号或用户名。", [])

    def json(self, system: str, user: str) -> dict:
        return {}  # 分类、摘要走关键词兜底


def fake_investigate(case: dict, model: dict | None = None) -> dict:
    from . import investigator
    v = dict(VERDICTS.get(case["target_id"]) or {"decision": "uncertain", "confidence": 0.3,
                                                 "summary": "演示模式没有预设这条的研判结果，交给人工", "reasoning": "", "evidence": []})
    v.setdefault("scenario", investigator.guess_scenario(case))
    v.setdefault("trace", [])
    return v


def install():
    """把模型调用换成演示实现。只在 DEMO_MODE 下调用。"""
    from . import investigator, rules
    if not config.DEMO_MODE:
        raise RuntimeError("install() 只能在演示模式下调用")
    llm._llm = DemoLLM()
    llm.get_llm = lambda: llm._llm
    investigator.investigate = fake_investigate
    import sys
    for m in ("app.agent",):  # 已经 from .llm import get_llm 的模块
        mod = sys.modules.get(m)
        if mod is not None and hasattr(mod, "get_llm"):
            mod.get_llm = llm.get_llm
    rules.process_async = lambda cid: rules.process(cid)  # 演示数据量小，同步处理更直观


def seed() -> dict:
    """写入演示数据（幂等：已经有演示平台就不再写）。返回演示用的入口信息。"""
    from . import events_api, platforms, rules, staff_access
    if not platforms.get(DEMO_PLATFORM):
        for reporter, target, reason in [("lu_xiaolu", "P1002", "发广告"), ("lu_xiaolu", "C2002", "骂人"),
                                         ("jubao_kuangmo", "C2005", "他人身攻击"), ("amu_yuanchuang", "C2004", "阴阳怪气")]:
            c = rules.create_case(reporter, None, target, reason, None, "")
            rules.process(c["id"])
            if "xiaowang" in staff_access.staff_table():
                db.x("INSERT OR IGNORE INTO staff_assignments(kind,object_id,name) VALUES(?,?,?)", ("case", c["id"], "xiaowang"))
        platforms.create(DEMO_PLATFORM, "演示商城（通过事件接口接入）", "system:demo")
        evs = [
            ("u1", "user.upsert", {"id": "buyer-01", "nickname": "买家小林"}),
            ("u2", "user.upsert", {"id": "shop-77", "nickname": "某代购店"}),
            ("c1", "content.upsert", {"id": "review-9001", "kind": "post", "author": "shop-77", "board": "商品评价",
                                      "content": "全网最低价，私聊加微信 dg_7788 下单，返现 50 元"}),
            ("c2", "content.upsert", {"id": "review-9002", "kind": "post", "author": "buyer-01", "board": "商品评价",
                                      "content": "物流有点慢，但东西不错"}),
            ("r1", "report.created", {"reporter": "buyer-01", "target": {"kind": "content", "id": "review-9001"},
                                      "reason": "评价区引流到站外交易", "scenario": "spam"}),
        ]
        for eid, typ, data in evs:
            events_api.process(DEMO_PLATFORM, {"event_id": "demo-" + eid, "type": typ, "data": data})
    return info()


def info() -> dict:
    from . import platforms
    tok = platforms.issue_user_token(DEMO_PLATFORM, "buyer-01", ttl=86400) if platforms.get(DEMO_PLATFORM) else ""
    return {"demo": True, "admin": "/admin", "passwords": {"admin": "demo-admin", "reviewer": "demo-reviewer"},
            "demo_platform": DEMO_PLATFORM, "demo_user_token": tok,
            "note": "演示模式：不调用大模型、不产生费用；数据在单独目录，与正式数据隔离。自动处罚默认关闭，所有处罚需人工确认。"}


def mount(app):
    """演示模式专用路由：/demo（入口说明）与 /demo-login/{who}（免输口令进入后台）。"""
    from fastapi.responses import HTMLResponse

    @app.get("/demo", include_in_schema=False)
    def demo_info():
        return info()

    @app.get("/demo-login/{who}", response_class=HTMLResponse, include_in_schema=False)
    def demo_login(who: str, to: str = ""):
        to = "".join(ch for ch in to if ch.isalnum() or ch == "/")
        tok = "demo-admin" if who == "admin" else "demo-reviewer"
        return ("<script>fetch('/admin/api/login',{method:'POST',headers:{'Content-Type':'application/json'},"
                f"body:JSON.stringify({{password:{tok!r}}})}}).then(r=>{{if(r.ok)location.replace('/admin'+({to!r}?'#'+{to!r}:''));}})</script>")
