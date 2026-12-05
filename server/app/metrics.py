"""统一指标口径（V0.3，任务书 13.3）。后台看板、评测报告、实验对比都用这一份，不允许各算各的。

三段分开算，每个案件在每一段只计一次（不重复计数）：
1. 初始分流（first_route）：初筛给出的第一去向。
2. 保护措施（protection）：是否临时隐藏过——和分流/结案正交，单独统计，不算结案。
3. 最终状态（final）：当前状态。

自动化闭环只算「规则/模型独立给出实体结论且已结束」的案件：
- 算：规则自动处罚(executed by rules)、研判+复核后自动驳回(dismissed by rules 且有 no_violation 研判/复用核实过的驳回)。
- 单列、不算自动化判定：合并/复用（去重结案）、不受理、转客服、证据不足结案。
- 不算：待补证、待人工、临时隐藏中、研判中，以及任何未经审核的状态。
"""
from __future__ import annotations

from collections import Counter

FIRST_ROUTES = ("reject", "customer_service", "merged", "reused_executed", "reused_dismissed", "needs_evidence",
                "human", "certain_execute", "investigate")
OPEN = {"received", "screening", "investigating", "pending_review", "executing", "needs_evidence", "appealed"}
CLOSED = {"executed", "dismissed", "merged", "revoked", "upheld", "closed_insufficient", "partial"}


def classify(r: dict) -> dict:
    """r 需要的键：status, decided_by, pre_next(初筛去向), hidden(仍被隐藏), protected(曾临时隐藏), llm_called, verdict_decision。"""
    st, by, nxt = r.get("status", ""), r.get("decided_by") or "", r.get("pre_next") or ""
    auto = by == "rules" or by == "" and st in ("merged",)
    out = {"first_route": nxt if nxt in FIRST_ROUTES else ("investigate" if r.get("llm_called") else "unknown"),
           "final": st, "protected": bool(r.get("protected")), "hidden_open": bool(r.get("hidden")) and st in OPEN}
    if st in OPEN:
        kind = "open"
    elif nxt in ("merged", "reused_executed", "reused_dismissed") and auto:
        kind = "dedupe_close"
    elif nxt in ("reject", "customer_service") and auto:
        kind = "not_accepted"
    elif st == "closed_insufficient":
        kind = "insufficient_close"
    elif st in ("executed", "dismissed") and by == "rules":
        kind = "auto_judgment"
    elif st in CLOSED and by.startswith("staff:"):
        kind = "human_close"
    else:
        kind = "other_close"
    out["closure"] = kind
    out["llm_called"] = bool(r.get("llm_called"))
    out["human_touched"] = by.startswith("staff:") or st == "pending_review"
    return out


def funnel(rows: list[dict]) -> dict:
    n = len(rows)
    cs = [classify(r) for r in rows]
    pct = lambda k: round(k / n, 4) if n else None  # noqa: E731
    first = Counter(c["first_route"] for c in cs)
    closure = Counter(c["closure"] for c in cs)
    return {
        "n": n,
        "first_route": {k: first.get(k, 0) for k in FIRST_ROUTES + ("unknown",) if first.get(k)},
        "final": dict(Counter(c["final"] for c in cs)),
        "closure": dict(closure),
        "protected": sum(c["protected"] for c in cs),
        "hidden_open": sum(c["hidden_open"] for c in cs),
        "auto_judgment_rate": pct(closure.get("auto_judgment", 0)),
        "dedupe_close_rate": pct(closure.get("dedupe_close", 0)),
        "open_rate": pct(closure.get("open", 0)),
        "needs_evidence_open": sum(c["final"] == "needs_evidence" for c in cs),
        "llm_rate": pct(sum(c["llm_called"] for c in cs)),
        "human_rate": pct(sum(c["human_touched"] for c in cs)),
        "note": "自动化判定率只算规则/模型独立结案；待补证、待人工、临时隐藏、证据不足结案、去重结案都不计入",
    }


def quality(rows: list[dict]) -> dict:
    """有标签时的质量指标（label: violation/no_violation/uncertain）。"""
    lab = lambda l: [r for r in rows if r.get("label") == l]  # noqa: E731
    pv = [r for r in rows if r.get("pred") == "violation"]
    vio, normal = lab("violation"), lab("no_violation")
    hr = [r for r in vio if r.get("scenario") in ("privacy", "fraud", "threat") or r.get("scene") in ("doxxing", "privacy", "fraud", "threat")]
    hr_miss = [r for r in hr if r.get("status") in ("dismissed", "closed_insufficient", "needs_evidence")
               or r.get("pre_next") == "reused_dismissed"]
    killed = [r for r in normal if r.get("status") == "executed" or r.get("hidden")]
    ad = [r for r in rows if r.get("status") == "dismissed" and r.get("decided_by") == "rules"]
    r_ = lambda a, b: round(a / b, 4) if b else None  # noqa: E731
    return {
        "precision": r_(sum(r["label"] == "violation" for r in pv), len(pv)),
        "recall": r_(sum(r.get("pred") == "violation" for r in vio), len(vio)),
        "high_risk_miss": r_(len(hr_miss), len(hr)), "high_risk_n": len(hr),
        "normal_kill": r_(len(killed), len(normal)),
        "auto_dismiss": len(ad), "auto_dismiss_wrong": sum(r["label"] != "no_violation" for r in ad),
        "auto_execute": sum(r.get("status") == "executed" and r.get("decided_by") == "rules" for r in rows),
        "auto_execute_wrong": sum(r.get("status") == "executed" and r.get("decided_by") == "rules" and r["label"] != "violation" for r in rows),
    }


def from_db() -> list[dict]:
    """线上案件 → classify 需要的行。"""
    import json

    from . import db
    out = []
    for c in db.q("SELECT status, decided_by, prescreen, actions, verdict FROM cases WHERE kind='report'"):
        pre = json.loads(c["prescreen"] or "{}")
        acts = json.loads(c["actions"] or "{}")
        v = json.loads(c["verdict"] or "{}")
        out.append({"status": c["status"], "decided_by": c["decided_by"], "pre_next": pre.get("next", ""),
                    "protected": bool(acts.get("protect")), "hidden": bool(acts.get("protect_hidden")),
                    "llm_called": bool(v) and v.get("source") != "hard_rule"})
    return out
