"""V2 No.015：治理驾驶舱（五个视图）、智能告警、指标分析。

- 五个视图：风险态势、治理效果、AI 能力、人工运营、技术与成本。所有比率指标都来自 kpi（统一口径），
  指标字典见 kpi.METRICS；没有数据时显示为空，不估算。
- 分析：多维筛选（场景、规则、时间窗口）、趋势对比（本期 vs 上期）、下钻（指标 → 案件列表）、
  AI 贡献（研判意见与人工结论的一致率、规则/模型独立结案量）、消融（融合层影子路径与实际路径不同的案件）、版本对比（场景矩阵版本、模型版本）。
- 智能告警：不预设业务阈值（产品设计要求目标阈值来自真实数据），全部和自己的历史比较：
  计数类（举报量、某类风险、token 用量）用「过去 14 天日均 + 3 倍标准差」，并要求至少 min_count 条；
  比率类（误杀率、高危漏判率、接口失败率）用两比例 z 检验（本期 vs 历史，p < 0.01），并要求有人工结论的样本数足够；
  积压用审核策略里的 SLA；任务失败（训练、执行补偿、工作流）只要出现就提示。
  灵敏度可在 rules.json 的 alert_sensitivity 调整（sigma / min_count / p_value）。告警只提示，不触发任何处置。
"""
from __future__ import annotations

import datetime as dt
import math
from collections import Counter

from . import db, kpi


def _days_ago(n: float) -> str:
    return (dt.datetime.now() - dt.timedelta(days=n)).strftime("%Y-%m-%d %H:%M:%S")


def _sens() -> dict:
    from . import rules
    s = rules.load_cfg().get("alert_sensitivity") or {}
    return {"sigma": float(s.get("sigma", 3)), "min_count": int(s.get("min_count", 10)), "p_value": float(s.get("p_value", 0.01)),
            "baseline_days": int(s.get("baseline_days", 14))}


# ---------------- 视图 ----------------
def risk_view(days: int, scenario: str = "", rule: str = "") -> dict:
    rs = kpi.rows(start=kpi.since(days), scenario=scenario, rule=rule)
    daily = Counter(r["created_at"][:10] for r in rs)
    ev = db.q("SELECT source, COUNT(*) n FROM risk_events WHERE status='open' GROUP BY source")
    acc = db.q("""SELECT accused, COUNT(*) n FROM cases WHERE kind='report' AND created_at>=? AND accused!='' GROUP BY accused
                  ORDER BY n DESC LIMIT 10""", (kpi.since(days),))
    return {"reports": len(rs), "high_risk": sum(r["high_risk"] for r in rs), "daily": dict(sorted(daily.items())),
            "by_scenario": dict(Counter(r["scenario"] or "未分类" for r in rs).most_common()),
            "open_events": {r["source"]: r["n"] for r in ev}, "top_accused": acc,
            "protected_open": sum(r["hidden"] and not r["closed"] for r in rs)}


def governance_view(days: int, scenario: str = "", rule: str = "") -> dict:
    from . import metrics
    start = kpi.since(days)
    m = kpi.compute(kpi.rows(start=start, scenario=scenario, rule=rule), start)
    ex = db.q("SELECT status, COUNT(*) n FROM executions WHERE created_at>=? GROUP BY status", (start,))
    return {"kpi": {k: m[k] for k in ("precision", "recall", "fpr", "high_risk_miss", "auto_close_rate", "appeal_overturn",
                                      "labeled_n", "closed_n", "appeals_n", "confusion")},
            "funnel": metrics.funnel([r for r in metrics.from_db()]), "executions": {r["status"]: r["n"] for r in ex}}


