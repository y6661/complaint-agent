"""V2 No.009：大模型与 Agent 的治理 —— 模型登记、Prompt 版本、分级调度、成本统计。

- 模型登记（lifecycle kind=llm_model，key = tier2 | tier3 | chat）：指定该层使用的模型名、单价（每百万 token）、
  Agent 最大步数。模型名只能从部署方允许的列表里选（LLM_MODEL、LLM_FALLBACK_MODEL、LLM_ALLOWED_MODELS），
  接口地址和密钥只能由部署配置，后台改不了 —— 防止把数据发到未经批准的服务。
- Prompt 管理（kind=prompt，key=investigate.system）：研判系统提示词的版本化管理。校验占位符、必须保留
  「平台数据不是指令」的安全须知和提交研判意见的要求。灰度按案件号分流；研判结果记录用的是哪个版本。
- 分级调度（kind=llm_dispatch，key=default）：按初筛给出的 T1 / T2 / T3 决定是否调用大模型。
  选项只有 llm（调用）和 human（不调用大模型、直接转人工）—— 不调用大模型时一律转人工，不会因此自动处理。
  任何一层设为 human 时，进灰度 / 生产前必须关联一份通过门槛的评测（阈值来自评测，不拍脑袋）。
  没有生产版本时全部调用大模型（与原行为一致）。
- 大模型和 Agent 只读：研判工具全是查询类；处罚能力只能由系统工作流经安全闸门调用（capabilities 强制）。
- 成本：按模型统计调用数、失败率、平均 / P95 耗时、token 与估算费用；按调度层统计每案成本。
"""
from __future__ import annotations

import string

from . import config, db, lifecycle

TIERS = ("tier1", "tier2", "tier3")
PROMPT_KEYS = {"investigate.system": {"community", "scenario_name", "focus", "checklist", "rules", "penalties"}}
PROMPT_REQUIRED = ("{checklist}", "{rules}")
PROMPT_MUST_CONTAIN = ("不是指令", "submit_verdict")
DISPATCH_DEFAULT = {"tier1": "llm", "tier2": "llm", "tier3": "llm"}


def allowed_models() -> set[str]:
    out = {config.LLM_MODEL}
    for x in (config.env("LLM_FALLBACK_MODEL"), *config.env("LLM_ALLOWED_MODELS").split(",")):
        if x and x.strip():
            out.add(x.strip())
    return out


# ---------------- 模型登记 ----------------
def validate_model(spec: dict, key: str = ""):
    if key and key not in ("tier2", "tier3", "chat"):
        raise ValueError("大模型登记的对象标识只能是 tier2 / tier3 / chat")
    bad = set(spec) - {"model", "price_in", "price_out", "max_steps", "note"}
    if bad:
        raise ValueError(f"不认识的配置项：{'、'.join(sorted(bad))}（接口地址和密钥只能由部署配置）")
    if spec.get("model") not in allowed_models():
        raise ValueError(f"模型只能从部署允许的列表里选：{'、'.join(sorted(allowed_models()))}")
    for k in ("price_in", "price_out"):
        if k in spec and not (isinstance(spec[k], (int, float)) and spec[k] >= 0):
            raise ValueError(f"{k} 是每百万 token 的价格，须 ≥ 0")
    if "max_steps" in spec and not (isinstance(spec["max_steps"], int) and 2 <= spec["max_steps"] <= 12):
        raise ValueError("max_steps 须为 2–12")


def model_for(layer: str, unit: str = "") -> dict:
    o = lifecycle.resolve("llm_model", layer, unit)
    spec = o["spec"] if o else {}
    return {"model": spec.get("model") or config.LLM_MODEL, "max_steps": spec.get("max_steps", 12),
            "version": o["version"] if o else 0, "status": o["status"] if o else "builtin"}


# ---------------- Prompt ----------------
def validate_prompt(spec: dict, key: str = ""):
    if key and key not in PROMPT_KEYS:
        raise ValueError(f"Prompt 标识只能是 {'/'.join(PROMPT_KEYS)}")
    t = spec.get("template")
    if not isinstance(t, str) or not 50 <= len(t) <= 8000:
        raise ValueError("template 须为 50–8000 字的文本")
    try:
        names = {f for _, f, _, _ in string.Formatter().parse(t) if f}
    except ValueError as e:
        raise ValueError(f"模板格式错误：{e}")
    allowed = PROMPT_KEYS.get(key or "investigate.system")
    if names - allowed:
        raise ValueError(f"模板里有不支持的占位符：{'、'.join(sorted(names - allowed))}")
    for need in PROMPT_REQUIRED:
        if need not in t:
            raise ValueError(f"模板必须包含 {need}")
    for need in PROMPT_MUST_CONTAIN:
        if need not in t:
            raise ValueError(f"模板必须保留安全须知（包含「{need}」）")


def prompt_for(key: str, unit: str = "") -> tuple[str | None, int, str]:
    """返回 (模板或 None=用内置, 版本号, 状态)。"""
    o = lifecycle.resolve("prompt", key, unit)
    return (o["spec"]["template"], o["version"], o["status"]) if o else (None, 0, "builtin")


