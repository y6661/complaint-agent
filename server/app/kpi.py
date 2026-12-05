"""V2 No.014 / No.015：统一指标字典与计算口径。策略实验、驾驶舱、质检报表都用这一份，不允许各算各的。

- 「人工最终结论」= 双人标注一致或仲裁后的标签（labels 表）；没有标注时，用人工定案结果代替：
  人工执行 / 申诉维持 / 部分撤销 → 违规，人工驳回 / 撤回处罚 → 不违规。规则自动结案且之后没有人工动作的案件没有人工结论，
  不进入精确率、召回率、误杀率、高危漏判率的分母（这会偏向「人看过的案件」，结论里如实标注 labeled_n）。
- 「系统判断」= 研判结论（verdict.decision）；没有研判时，规则自动处罚记为违规、规则自动驳回记为不违规。
- 没有足够样本时返回 None，不估算、不补数。
"""
from __future__ import annotations

import datetime as dt
import json

from . import db

METRICS = {
    "reports": {"name": "举报量", "formula": "窗口内受理的举报案件数", "view": "risk"},
    "high_risk_reports": {"name": "高危举报量", "formula": "场景属于高危或风险等级为高的举报案件数", "view": "risk"},
    "precision": {"name": "精确率", "formula": "系统判违规且人工最终违规 / 系统判违规（只算有人工结论的案件）", "view": "governance", "labels": True},
    "recall": {"name": "召回率", "formula": "系统判违规且人工最终违规 / 人工最终违规", "view": "governance", "labels": True},
    "fpr": {"name": "误杀率（FPR）", "formula": "系统判违规但人工最终不违规 / 人工最终不违规", "view": "governance", "labels": True},
    "high_risk_miss": {"name": "高危漏判率", "formula": "高危案件中人工最终违规、系统未判违规的比例", "view": "governance", "labels": True},
    "human_rate": {"name": "人工介入率", "formula": "由人工作出最终决定的已结案件 / 已结案件", "view": "human"},
    "llm_rate": {"name": "大模型介入率", "formula": "调用了大模型研判的案件 / 举报案件", "view": "ai"},
    "auto_close_rate": {"name": "有效自动闭环率", "formula": "规则/模型独立结案且没有被申诉推翻或撤回 / 已结案件", "view": "governance"},
    "appeal_overturn": {"name": "申诉改判率", "formula": "申诉成立（全部撤销或部分撤销）/ 已处理申诉", "view": "governance"},
    "tokens_per_case": {"name": "单案 token", "formula": "窗口内研判用途的 token 总数 / 举报案件数", "view": "cost"},
    "cost_per_case": {"name": "单案成本", "formula": "按 LLM_PRICE_IN / LLM_PRICE_OUT 估算的研判费用 / 举报案件数；没配价格时为空", "view": "cost"},
    "p95_hours": {"name": "P95 处理时长（小时）", "formula": "已结案件从受理到最终决定的时长 95 分位", "view": "cost"},
    "handling_p50_min": {"name": "单案人工处理时长 P50（分钟）", "formula": "分配审核到人工决定的时长中位数（只算分配过的案件）", "view": "human"},
    "qa_pass_rate": {"name": "质检合格率", "formula": "质检判定合格 / 已质检", "view": "human"},
    "sla_overdue": {"name": "超时待审", "formula": "当前待人工处理且已超过 SLA 的案件数", "view": "human"},
}

HIGH_LABEL = {"executed": "violation", "upheld": "violation", "appealed": "violation", "partial": "violation",
              "dismissed": "no_violation", "revoked": "no_violation"}