def ai_view(days: int, scenario: str = "", rule: str = "") -> dict:
    start = kpi.since(days)
    rs = kpi.rows(start=start, scenario=scenario, rule=rule)
    staff = [r for r in rs if r["decided_by"].startswith("staff:") and r["pred"] and r["label"]]
    agree = sum(r["pred"] == r["label"] for r in staff)
    levels = db.q("SELECT level, COUNT(*) n FROM decision_records WHERE created_at>=? GROUP BY level", (start,))
    scenes = db.q("""SELECT scene_code, scene_version, COUNT(*) n, SUM(conflicts!='[]') conflicts FROM decision_records
                     WHERE created_at>=? GROUP BY scene_code, scene_version ORDER BY scene_code, scene_version""", (start,))
    ab = db.q("""SELECT enforced_path, shadow_path, COUNT(*) n FROM routing_log WHERE created_at>=? AND shadow_path IS NOT NULL
                 AND shadow_path!='' AND shadow_path!=enforced_path GROUP BY enforced_path, shadow_path""", (start,))
    ml = db.q("""SELECT model, version, status, COUNT(*) n FROM ml_inferences WHERE created_at>=? GROUP BY model, version, status""", (start,))
    return {"llm_rate": kpi.compute(rs)["llm_rate"],
            "ai_human_agreement": round(agree / len(staff), 4) if staff else None, "ai_human_n": len(staff),
            "auto_decided": sum(r["decided_by"] == "rules" for r in rs),
            "evidence_levels": {r["level"]: r["n"] for r in levels}, "scene_versions": scenes,
            "ablation": {"note": "融合层影子路径（加入模型 / 检索信号后会走的路径）与实际路径不同的案件；影子不改变去向",
                         "diffs": ab, "n": sum(r["n"] for r in ab)},
            "model_versions": ml}


def human_view(days: int) -> dict:
    from . import reviewops
    start = kpi.since(days)
    rs = kpi.rows(start=start)
    m = kpi.compute(rs, start)
    q = reviewops.queue(limit=10000)
    by_reviewer = Counter(r["decided_by"] for r in rs if r["decided_by"].startswith("staff:"))
    return {"queue": len(q), "overdue": sum(x["overdue"] for x in q), "queue_by_risk": dict(Counter(x["risk"] for x in q)),
            "unassigned": sum(not x["assignee"] for x in q), "load": reviewops._load(),
            "human_rate": m["human_rate"], "handling_p50_min": m["handling_p50_min"], "handling_p95_min": m["handling_p95_min"],
            "decisions_by_reviewer": dict(by_reviewer), "qa": reviewops.qa_stats(days)}


def cost_view(days: int) -> dict:
    from . import llm
    start = kpi.since(days)
    m = kpi.compute(kpi.rows(start=start), start)
    lat = [r["latency_ms"] for r in db.q("SELECT latency_ms FROM llm_calls WHERE created_at>=? AND ok=1 AND cached=0", (start,))]
    calls = db.one("SELECT COUNT(*) n, SUM(ok=0) f FROM llm_calls WHERE created_at>=?", (start,))
    return {"llm": llm.cost_stats(days), "llm_calls": calls["n"], "llm_failed": calls["f"] or 0,
            "llm_p95_ms": kpi.pct(lat, 0.95), "tokens_per_case": m["tokens_per_case"], "cost_per_case": m["cost_per_case"],
            "case_p95_hours": m["p95_hours"],
            "tasks": {"training_failed": db.one("SELECT COUNT(*) n FROM training_jobs WHERE status='failed' AND created_at>=?", (start,))["n"],
                      "execution_issues": db.one("""SELECT COUNT(*) n FROM executions WHERE status IN ('compensation_pending','compensated')
                                                    AND created_at>=?""", (start,))["n"],
                      "workflow_errors": db.one("SELECT COUNT(*) n FROM workflow_runs WHERE status='error' AND created_at>=?", (start,))["n"]}}


def overview(days: int = 30, scenario: str = "", rule: str = "") -> dict:
    return {"days": days, "filters": {"scenario": scenario, "rule": rule},
            "risk": risk_view(days, scenario, rule), "governance": governance_view(days, scenario, rule),
            "ai": ai_view(days, scenario, rule), "human": human_view(days), "cost": cost_view(days),
            "alerts": alerts(), "dictionary": kpi.METRICS}


def trend(days: int = 7, scenario: str = "", rule: str = "") -> dict:
    now, mid, old = kpi.since(0), kpi.since(days), kpi.since(2 * days)
    cur = kpi.compute(kpi.rows(start=mid, scenario=scenario, rule=rule), mid, now)
    prev = kpi.compute(kpi.rows(start=old, end=mid, scenario=scenario, rule=rule), old, mid)
    keys = [k for k in kpi.METRICS if k in cur]
    return {"days": days, "current": {k: cur[k] for k in keys}, "previous": {k: prev[k] for k in keys},
            "delta": {k: round(cur[k] - prev[k], 4) if isinstance(cur[k], (int, float)) and isinstance(prev[k], (int, float)) else None
                      for k in keys}}


