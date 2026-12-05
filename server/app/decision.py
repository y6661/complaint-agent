"""多信号融合与分流（V0.7）：透明决策矩阵 + 分流日志。

不把未经校准的分数相加。每个信号先离散成「强/弱/无」的档位，再按一张有序的条件表（矩阵）决定路径；
第一条满足的行胜出，日志里写明是哪一行、用了哪些信号。

九条路径（任务书第九章）：
  1 rule_close        确定性规则独立结案（不受理/转客服/确定性处罚候选，处罚仍需统一复核闸门）
  2 reuse             历史结论安全复用（合并、复用处罚、复用驳回）
  3 ml_assist         轻量模型辅助结案
  4 vector_assist     向量案例辅助结案
  5 joint             规则与模型联合研判（不调 LLM，带全部信号进人工队列）
  6 llm_deep          LLM 深度研判
  7 needs_evidence    待补充证据
  8 high_risk_human   高风险人工审核
  9 appeal_review     人工申诉复核

实际执行的路径（enforced_path）目前只由规则层决定；路径 3/4/5 依赖的模型和检索信号都是合成数据训练/验证的，
只计算「影子路径」（shadow_path）写日志，用于离线评估它们能替代多少 LLM 调用、会不会出错。
切成生效需要：真实人工标注数据上评测达标 + cfg.fusion.shadow_signals=false（人工操作，写审计）。
"""
from __future__ import annotations

import json

from . import db

