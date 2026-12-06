"""V2 No.003：标准接口（能力）注册中心。

研发在这里登记标准能力：名称、说明、输入、输出、权限点、副作用级别、超时、版本、实现函数。
运营通过「接口配置」（lifecycle 对象 kind=capability_config, key=能力名）调整：是否启用、超时、失败处理（报错 / 返回降级值）。
工作流（No.010）只能通过 invoke() 调用这里登记的能力。

副作用级别（side_effect）：
- read     只读（读论坛、查特征、模型推理、检索）
- llm      会产生模型费用（必须由调用方显式允许 allow_llm）
- write    写本系统状态（转人工、加标签），不改论坛
- punish   处罚执行。只能由系统工作流调用（ctx.system=True），Agent 永远不能调用；
           实现内部走 rules.execute → review.gate 统一安全闸门，自动处罚授权关闭时只会转人工。
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import time
from dataclasses import dataclass, field

from . import db

SIDE_EFFECTS = ("read", "llm", "write", "punish")
_TYPES = {"str": str, "int": int, "float": (int, float), "bool": bool, "dict": dict, "list": list, "any": object}
_POOL = cf.ThreadPoolExecutor(max_workers=8, thread_name_prefix="cap")

with db._lock:
    db._db.executescript("""
        CREATE TABLE IF NOT EXISTS capability_calls (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, version TEXT, caller TEXT, ok INTEGER, ms INTEGER,
          error TEXT DEFAULT '', created_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_cap_calls ON capability_calls(name, created_at);
    """)
    db._db.commit()


@dataclass
class Capability:
    name: str
    title: str
    description: str
    inputs: dict            # 参数名 → "类型" 或 "类型?"（可选）
    outputs: dict           # 输出字段 → 说明
    perm: str               # 后台调用所需权限点（系统工作流调用不检查）
    side_effect: str
    fn: object
    timeout_s: float = 5.0
    version: str = "1"
    errors: dict = field(default_factory=lambda: {"timeout": "超时", "invalid_input": "参数不合法", "error": "执行出错"})

    def public(self) -> dict:
        return {"name": self.name, "title": self.title, "description": self.description, "inputs": self.inputs,
                "outputs": self.outputs, "perm": self.perm, "side_effect": self.side_effect, "timeout_s": self.timeout_s,
                "version": self.version, "errors": self.errors}


REGISTRY: dict[str, Capability] = {}


def register(cap: Capability):
    if cap.side_effect not in SIDE_EFFECTS:
        raise ValueError("side_effect 不合法")
    REGISTRY[cap.name] = cap
    return cap


def listing() -> list[dict]:
    from . import lifecycle
    out = []
    for c in REGISTRY.values():
        cfgo = lifecycle.active("capability_config", c.name)
        out.append({**c.public(), "config": cfgo["spec"] if cfgo else {}, "config_version": cfgo["version"] if cfgo else None,
                    "stats": stats(c.name)})
    return out


def _validate(cap: Capability, args: dict) -> list[str]:
    errs = []
    if not isinstance(args, dict):
        return ["参数必须是对象"]
    for k, t in cap.inputs.items():
        opt = t.endswith("?")
        t = t.rstrip("?")
        if k not in args or args[k] is None:
            if not opt:
                errs.append(f"缺少参数 {k}")
            continue
        if t != "any" and (not isinstance(args[k], _TYPES[t]) or (t in ("int", "float") and isinstance(args[k], bool))):
            errs.append(f"参数 {k} 应为 {t}")
    extra = set(args) - set(cap.inputs)
    if extra:
        errs.append("多余参数：" + "、".join(sorted(extra)))
    return errs


class CapabilityError(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


def invoke(name: str, args: dict, ctx: dict) -> dict:
    """ctx: {caller, system: bool, agent: bool, allow_llm: bool, can: perm->bool}。返回 {ok, result|error, code, ms, fallback}。"""
    from . import lifecycle
    cap = REGISTRY.get(name)
    if not cap:
        raise CapabilityError("unknown", f"未登记的能力 {name}")
    conf = (lifecycle.active("capability_config", name) or {}).get("spec", {})
    if conf.get("enabled") is False:
        raise CapabilityError("disabled", f"能力 {name} 已停用")
    if cap.side_effect == "punish" and (ctx.get("agent") or not ctx.get("system")):
        raise CapabilityError("forbidden", "处罚执行只能由系统工作流经安全闸门调用，Agent 和人工接口都不能直接调用")
    if cap.side_effect == "llm" and not ctx.get("allow_llm"):
        raise CapabilityError("forbidden", "调用会产生模型费用，需要显式允许")
    if not ctx.get("system") and not (ctx.get("can") or (lambda p: False))(cap.perm):
        raise CapabilityError("forbidden", f"需要权限 {cap.perm}")
    errs = _validate(cap, args)
    if errs:
        raise CapabilityError("invalid_input", "；".join(errs))
    timeout = float(conf.get("timeout_s") or cap.timeout_s)
    t0 = time.monotonic()
    ok, err, result, code = True, "", None, ""
    try:
        if cap.side_effect in ("write", "punish"):
            result = cap.fn(**args)  # 写操作不放进线程池：超时后无法安全取消
        else:
            result = _POOL.submit(cap.fn, **args).result(timeout=timeout)
    except cf.TimeoutError:
        ok, err, code = False, f"超时（{timeout}s）", "timeout"
    except Exception as e:  # noqa: BLE001 - 统一转换成标准错误结构
        ok, err, code = False, type(e).__name__ + ": " + str(e)[:200], "error"
    ms = int((time.monotonic() - t0) * 1000)
    db.x("INSERT INTO capability_calls(name,version,caller,ok,ms,error,created_at) VALUES(?,?,?,?,?,?,?)",
         (name, cap.version, str(ctx.get("caller", ""))[:60], int(ok), ms, err, db.now()))
    if ok:
        return {"ok": True, "result": result, "ms": ms}
    if conf.get("on_error") == "fallback":
        return {"ok": False, "error": err, "code": code, "ms": ms, "fallback": True, "result": conf.get("fallback_value")}
    return {"ok": False, "error": err, "code": code, "ms": ms, "fallback": False}


def stats(name: str, days: int = 7) -> dict:
    r = db.one("""SELECT COUNT(*) n, COALESCE(SUM(ok),0) ok, COALESCE(AVG(ms),0) avg_ms FROM capability_calls
                  WHERE name=? AND created_at>=datetime('now','localtime',?)""", (name, f"-{days} days"))
    ms = [x["ms"] for x in db.q("""SELECT ms FROM capability_calls WHERE name=? AND created_at>=datetime('now','localtime',?)
                                   ORDER BY ms""", (name, f"-{days} days"))]
    return {"calls": r["n"], "success_rate": round(r["ok"] / r["n"], 4) if r["n"] else None, "avg_ms": round(r["avg_ms"], 1),
            "p95_ms": ms[min(len(ms) - 1, int(len(ms) * 0.95))] if ms else None}


def _validate_config(spec: dict, key: str = ""):
    if set(spec) - {"enabled", "timeout_s", "on_error", "fallback_value", "note"}:
        raise ValueError("接口配置只支持 enabled / timeout_s / on_error / fallback_value / note")
    if "timeout_s" in spec and not (isinstance(spec["timeout_s"], (int, float)) and 0.1 <= spec["timeout_s"] <= 120):
        raise ValueError("timeout_s 须在 0.1–120 秒")
    if spec.get("on_error", "raise") not in ("raise", "fallback"):
        raise ValueError("on_error 只能是 raise 或 fallback")


# ---------------- 标准能力登记（包装现有模块，不改它们） ----------------
def _register_builtin():
    from . import assets, community, features, ml, rules, vectors

    def content_get(content_id):
        return community.get_content(content_id)

    def message_get(message_id):
        return community.get_message(message_id)

    def user_profile(username):
        u = community.get_user(username)
        return {k: u[k] for k in ("username", "joined", "level", "status", "credibility")} if u else None

    def user_violations(username):
        return [{k: v[k] for k in ("rule", "penalty", "created_at", "revoked")} for v in community.violations(username, True)]

    def report_history(username, role="accused"):
        col = "reporter" if role == "reporter" else "accused"
        rows = db.q(f"SELECT status, COUNT(*) n FROM cases WHERE kind='report' AND {col}=? GROUP BY status", (username,))
        return {r["status"]: r["n"] for r in rows}

    def assets_match(text, scene="", platform="default"):
        return assets.match(text, scene=scene, platform=platform)

    def case_features(case_id):
        case = rules.get_case(case_id)
        if not case:
            return None
        return features.public(features.compute(case, rules.load_cfg()))

    def model_infer(case_id):
        case = rules.get_case(case_id)
        if not case:
            return None
        f = features.compute(case, rules.load_cfg())
        return ml.infer(case_id, f, "\n".join(features.target_texts(case)))

    def kb_search(query, k=5, scene="", platform="default"):
        return [{x: r[x] for x in ("kb", "ref", "label", "scene", "score", "data_source")}
                for r in vectors.search(query, k=k, scene=scene, platform=platform)]

    def llm_investigate(case_id):
        from . import investigator
        case = rules.get_case(case_id)
        return investigator.investigate(case) if case else None

    def human_review(case_id, reason):
        if rules.claim(case_id, ("received", "screening", "investigating", "needs_evidence"), "pending_review"):
            rules.update_case(case_id, route_reason=("工作流转人工：" + reason)[:300])
            rules.audit(case_id, "workflow", "转人工", {"reason": reason})
            return {"queued": True}
        return {"queued": False}

    def penalty_execute(case_id, rule_id, penalty):
        # 非 staff 操作者 → rules.execute 内部强制 review.gate；自动处罚未授权时只会转人工
        return {"executed": rules.execute(case_id, rule_id, penalty, "workflow:capability")}

    R = register
    R(Capability("content.get", "读取帖子/评论", "按 ID 读帖子或评论（含已隐藏）", {"content_id": "str"},
                 {"id": "", "author": "", "content": ""}, "case.read", "read", content_get))
    R(Capability("message.get", "读取私信", "按 ID 读私信", {"message_id": "str"}, {"sender": "", "content": ""},
                 "case.read", "read", message_get))
    R(Capability("user.profile", "账号概况", "注册时间、等级、状态、举报信用分", {"username": "str"},
                 {"joined": "", "level": 0, "status": "", "credibility": 0}, "case.read", "read", user_profile))
    R(Capability("user.violations", "违规历史", "账号的违规记录（含已撤销标记）", {"username": "str"},
                 {"items": "[{rule, penalty, created_at, revoked}]"}, "case.read", "read", user_violations))
    R(Capability("report.history", "举报历史", "账号作为被举报人/举报人的案件状态分布", {"username": "str", "role": "str?"},
                 {"status": "count"}, "case.read", "read", report_history))
    R(Capability("assets.match", "风险资产查询", "文本命中的有效风险资产（命中只是信号）", {"text": "str", "scene": "str?"},
                 {"items": "[{type, value, list, category}]"}, "assets.read", "read", assets_match))
    R(Capability("features.case", "案件特征", "按特征注册表计算案件特征", {"case_id": "int"}, {"features": "{}"},
                 "features.read", "read", case_features))
    R(Capability("ml.infer", "模型推理", "内容/行为/举报模型的候选分与生效分", {"case_id": "int"}, {"scores": "{}"},
                 "model.read", "read", model_infer, timeout_s=10))
    R(Capability("kb.search", "知识库检索", "BM25 + 向量 + RRF 混合检索（相似 ≠ 事实）", {"query": "str", "k": "int?", "scene": "str?"},
                 {"items": "[{kb, ref, label, score}]"}, "kb.read", "read", kb_search, timeout_s=10))
    R(Capability("llm.investigate", "LLM 研判", "受控只读 Agent 调查，输出结构化研判意见（无处罚权）", {"case_id": "int"},
                 {"decision": "", "confidence": 0, "evidence": []}, "case.review", "llm", llm_investigate, timeout_s=90))
    R(Capability("review.enqueue", "转人工审核", "把案件放进人工审核队列", {"case_id": "int", "reason": "str"},
                 {"queued": True}, "case.review", "write", human_review))
    R(Capability("penalty.execute", "处罚执行", "经统一安全闸门执行处罚；未授权自动处罚时只会转人工",
                 {"case_id": "int", "rule_id": "str", "penalty": "str"}, {"executed": False}, "case.heavy", "punish", penalty_execute))


def _init():
    from . import lifecycle
    lifecycle.register_validator("capability_config", _validate_config)
    _register_builtin()


_init()


def call_log(name: str = "", limit: int = 100) -> list[dict]:
    sql = "SELECT * FROM capability_calls" + (" WHERE name=?" if name else "") + " ORDER BY id DESC LIMIT ?"
    return db.q(sql, (name, limit) if name else (limit,))


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str)
