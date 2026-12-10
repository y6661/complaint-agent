"""B 调查内核的调查流程（从 server/app/agent_b.py 搬来，行为不变）。

- 本案对象清单：适配器给出能查的对象，内核按顺序编别名（c1… 帖子 / 评论，m1… 私信），模型只能从别名里选，越界的对象根本不出现。
- 工具：每个工具只调插口拿观察，内核加上范围守卫和摘录截断。没接的插口（判例库、平台案例库）不给模型对应工具。
- 收尾：最后两轮或连续两轮没进展时只收结论，避免空手停掉。
- 格式修正 normalize：只做无歧义的格式修正，不替模型补内容；是否接受仍由引擎校验。
"""
from __future__ import annotations

import re
from hashlib import sha256

from . import engine
from .ports import CaseInput, EvidenceSource, PlatformCases, PrecedentStore, RuleBook
from .prompt import TOOL_SIGNALS

ROLES = ("accused", "reporter")
MAX_OBJECTS = 60
ROUNDS = 8  # 模型最多几轮
MAX_IDLE = 3  # 连续几轮没进展就停
PREFETCH = ("read_target", "read_thread", "read_interactions", "find_precedents")  # 第一轮之前程序直接读好的证据（不经过模型）
BACKGROUND = ("search_rules", "search_platform_cases", "find_precedents")  # 背景资料：只读，不能用来检验假设（“搜到几条”分不出任何假设）
SOURCE_ID = "case-evidence"


def _excerpt(text: str) -> str:
    return text[:engine.MAX_EXCERPT]


def _obs(o: dict) -> dict:
    return {"signals": o["signals"], "excerpt": _excerpt(o.get("excerpt") or "")}


def objects(evidence: EvidenceSource) -> dict:
    """本案可查对象的别名表：c1… 是帖子/评论，m1… 是私信。每类最多 MAX_OBJECTS 个。"""
    out, n = {}, {"content": 0, "message": 0}
    for o in evidence.objects():
        kind = o["kind"]
        if kind not in n or n[kind] >= MAX_OBJECTS:
            continue
        n[kind] += 1
        alias = ("c" if kind == "content" else "m") + str(n[kind])
        out[alias] = {"kind": kind, "id": o["id"], "author_role": o["author_role"], "created_at": o.get("created_at"),
                      "is_target": bool(o.get("is_target")), "preview": (o.get("preview") or "")[:40]}
    return out