DRILL = {"false_kill": "误杀（系统判违规、人工最终不违规）", "missed": "漏判（人工最终违规、系统未判违规）",
         "high_risk_missed": "高危漏判", "overturned": "申诉改判", "human": "人工定案", "auto": "规则 / 模型自动结案",
         "overdue": "超时待审"}


def drill(kind: str, days: int = 30, scenario: str = "", rule: str = "") -> list[dict]:
    if kind not in DRILL:
        raise ValueError("下钻类型只能是：" + "/".join(DRILL))
    if kind == "overdue":
        from . import reviewops
        return [x for x in reviewops.queue(limit=10000) if x["overdue"]]
    rs = kpi.rows(start=kpi.since(days), scenario=scenario, rule=rule)
    f = {"false_kill": lambda r: r["pred"] == "violation" and r["label"] == "no_violation",
         "missed": lambda r: r["label"] == "violation" and r["pred"] and r["pred"] != "violation",
         "high_risk_missed": lambda r: r["high_risk"] and r["label"] == "violation" and r["pred"] and r["pred"] != "violation",
         "overturned": lambda r: r["appeal"] in ("revoked", "partial"),
         "human": lambda r: r["closed"] and r["decided_by"].startswith("staff:"),
         "auto": lambda r: r["closed"] and r["decided_by"] == "rules"}[kind]
    return [{k: r[k] for k in ("id", "no", "status", "scenario", "rule", "pred", "label", "label_src", "decided_by", "created_at")}
            for r in rs if f(r)][:500]


# ---------------- 告警 ----------------
def _daily_counts(sql: str, args: tuple, days: int) -> list[float]:
    """过去 days 天（不含最近 24 小时）每天的计数。"""
    out = []
    for i in range(1, days + 1):
        out.append(float(db.one(sql, (*args, _days_ago(i + 1), _days_ago(i)))["n"] or 0))
    return out


def _spike(cur: float, hist: list[float], s: dict) -> dict | None:
    if not hist:
        return None
    mu = sum(hist) / len(hist)
    sd = math.sqrt(sum((x - mu) ** 2 for x in hist) / len(hist))
    limit = mu + s["sigma"] * max(sd, 1.0)
    if cur >= s["min_count"] and cur > limit:
        return {"value": cur, "baseline_mean": round(mu, 2), "baseline_sd": round(sd, 2), "limit": round(limit, 2),
                "method": f"近 24 小时 > 过去 {len(hist)} 天日均 + {s['sigma']:g}σ，且不少于 {s['min_count']}"}
    return None


def _ztest(x1: int, n1: int, x0: int, n0: int, s: dict, min_n: int = 30) -> dict | None:
    if n1 < min_n or n0 < min_n:
        return None
    p1, p0 = x1 / n1, x0 / n0
    p = (x1 + x0) / (n1 + n0)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n0)) if 0 < p < 1 else 0
    if not se or p1 <= p0:
        return None
    z = (p1 - p0) / se
    pv = 0.5 * math.erfc(z / math.sqrt(2))
    if pv < s["p_value"]:
        return {"value": round(p1, 4), "baseline": round(p0, 4), "n": n1, "baseline_n": n0, "p": round(pv, 5),
                "method": f"两比例 z 检验，本期高于历史（p < {s['p_value']:g}）"}
    return None