def _ts(s: str | None):
    try:
        return dt.datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def since(days: int) -> str:
    return (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def pct(values: list[float], p: float):
    if not values:
        return None
    v = sorted(values)
    k = min(len(v) - 1, max(0, int(round(p * (len(v) - 1)))))
    return round(v[k], 2)


def rows(start: str = "", end: str = "", scenario: str = "", rule: str = "", ids: list[int] | None = None) -> list[dict]:
    """举报案件 + 计算口径需要的字段。"""
    from . import rules
    cfg = rules.load_cfg()
    where, args = ["kind='report'"], []
    if start:
        where.append("created_at>=?"); args.append(start)  # noqa: E702
    if end:
        where.append("created_at<?"); args.append(end)  # noqa: E702
    if scenario:
        where.append("scenario=?"); args.append(scenario)  # noqa: E702
    if rule:
        where.append("final_rule=?"); args.append(rule)  # noqa: E702
    if ids is not None:
        if not ids:
            return []
        where.append(f"id IN ({','.join('?' * len(ids))})"); args += list(ids)  # noqa: E702
    cs = db.q(f"""SELECT c.id, c.no, c.status, c.decided_by, c.scenario, c.final_rule, c.final_penalty, c.verdict, c.prescreen,
                  c.actions, c.priority, c.created_at, c.updated_at,
                  (SELECT MIN(a.created_at) FROM audit a WHERE a.case_id=c.id AND a.actor=c.decided_by AND c.decided_by!='') decided_at,
                  (SELECT MAX(a.created_at) FROM audit a WHERE a.case_id=c.id AND a.action='分配审核') assigned_at
                  FROM cases c WHERE {' AND '.join(where)}""", tuple(args))
    if not cs:
        return []
    marks = ",".join("?" * len(cs))
    lab: dict[int, list] = {}
    for r in db.q(f"SELECT * FROM labels WHERE case_id IN ({marks}) ORDER BY id", tuple(c["id"] for c in cs)):
        lab.setdefault(r["case_id"], []).append(r)
    appeals = {r["parent_case"]: r["status"] for r in
               db.q(f"SELECT parent_case, status FROM cases WHERE kind='appeal' AND parent_case IN ({marks})", tuple(c["id"] for c in cs))}
    from . import labels as lb
    out = []
    for c in cs:
        v = json.loads(c["verdict"] or "{}")
        pre = json.loads(c["prescreen"] or "{}")
        acts = json.loads(c["actions"] or "{}")
        st, by = c["status"], c["decided_by"] or ""
        label, label_src = None, ""
        if lab.get(c["id"]):
            s = lb._state(lab[c["id"]], None)
            if s["final"] in ("violation", "no_violation"):
                label, label_src = s["final"], "labels"
        if label is None and (by.startswith("staff:") or appeals.get(c["id"]) in ("upheld", "revoked", "partial")):
            label, label_src = HIGH_LABEL.get(st), "human_decision"
        pred = v.get("decision") if v.get("decision") in ("violation", "no_violation") else None
        if pred is None and by == "rules":
            pred = {"executed": "violation", "dismissed": "no_violation"}.get(st)
        high = (c["scenario"] in cfg.get("high_risk_scenarios", []) or (pre.get("risk") or {}).get("risk_level") == "高"
                or c["priority"] == 0 or bool((pre.get("features") or {}).get("high_risk")))
        t0, td, ta = _ts(c["created_at"]), _ts(c["decided_at"]), _ts(c["assigned_at"])
        out.append({"id": c["id"], "no": c["no"], "status": st, "decided_by": by, "scenario": c["scenario"], "rule": c["final_rule"],
                    "label": label, "label_src": label_src, "pred": pred, "high_risk": high,
                    "llm_called": bool(v) and v.get("source") != "hard_rule",
                    "closed": st in ("executed", "dismissed", "merged", "revoked", "upheld", "closed_insufficient", "appealed", "partial"),
                    "appeal": appeals.get(c["id"]), "hidden": bool(acts.get("protect_hidden")),
                    "hours": round((td - t0).total_seconds() / 3600, 3) if t0 and td and td >= t0 else None,
                    "handling_min": round((td - ta).total_seconds() / 60, 2) if ta and td and td >= ta and by.startswith("staff:") else None,
                    "created_at": c["created_at"]})
    return out


def compute(rs: list[dict], start: str = "", end: str = "") -> dict:
    n = len(rs)
    r_ = lambda a, b: round(a / b, 4) if b else None  # noqa: E731
    lab = [r for r in rs if r["label"] in ("violation", "no_violation") and r["pred"]]
    tp = sum(r["pred"] == "violation" and r["label"] == "violation" for r in lab)
    fp = sum(r["pred"] == "violation" and r["label"] == "no_violation" for r in lab)
    fn = sum(r["pred"] != "violation" and r["label"] == "violation" for r in lab)
    tn = sum(r["pred"] != "violation" and r["label"] == "no_violation" for r in lab)
    hr = [r for r in lab if r["high_risk"] and r["label"] == "violation"]
    closed = [r for r in rs if r["closed"]]
    auto = [r for r in closed if r["decided_by"] == "rules" and r["status"] in ("executed", "dismissed") and r["appeal"] not in ("revoked", "partial")]
    ap = [r for r in rs if r["appeal"] in ("upheld", "revoked", "partial")]
    tok = cost = None
    if start:
        q = db.one("""SELECT SUM(prompt_tokens) pin, SUM(completion_tokens) pout FROM llm_calls WHERE purpose!='chat' AND created_at>=?"""
                   + (" AND created_at<?" if end else ""), (start, end) if end else (start,))
        from . import config
        pi, po = float(config.env("LLM_PRICE_IN", "0") or 0), float(config.env("LLM_PRICE_OUT", "0") or 0)
        t = (q["pin"] or 0) + (q["pout"] or 0)
        tok = round(t / n, 1) if n else None
        cost = round(((q["pin"] or 0) * pi + (q["pout"] or 0) * po) / 1e6 / n, 6) if n and (pi or po) else None
    return {
        "n": n, "labeled_n": len(lab), "closed_n": len(closed),
        "reports": n, "high_risk_reports": sum(r["high_risk"] for r in rs),
        "precision": r_(tp, tp + fp), "recall": r_(tp, tp + fn), "fpr": r_(fp, fp + tn),
        "high_risk_miss": r_(sum(r["pred"] != "violation" for r in hr), len(hr)), "high_risk_labeled_n": len(hr),
        "human_rate": r_(sum(r["decided_by"].startswith("staff:") for r in closed), len(closed)),
        "llm_rate": r_(sum(r["llm_called"] for r in rs), n),
        "auto_close_rate": r_(len(auto), len(closed)),
        "appeal_overturn": r_(sum(r["appeal"] in ("revoked", "partial") for r in ap), len(ap)), "appeals_n": len(ap),
        "tokens_per_case": tok, "cost_per_case": cost,
        "p95_hours": pct([r["hours"] for r in rs if r["hours"] is not None], 0.95),
        "handling_p50_min": pct([r["handling_min"] for r in rs if r["handling_min"] is not None], 0.5),
        "handling_p95_min": pct([r["handling_min"] for r in rs if r["handling_min"] is not None], 0.95),
        "confusion": {"tp": tp, "fp": fp, "fn": fn, "tn": tn},
    }


def window(days: int = 30, **filters) -> dict:
    start = since(days)
    return compute(rows(start=start, **filters), start)