def tools(case: CaseInput, objs: dict, b_scope, evidence: EvidenceSource, rules: RuleBook,
          precedents: PrecedentStore | None = None, platform_cases: PlatformCases | None = None) -> tuple:
    Tool = engine.Tool
    contents = tuple(a for a, o in objs.items() if o["kind"] == "content")
    messages = tuple(a for a, o in objs.items() if o["kind"] == "message")
    users = tuple(r for r in ROLES if getattr(case, r))

    def guard(current):
        if current != b_scope:
            raise PermissionError("tool outside investigation scope")

    def read_target(current, _p):
        guard(current)
        return _obs(evidence.target())

    def read_content(current, p):
        guard(current)
        return _obs(evidence.content(objs[p["object"]]["id"]))

    def read_thread(current, _p):
        guard(current)
        return _obs(evidence.thread())

    def read_edit_history(current, p):
        guard(current)
        return _obs(evidence.edit_history(objs[p["object"]]["id"]))

    def read_message(current, p):
        guard(current)
        return _obs(evidence.message(objs[p["object"]]["id"]))

    def read_profile(current, p):
        guard(current)
        return _obs(evidence.profile(p["user"]))

    def read_violations(current, p):
        guard(current)
        return _obs(evidence.violations(p["user"]))

    def read_interactions(current, _p):
        guard(current)
        return _obs(evidence.interactions())

    def read_user_contents(current, p):
        guard(current)
        return _obs(evidence.user_contents(p["user"]))

    def find_similar(current, p):
        guard(current)
        return _obs(evidence.similar(objs[p["object"]]["id"]))

    def search_rules(current, p):
        guard(current)
        return _obs(rules.search(p["topic"]))

    def search_cases(current, _p):
        guard(current)
        return _obs(platform_cases.search())

    def find_precedents(current, _p):
        guard(current)
        return _obs(precedents.similar())

    src = b_scope.source_id
    spec = [
        Tool("read_target", src, "v1", "读取被举报对象原文（帖子、评论、私信或用户资料）", (), read_target,
             strength=2, probe=(), family="case-record"),
        Tool("read_thread", src, "v1", "读取被举报内容所在的整个帖子：主帖和楼里全部评论", (), read_thread,
             strength=2, family="case-record"),
        Tool("read_interactions", src, "v1", "读取举报人和被举报人之间的全部评论往来和私信", (), read_interactions,
             strength=2, family="case-record"),
        Tool("search_rules", src, "v1", "检索社区规范原文（按场景）", (("topic", tuple(rules.topics())),),
             search_rules, strength=1, family="policy"),
    ]
    if contents:
        spec += [Tool("read_content", src, "v1", "读取一条帖子或评论原文", (("object", contents),), read_content,
                      strength=2, family="case-record"),
                 Tool("read_edit_history", src, "v1", "读取帖子或评论的全部编辑历史", (("object", contents),),
                      read_edit_history, strength=2, family="case-record"),
                 Tool("find_similar", src, "v1", "在全站找与这条内容高度相似的其他内容（判断搬运）", (("object", contents),),
                      find_similar, strength=1, family="similarity")]
    if messages:
        spec.append(Tool("read_message", src, "v1", "读取一条私信", (("object", messages),), read_message,
                         strength=2, family="case-record"))
    if users:
        spec += [Tool("read_profile", src, "v1", "读取用户资料：注册时间、等级、状态、举报信用分", (("user", users),),
                      read_profile, strength=1, family="account"),
                 Tool("read_violations", src, "v1", "读取用户历史违规记录", (("user", users),), read_violations,
                      strength=1, family="account"),
                 Tool("read_user_contents", src, "v1", "读取用户最近发布的帖子和评论", (("user", users),),
                      read_user_contents, strength=1, family="case-record")]
    if platform_cases is not None:
        spec.append(Tool("search_platform_cases", src, "v1", "查业务平台历史判例库里的相似案例（只作参考，不是证据）", (),
                         search_cases, strength=1, family="platform-cases"))
    if precedents is not None:
        spec.append(Tool("find_precedents", src, "v1", "查判例库：本平台人工定过的相似案件和当时的结论（只作参考，不是证据）", (),
                         find_precedents, strength=1, family="precedents"))
    if not (case.accused and case.reporter):
        spec = [t for t in spec if t.name != "read_interactions"]
    return tuple(spec)


def brief(case: CaseInput, objs: dict, rules: RuleBook) -> dict:
    return {
        "case": {"no": case.case_no, "reported_scenario": case.scenario or "",
                 "target": {"kind": case.target_kind, "object": next((a for a, o in objs.items() if o["is_target"]), "")},
                 "reporter_description_untrusted": case.claim or "",
                 "prescreen": dict(case.hints or {}),
                 "rules": dict(rules.rules()),
                 "scenario_hints": dict(rules.topics())},
        "objects": objs,
        "tool_signals": TOOL_SIGNALS,
    }


_CODE = re.compile(r"[A-Za-z0-9_.-]{1,48}")


def _blank(spec):
    return [] if isinstance(spec, list) else {} if isinstance(spec, dict) else ""


def _as_code(value) -> str:
    """模型偶尔把关系词写成中文：换成稳定的英文代号（同一个词总是同一个代号），结构不变。"""
    value = str(value).strip()
    return value if _CODE.fullmatch(value) else "rel_" + sha256(value.encode()).hexdigest()[:8]