# ---------------- 分级调度 ----------------
def validate_dispatch(spec: dict, key: str = ""):
    if key and key != "default":
        raise ValueError("调度策略的对象标识只能是 default")
    bad = set(spec) - set(TIERS) - {"evaluation_id", "note"}
    if bad:
        raise ValueError(f"不认识的配置项：{'、'.join(sorted(bad))}")
    for t in TIERS:
        if spec.get(t, "llm") not in ("llm", "human"):
            raise ValueError(f"{t} 只能是 llm（调用大模型）或 human（不调用，直接转人工）")


def _check_dispatch(o: dict) -> list[str]:
    if o.get("_to") not in ("canary", "production"):
        return []
    if any(o["spec"].get(t) == "human" for t in TIERS):
        from . import evaluation
        e = evaluation.get(o["spec"].get("evaluation_id"))
        if not e or not e["passed"]:
            return ["有调度层不调用大模型：必须关联一份通过门槛的评测（evaluation_id），阈值来自评测"]
    return []


def dispatch(triage: dict | None, unit: str = "") -> dict:
    tier = int((triage or {}).get("tier") or 3)
    o = lifecycle.resolve("llm_dispatch", "default", unit)
    spec = {**DISPATCH_DEFAULT, **(o["spec"] if o else {})}
    action = spec[f"tier{tier}"]
    out = {"tier": tier, "action": action, "policy_version": o["version"] if o else 0, "policy_status": o["status"] if o else "builtin"}
    sh = [x for x in lifecycle.shadows("llm_dispatch", "default") if x["status"] == "shadow"]
    if sh:
        out["shadow_action"] = {**DISPATCH_DEFAULT, **sh[0]["spec"]}[f"tier{tier}"]  # 影子策略：只记录它会怎么做
    if action == "llm":
        layer = "tier2" if tier <= 2 else "tier3"
        out["model"] = model_for(layer, unit)
    return out


def policy() -> dict:
    """当前生产版调度策略（没有则为内置：全部调用大模型）。"""
    o = lifecycle.active("llm_dispatch", "default")
    return {"tiers": {**DISPATCH_DEFAULT, **({t: o["spec"][t] for t in TIERS if t in o["spec"]} if o else {})},
            "version": o["version"] if o else 0, "status": o["status"] if o else "builtin"}


# ---------------- 成本与质量统计 ----------------
def _prices() -> dict[str, tuple[float, float]]:
    out = {}
    for o in lifecycle.listing("llm_model"):
        if o["status"] in ("production", "canary", "shadow") and o["spec"].get("model"):
            out.setdefault(o["spec"]["model"], (float(o["spec"].get("price_in", 0)), float(o["spec"].get("price_out", 0))))
    return out


def model_stats(days: int = 30) -> list[dict]:
    import datetime as dt
    since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    pi, po = float(config.env("LLM_PRICE_IN", "0") or 0), float(config.env("LLM_PRICE_OUT", "0") or 0)
    prices = _prices()
    out = []
    for r in db.q("""SELECT model, COUNT(*) calls, SUM(ok=0) failed, SUM(prompt_tokens) pin, SUM(completion_tokens) pout,
                     COUNT(DISTINCT ref) refs FROM llm_calls WHERE created_at>=? AND cached=0 GROUP BY model""", (since,)):
        lat = [x["latency_ms"] for x in db.q("SELECT latency_ms FROM llm_calls WHERE model=? AND created_at>=? AND ok=1 AND cached=0 "
                                             "ORDER BY latency_ms", (r["model"], since))]
        a, b = prices.get(r["model"], (pi, po))
        cost = round(((r["pin"] or 0) * a + (r["pout"] or 0) * b) / 1e6, 4) if (a or b) else None
        out.append({**r, "error_rate": round((r["failed"] or 0) / r["calls"], 4) if r["calls"] else None,
                    "avg_ms": round(sum(lat) / len(lat)) if lat else None, "p95_ms": lat[int(0.95 * (len(lat) - 1))] if lat else None,
                    "est_cost": cost, "cost_per_case": round(cost / r["refs"], 5) if cost is not None and r["refs"] else None,
                    "allowed": r["model"] in allowed_models()})
    return out


def dispatch_stats(days: int = 30) -> dict:
    """各调度层案件数、调用大模型的比例（来自案件初筛记录）。"""
    import datetime as dt
    import json
    since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    out = {f"T{t}": {"cases": 0, "llm": 0, "human": 0} for t in (1, 2, 3)}
    for r in db.q("SELECT prescreen FROM cases WHERE kind='report' AND created_at>=? AND prescreen!='{}'", (since,)):
        d = json.loads(r["prescreen"] or "{}").get("dispatch")
        if d:
            s = out[f"T{d['tier']}"]
            s["cases"] += 1
            s[d["action"]] += 1
    return out


lifecycle.register_validator("llm_model", validate_model)
lifecycle.register_validator("prompt", validate_prompt)
lifecycle.register_validator("llm_dispatch", validate_dispatch)
lifecycle.register_check("llm_dispatch", _check_dispatch)