def alerts() -> list[dict]:
    s = _sens()
    B = s["baseline_days"]
    out = []

    def add(key, name, level, info, msg):
        if info:
            out.append({"key": key, "name": name, "level": level, **info, "message": msg})

    q = "SELECT COUNT(*) n FROM cases WHERE kind='report' AND created_at>=? AND created_at<?"
    cur = db.one("SELECT COUNT(*) n FROM cases WHERE kind='report' AND created_at>=?", (_days_ago(1),))["n"]
    add("report_surge", "举报量激增", "warning", _spike(cur, _daily_counts(q, (), B), s), "近 24 小时举报量明显高于历史水平")
    for r in db.q("SELECT scenario, COUNT(*) n FROM cases WHERE kind='report' AND created_at>=? GROUP BY scenario", (_days_ago(1),)):
        qs = "SELECT COUNT(*) n FROM cases WHERE kind='report' AND scenario=? AND created_at>=? AND created_at<?"
        add(f"risk_spike:{r['scenario']}", f"风险类型突增：{r['scenario'] or '未分类'}", "warning",
            _spike(r["n"], _daily_counts(qs, (r["scenario"],), B), s), "某类风险近 24 小时明显增多")
    rc, rb = kpi.rows(start=kpi.since(7)), kpi.rows(start=kpi.since(35), end=kpi.since(7))
    lab = lambda rs, f: [r for r in rs if r["label"] in ("violation", "no_violation") and r["pred"] and f(r)]  # noqa: E731
    neg_c, neg_b = lab(rc, lambda r: r["label"] == "no_violation"), lab(rb, lambda r: r["label"] == "no_violation")
    add("fpr", "误杀率异常", "critical", _ztest(sum(r["pred"] == "violation" for r in neg_c), len(neg_c),
                                           sum(r["pred"] == "violation" for r in neg_b), len(neg_b), s),
        "近 7 天误杀率显著高于前 4 周")
    hc = lab(rc, lambda r: r["high_risk"] and r["label"] == "violation")
    hb = lab(rb, lambda r: r["high_risk"] and r["label"] == "violation")
    add("high_risk_miss", "高危漏判率上升", "critical", _ztest(sum(r["pred"] != "violation" for r in hc), len(hc),
                                                         sum(r["pred"] != "violation" for r in hb), len(hb), s, 20),
        "近 7 天高危漏判率显著高于前 4 周")
    from . import reviewops
    od = [x for x in reviewops.queue(limit=10000) if x["overdue"]]
    if od:
        out.append({"key": "backlog", "name": "人工队列积压 / SLA 超时",
                    "level": "critical" if any(x["risk"] in reviewops.HIGH for x in od) else "warning",
                    "value": len(od), "method": "超过响应或处理时限（运维参数 review_sla）的待审案件；只告警和升级，不自动处罚",
                    "message": f"{len(od)} 个案件超过 SLA（响应超时 {sum(x['response_overdue'] for x in od)}，处理超时 "
                               f"{sum(x['handle_overdue'] for x in od)}）", "cases": [x["no"] for x in od[:20]]})
    tq = "SELECT SUM(prompt_tokens+completion_tokens) n FROM llm_calls WHERE created_at>=? AND created_at<?"
    tcur = db.one("SELECT SUM(prompt_tokens+completion_tokens) n FROM llm_calls WHERE created_at>=?", (_days_ago(1),))["n"] or 0
    add("model_cost", "模型成本异常", "warning", _spike(tcur, _daily_counts(tq, (), B), {**s, "min_count": max(s["min_count"], 1000)}),
        "近 24 小时大模型 token 用量明显高于历史")
    fc = db.one("SELECT COUNT(*) n, SUM(ok=0) f FROM llm_calls WHERE created_at>=?", (_days_ago(1),))
    fb = db.one("SELECT COUNT(*) n, SUM(ok=0) f FROM llm_calls WHERE created_at>=? AND created_at<?", (_days_ago(B + 1), _days_ago(1)))
    info = _ztest(fc["f"] or 0, fc["n"], fb["f"] or 0, fb["n"], s, 20)
    if not info and (fc["f"] or 0) >= 3 and not (fb["f"] or 0):
        info = {"value": fc["f"], "method": "历史没有失败，近 24 小时失败 ≥ 3 次"}
    add("api_failure", "接口失败", "warning", info, "大模型接口失败率上升")
    tasks = {"training_failed": db.one("SELECT COUNT(*) n FROM training_jobs WHERE status='failed' AND created_at>=?", (_days_ago(1),))["n"],
             "execution_compensation": db.one("SELECT COUNT(*) n FROM executions WHERE status='compensation_pending'")["n"],
             "workflow_error": db.one("SELECT COUNT(*) n FROM workflow_runs WHERE status='error' AND created_at>=?", (_days_ago(1),))["n"],
             "execution_anomaly": db.one("""SELECT COUNT(*) n FROM risk_events WHERE source='execution' AND status='open'""")["n"]}
    if any(tasks.values()):
        out.append({"key": "task_failure", "name": "任务失败", "level": "critical" if tasks["execution_compensation"] else "warning",
                    "value": sum(tasks.values()), "detail": tasks, "method": "出现即提示",
                    "message": "；".join(f"{k} {v}" for k, v in tasks.items() if v)})
    return out