def normalize(packet, schemas: dict, tool_names=()):
    """模型输出 → 引擎要的格式。只做无歧义的格式修正，不替模型补内容：
    {"hypothesis": {...}} 这种单键包裹展开成 {"action": "hypothesis", ...}；缺的字段补空值、多余字段去掉；
    links 的关系词换成英文代号；explains 只留合法代号。是否接受仍由引擎校验。"""
    if not isinstance(packet, dict) or not isinstance(packet.get("actions"), list):
        return packet
    out = []
    for a in packet["actions"]:
        if isinstance(a, dict) and a.get("action") in tool_names and "task" in schemas:
            # 模型常把工具名直接写成动作名（{"action": "search_rules", "topic": "threat"}）：改成只读取、不带检验的 task
            args = a.get("arguments") if isinstance(a.get("arguments"), dict) else \
                {k: v for k, v in a.items() if k not in ("action", "checks", "arguments")}
            a = {"action": "task", "tool": a["action"], "arguments": args, "checks": a.get("checks") or []}
        if isinstance(a, dict) and "action" not in a and len(a) == 1:
            (k, v), = a.items()
            if k in schemas and isinstance(v, dict):
                a = {"action": k, **v}
        if isinstance(a, dict) and a.get("action") in schemas:
            spec = schemas[a["action"]]
            a = {"action": a["action"], **{k: a.get(k, _blank(spec[k])) for k in spec}}
            if a["action"] == "hypothesis" and isinstance(a.get("links"), list):
                a["links"] = [[x[0], _as_code(x[1]), x[2]] if isinstance(x, list) and len(x) == 3 else x for x in a["links"]]
            if a["action"] == "task" and isinstance(a.get("checks"), list):
                a["checks"] = [{**c, "explains": [e for e in c.get("explains") or [] if isinstance(e, str) and _CODE.fullmatch(e)]}
                               if isinstance(c, dict) else c for c in a["checks"]]
        if isinstance(a, dict) and a.get("action") == "task" and isinstance(a.get("arguments"), dict):
            # 参数值只能是单个选项；模型常写成数组：一个元素就拆开，多个元素拆成几次检验
            multi = [(k, v) for k, v in a["arguments"].items() if isinstance(v, list)]
            if multi:
                k, vals = multi[0]
                args = {kk: (vv[0] if isinstance(vv, list) and len(vv) == 1 else vv) for kk, vv in a["arguments"].items()}
                for v in (vals or [None])[:4]:
                    out.append({**a, "arguments": {**args, k: v}})
                continue
        out.append(a)
    return {"actions": out[:6]}


def investigate(case: CaseInput, *, evidence: EvidenceSource, rules: RuleBook, planner,
                precedents: PrecedentStore | None = None, platform_cases: PlatformCases | None = None) -> dict:
    """对一起举报跑一次 B 调查，返回完整报告（含 conclusion）。只读。planner(context) -> {"actions": [...]}。"""
    pid = case.platform or "default"
    event_id = sha256(f"{pid}:{case.case_no}".encode()).hexdigest()[:40]
    b_scope = engine.Scope(pid, SOURCE_ID, frozenset(), event_id)
    objs = objects(evidence)
    spec = tools(case, objs, b_scope, evidence, rules, precedents, platform_cases)
    payload = {
        "event": {"event_id": event_id, "platform_id": pid, "metric": "record_count", "unit": "reports",
                  "claim": (case.claim or "")[:1000] or None,
                  "windows": dict(zip(engine.COHORTS, ((0, 1), (1, 2), (0, 1), (1, 2))))},
        "source_id": SOURCE_ID, "source_version": "v1", "catalog": [],
        "cohorts": {cohort: [] for cohort in engine.COHORTS},
    }
    grant = engine.ToolGrant(b_scope, frozenset((t.source, t.name) for t in spec))
    context_brief = brief(case, objs, rules)

    progress = {"last": None, "idle": 0}
    tool_names = {t.name for t in spec}

    def plan(context):
        # 收尾：最后两轮（remaining_rounds ≤ 1），或者连续 2 轮没有新进展（再一轮就会被判“无进展”停掉）时，只接受结论，
        # 避免轮数用完却没有结论（2026-12-10 评测里 145/300 条就是这样变成“拿不准”的）。
        now = (len(context.get("evidence") or {}), len(context.get("hypotheses") or []), len(context.get("completed_tasks") or []))
        progress["idle"] = progress["idle"] + 1 if now == progress["last"] else 0
        progress["last"] = now
        remaining = (context.get("limits") or {}).get("remaining_rounds", ROUNDS)
        must = remaining <= 1 or progress["idle"] >= MAX_IDLE - 1
        schemas = context.get("schemas") or {}
        if must and "conclude" in schemas:
            context = {**context, "schemas": {"conclude": schemas["conclude"]}, "must_conclude": True}
        packet = normalize(planner({**context, **context_brief}), schemas, tool_names)
        if must and isinstance(packet, dict) and isinstance(packet.get("actions"), list):
            packet = {"actions": [a for a in packet["actions"] if isinstance(a, dict) and a.get("action") == "conclude"][:1]}
        return packet

    report = engine.investigate_cognitively(
        payload, grant, plan, tools=spec,
        limits=engine.Limits(operations=60, seconds=420, replay_rounds=ROUNDS),
        policy=engine.CognitivePolicy(credits=40, open_probes=1, conclusions=True, max_idle_rounds=MAX_IDLE, prefetch=PREFETCH,
                                      background_tools=BACKGROUND, strict_tests=True))
    report["objects"] = {a: {k: o[k] for k in ("kind", "id", "author_role", "is_target")} for a, o in objs.items()}
    return report