PATHS = {"rule_close": "确定性规则独立结案", "reuse": "历史结论安全复用", "ml_assist": "轻量模型辅助结案",
         "vector_assist": "向量案例辅助结案", "joint": "规则与模型联合研判", "llm_deep": "LLM 深度研判",
         "needs_evidence": "待补充证据", "high_risk_human": "高风险人工审核", "appeal_review": "人工申诉复核"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS routing_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, enforced_path TEXT, shadow_path TEXT, matrix_row TEXT,
  strategy TEXT, signals TEXT, rules TEXT, model TEXT, retrieval TEXT, counter_evidence TEXT, risk_level TEXT,
  reason TEXT, versions TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_routing_case ON routing_log(case_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

PRE_TO_PATH = {"reject": "rule_close", "customer_service": "rule_close", "certain_execute": "rule_close",
               "merged": "reuse", "reused_executed": "reuse", "reused_dismissed": "reuse",
               "needs_evidence": "needs_evidence", "human": "high_risk_human", "investigate": "llm_deep"}


def tier(x: float | None, hi: float, lo: float) -> str:
    if x is None:
        return "none"
    return "strong_pos" if x >= hi else ("strong_neg" if x <= lo else "weak")


def discretize(f: dict, pre: dict, ml_sig: dict, vec_sig: dict, fusion: dict) -> dict:
    risk = pre.get("risk") or {}
    any_p = (ml_sig.get("ml_scores") or {}).get("any")
    vv, vn = vec_sig.get("vec_violation_sim", 0.0), vec_sig.get("vec_normal_sim", 0.0)
    vh = fusion.get("vec_high", 0.8)
    return {
        "rule_next": pre.get("next"),
        "risk_level": risk.get("risk_level", "无"),
        "high_risk_scene": bool(f.get("high_risk")),
        "evidence_complete": bool(f.get("target_has_text")) and not f.get("injection"),
        "injection": bool(f.get("injection")),
        "lexicon_hit": any(f.get("lex_" + k) for k in ("fraud", "threat", "insult", "porn", "marketing", "address")),
        "asset_hit": bool(f.get("asset_hits")),
        "asset_exempt": bool(f.get("asset_exempt")),
        "quoted_only": any(f.get("quoted_" + k) for k in ("insult", "threat", "fraud")),
        "ml_content": tier(any_p, fusion.get("ml_high", 0.85), fusion.get("ml_low", 0.15)),
        "ml_behavior": tier(ml_sig.get("ml_behavior"), 0.85, 0.15),
        "ml_report_malicious": tier(ml_sig.get("ml_malicious_report"), 0.85, 0.15),
        "vec": "violation_close" if vv >= vh and vv - vn >= 0.1 else ("normal_close" if vn >= vh and vn - vv >= 0.1 else "none"),
        "short_text": (f.get("text_len") or 0) <= 6,
    }


# 决策矩阵：有序，第一条满足的胜出。每行 (编号, 条件, 路径, 说明)
MATRIX = [
    ("M01", lambda s, k: k == "appeal", "appeal_review", "申诉案件一律人工复核"),
    ("M02", lambda s, k: s["rule_next"] in ("reject", "customer_service"), "rule_close", "受理校验规则结案"),
    ("M03", lambda s, k: s["rule_next"] in ("merged", "reused_executed", "reused_dismissed"), "reuse", "同内容同版本历史结论复用"),
    ("M04", lambda s, k: s["rule_next"] == "needs_evidence", "needs_evidence", "信息不足，等补证"),
    ("M05", lambda s, k: s["rule_next"] == "certain_execute", "rule_close", "确定性规则处罚候选（仍经统一复核闸门）"),
    ("M06", lambda s, k: s["rule_next"] == "human" or s["injection"], "high_risk_human", "规则要求人工 / 疑似注入"),
    ("M07", lambda s, k: s["risk_level"] == "高" or s["high_risk_scene"], "high_risk_human", "高风险：保留人工最终决定（研判结论只作参考）"),
    # 以下为影子路径：只在融合信号生效后才可能成为实际路径
    ("M08", lambda s, k: s["quoted_only"] or s["short_text"], "llm_deep", "引用/反讽/短文本需要语义理解"),
    ("M09", lambda s, k: s["ml_content"] == "strong_pos" and s["vec"] == "violation_close" and s["lexicon_hit"]
     and s["evidence_complete"] and not s["asset_exempt"], "joint", "规则词库 + 内容模型 + 相似违规案例三方一致 → 联合研判（人工确认，不调 LLM）"),
    ("M10", lambda s, k: s["ml_content"] == "strong_neg" and s["vec"] == "normal_close" and not s["lexicon_hit"]
     and not s["asset_hit"] and s["evidence_complete"], "vector_assist", "模型低分 + 相似正常案例 + 无风险词/资产 → 辅助驳回（仍经复核闸门）"),
    ("M11", lambda s, k: s["ml_content"] == "strong_neg" and not s["lexicon_hit"] and not s["asset_hit"] and s["evidence_complete"],
     "ml_assist", "模型低分且无任何风险信号 → 辅助驳回候选（仍经复核闸门）"),
    ("M99", lambda s, k: True, "llm_deep", "其余：LLM 深度研判"),
]
SHADOW_ONLY = {"M08", "M09", "M10", "M11"}


def decide(case: dict, f: dict, pre: dict, ml_sig: dict | None = None, vec_sig: dict | None = None, cfg: dict | None = None) -> dict:
    from . import rules
    cfg = cfg or rules.load_cfg()
    fusion = cfg.get("fusion") or {}
    ml_sig, vec_sig = ml_sig or {}, vec_sig or {}
    s = discretize(f, pre, ml_sig, vec_sig, fusion)
    row = next(r for r in MATRIX if r[1](s, case.get("kind", "report")))
    enforced = PRE_TO_PATH.get(pre.get("next"), "llm_deep") if case.get("kind", "report") == "report" else "appeal_review"
    shadow = row[2]
    use_signals = not fusion.get("shadow_signals", True)
    live_scores = ml_sig.get("enforced") or {}
    active_content = (ml_sig.get("ml_status") or {}).get("content")
    if (use_signals and pre.get("next") == "investigate" and isinstance(active_content, dict)
            and active_content.get("status") == "active" and active_content.get("eligible") is True):
        live = discretize(f, pre, live_scores, vec_sig, fusion)
        live_row = next(r for r in MATRIX if r[1](live, case.get("kind", "report")))
        if live_row[0] in SHADOW_ONLY:
            enforced = live_row[2]
    risk = pre.get("risk") or {}
    counter = []
    if s["asset_exempt"]:
        counter.append("命中豁免/正常实体资产")
    if s["vec"] == "normal_close":
        counter.append("与已确认正常案例高度相似")
    if s["quoted_only"]:
        counter.append("风险词只出现在引用里")
    if s["ml_content"] == "strong_neg":
        counter.append("内容模型低分")
    rec = {
        "enforced_path": enforced, "shadow_path": shadow, "matrix_row": row[0], "strategy": "rules_first" if not use_signals else "fusion",
        "signals": s, "rules": [m["id"] for m in risk.get("matched_rules", [])] + ([pre["rule"]] if pre.get("rule") else []),
        "model": {"scores": ml_sig.get("ml_scores"), "effective_scores": live_scores.get("ml_scores"), "behavior": ml_sig.get("ml_behavior"),
                  "malicious_report": ml_sig.get("ml_malicious_report"), "status": ml_sig.get("ml_status")},
        "retrieval": vec_sig.get("vec_top", []), "counter_evidence": counter, "risk_level": risk.get("risk_level", ""),
        "reason": f"{row[0]} {row[3]}" + ("" if enforced == shadow else f"（实际按规则层：{PATHS[enforced]}）"),
        "versions": {"rules": case.get("rules_version", ""), "features": f.get("_fv", ""),
                     "models": {k: (v or {}).get("version") for k, v in (ml_sig.get("ml_status") or {}).items() if isinstance(v, dict)}},
    }
    if case.get("id"):
        db.x("""INSERT INTO routing_log(case_id,enforced_path,shadow_path,matrix_row,strategy,signals,rules,model,retrieval,counter_evidence,
                risk_level,reason,versions,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
             (case["id"], rec["enforced_path"], rec["shadow_path"], rec["matrix_row"], rec["strategy"], json.dumps(s, ensure_ascii=False),
              json.dumps(rec["rules"], ensure_ascii=False), json.dumps(rec["model"], ensure_ascii=False),
              json.dumps(rec["retrieval"], ensure_ascii=False), json.dumps(counter, ensure_ascii=False), rec["risk_level"], rec["reason"],
              json.dumps(rec["versions"], ensure_ascii=False), db.now()))
    return rec


def log_of(case_id: int) -> list[dict]:
    rows = db.q("SELECT * FROM routing_log WHERE case_id=? ORDER BY id", (case_id,))
    for r in rows:
        for k in ("signals", "rules", "model", "retrieval", "counter_evidence", "versions"):
            r[k] = json.loads(r[k] or "null")
    return rows


def shadow_report(days: int = 30) -> dict:
    """影子路径 vs 实际路径：如果融合信号生效，能少调多少次 LLM，以及影子路径与人工最终结论的一致率。"""
    import datetime as dt
    since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.q("""SELECT r.enforced_path, r.shadow_path, r.matrix_row, c.status, c.decided_by FROM routing_log r
                   JOIN cases c ON c.id=r.case_id WHERE r.created_at>=?""", (since,))
    out: dict = {"n": len(rows), "by_row": {}, "llm_avoidable": 0}
    for r in rows:
        b = out["by_row"].setdefault(r["matrix_row"], {"n": 0, "enforced": {}, "staff_violation": 0, "staff_normal": 0})
        b["n"] += 1
        b["enforced"][r["enforced_path"]] = b["enforced"].get(r["enforced_path"], 0) + 1
        if (r["decided_by"] or "").startswith("staff:"):
            b["staff_violation" if r["status"] in ("executed", "upheld") else "staff_normal"] += 1
        if r["enforced_path"] == "llm_deep" and r["shadow_path"] in ("joint", "vector_assist", "ml_assist"):
            out["llm_avoidable"] += 1
    return out
