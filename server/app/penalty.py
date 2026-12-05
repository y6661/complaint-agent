"""V2 No.012：可配置处罚矩阵、标准动作库、执行计划、人工执行的安全检查、执行结果核验。

处罚标准、处罚动作和实际执行分开：
- 处罚矩阵：rules.json 里每条规则的阶梯（matrix）是内置基线；生命周期对象 kind=penalty_matrix、key=规则编号
  可以覆盖阶梯、历史窗口、加重因素和减轻因素（只在已有可核实事实里选，不接受自由文本）。
  rules.penalty_decision 读取生产版本；没有生产版本时与原行为完全一致。上生产需要 system.config 权限的人审批。
- 标准动作库：处罚档位（rules.json penalties）+ 每档对应的执行步骤、是否可撤回、是否重处罚。
- 执行计划：执行前生成步骤清单（隐藏哪些内容、写违规记录、重算账号状态），写入 executions.plan。
  环境：只有 production 才 real_execution()；本系统目前没有接入论坛的写接口，所有步骤都写本系统的论坛镜像，
  计划里如实标记 external_write=false。
- 人工执行的安全检查（产品设计第五部分「人工批准 ≠ 可以跳过执行安全检查」）：案件状态有效、规则与处罚档位存在、
  同一内容未被其他案件按同一规则处罚过（避免重复处罚）、执行限额（同一账号 24 小时内被处罚次数）。
  自动执行仍由 review.gate 检查（双锁：自动处罚授权 + 执行模式，重处罚永远人工）。
- 执行结果核验：执行后检查计划里的内容确实已隐藏、违规记录确实存在；不一致 → 记录异常并生成风险事件告警。
"""
from __future__ import annotations

import datetime as dt
import json

from . import config, db, lifecycle

FACTORS_UP = ("severe", "high_harm", "persistent")   # 严重程度 / 实际危害 / 持续性（批量、多版块）
FACTORS_DOWN = ("minor",)                            # 情节轻微（研判严重度 minor）

db.add_columns("executions", {"plan": "TEXT DEFAULT '{}'", "verified": "TEXT DEFAULT ''"})


# ---------------- 处罚矩阵 ----------------
def validate_matrix(spec: dict, key: str = ""):
    from . import rules
    cfg = rules.load_cfg()
    if key and key not in cfg["rules"]:
        raise ValueError(f"规则 {key} 不存在")
    bad = set(spec) - {"ladder", "window_days", "aggravating", "mitigating", "note"}
    if bad:
        raise ValueError(f"不认识的配置项：{'、'.join(sorted(bad))}")
    lad = spec.get("ladder")
    if not isinstance(lad, list) or not 1 <= len(lad) <= 8 or not all(p in cfg["penalties"] for p in lad):
        raise ValueError("ladder 须为 1–8 个已登记的处罚档位")
    ranks = [cfg["penalties"][p].get("rank", 0) for p in lad]
    if ranks != sorted(ranks):
        raise ValueError("阶梯必须从轻到重排列")
    if "window_days" in spec and not (isinstance(spec["window_days"], int) and 30 <= spec["window_days"] <= 1095):
        raise ValueError("window_days 须为 30–1095 天")
    if not set(spec.get("aggravating") or []) <= set(FACTORS_UP):
        raise ValueError(f"加重因素只能从 {'/'.join(FACTORS_UP)} 里选")
    if not set(spec.get("mitigating") or []) <= set(FACTORS_DOWN):
        raise ValueError(f"减轻因素只能从 {'/'.join(FACTORS_DOWN)} 里选")


def _check_matrix(o: dict) -> list[str]:
    from . import rules
    if o.get("_to") not in ("canary", "production"):
        return []
    cfg = rules.load_cfg()
    base = cfg["rules"][o["key"]]["matrix"]
    first = o["spec"]["ladder"][0]
    errs = []
    if first in cfg.get("heavy_penalties", []):
        errs.append("首次违规就是重处罚：请确认后改阶梯（重处罚仍必须人工确认）")
    impact = db.one("SELECT COUNT(*) n FROM cases WHERE final_rule=? AND status IN ('pending_review','executed')", (o["key"],))["n"]
    db.x("UPDATE gov_objects SET checks=? WHERE id=?",
         (json.dumps({**(o.get("checks") or {}), "baseline_ladder": base, "cases_with_rule": impact}, ensure_ascii=False), o["id"]))
    return errs


def matrix_for(cfg: dict, rule_id: str) -> dict:
    o = lifecycle.active("penalty_matrix", rule_id)
    if o:
        s = o["spec"]
        return {"ladder": s["ladder"], "window_days": s.get("window_days", cfg.get("history_window_days", 365)),
                "aggravating": s.get("aggravating", list(FACTORS_UP)), "mitigating": s.get("mitigating", []),
                "version": o["version"], "source": "lifecycle"}
    return {"ladder": cfg["rules"][rule_id]["matrix"], "window_days": cfg.get("history_window_days", 365),
            "aggravating": list(FACTORS_UP), "mitigating": [], "version": 0, "source": "rules.json"}


def heavier(cfg: dict, a: str, b: str) -> bool:
    return cfg["penalties"][a].get("rank", 0) > cfg["penalties"][b].get("rank", 0)


# ---------------- 标准动作库 ----------------
def actions(cfg: dict) -> list[dict]:
    out = []
    for k, p in cfg["penalties"].items():
        steps = ["record_violation", "recompute_account"] if k == "warn" else ["hide_content", "record_violation", "recompute_account"]
        out.append({"key": k, "name": p["name"], "rank": p.get("rank", 0), "mute_days": p.get("mute_days"),
                    "heavy": k in cfg.get("heavy_penalties", []), "auto_allowed_scope": k in cfg.get("light_penalties", []),
                    "steps": steps, "reversible": True})
    return sorted(out, key=lambda x: x["rank"])


# ---------------- 执行计划 ----------------
def plan(case: dict, rule_id: str, penalty: str, actor: str) -> dict:
    from . import community as cm, rules
    cfg = rules.load_cfg()
    ids = []
    if penalty != "warn":
        if case["target_kind"] == "content":
            ids.append(case["target_id"])
        for ev in (case.get("verification") or {}).get("evidence", []):
            if ev.get("source") == "content" and ev.get("quote_match") and ev.get("role") != "context":
                c = cm.get_content((ev.get("id") or "").strip().upper())
                if c and c["author"] == case["accused"] and c["id"] not in ids:
                    ids.append(c["id"])
    steps = [{"step": "hide_content", "content_id": i} for i in sorted(ids)]
    steps += [{"step": "record_violation", "rule": rule_id, "penalty": penalty}, {"step": "recompute_account", "user": case["accused"]}]
    return {"case_id": case["id"], "rule": rule_id, "penalty": penalty, "penalty_name": cfg["penalties"][penalty]["name"],
            "heavy": penalty in cfg.get("heavy_penalties", []), "actor": actor, "steps": steps,
            "environment": {"app_env": config.APP_ENV, "real_execution": config.real_execution(), "external_write": False,
                            "note": "当前没有接入论坛写接口，所有步骤作用于本系统的论坛镜像"},
            "matrix": matrix_for(cfg, rule_id) if rule_id in cfg["rules"] else None, "at": db.now()}


# ---------------- 人工执行的安全检查 ----------------
def staff_checks(case: dict, rule_id: str, penalty: str) -> dict:
    from . import rules
    cfg = rules.load_cfg()
    reasons, checks = [], {}
    checks["policy_exists"] = rule_id in cfg["rules"] and penalty in cfg["penalties"]
    if not checks["policy_exists"]:
        reasons.append("规则或处罚档位不存在")
    dup = None
    if case.get("target_kind") == "content":
        dup = db.one("""SELECT no FROM cases WHERE id!=? AND target_id=? AND final_rule=? AND status IN ('executed','appealed','upheld')
                        LIMIT 1""", (case["id"], case["target_id"], rule_id))
    checks["not_duplicate"] = not dup
    if dup:
        reasons.append(f"同一内容已由案件 {dup['no']} 按同一规则处罚，请合并处理，避免重复处罚")
    since = (dt.datetime.now() - dt.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    n = db.one("""SELECT COUNT(*) n FROM cases WHERE accused=? AND status IN ('executed','appealed') AND updated_at>=? AND id!=?""",
               (case["accused"], since, case["id"]))["n"]
    cap = int(cfg.get("staff_daily_cap_per_user", 10))
    checks["rate_cap"] = n < cap
    if n >= cap:
        reasons.append(f"该账号 24 小时内已被处罚 {n} 次（上限 {cap}），请升级处理")
    return {"allow": not reasons, "reasons": reasons, "checks": checks}


# ---------------- 执行结果核验 ----------------
def verify_result(exec_id: int) -> dict:
    from . import community as cm
    r = db.one("SELECT * FROM executions WHERE id=?", (exec_id,))
    if not r:
        return {"ok": False, "issues": ["执行记录不存在"]}
    p = json.loads(r["plan"] or "{}")
    issues = []
    for s in p.get("steps", []):
        if s["step"] == "hide_content":
            c = cm.get_content(s["content_id"])
            if not c or not c["hidden"]:
                issues.append(f"内容 {s['content_id']} 未处于隐藏状态")
    case = db.one("SELECT accused, actions FROM cases WHERE id=?", (r["case_id"],))
    vid = json.loads(case["actions"] or "{}").get("violation_id") if case else None
    if r["status"] == "done" and p and not (vid and db.one("SELECT 1 FROM c_violations WHERE id=?", (vid,))):
        issues.append("违规记录不存在")
    res = {"ok": not issues, "issues": issues, "at": db.now()}
    db.x("UPDATE executions SET verified=? WHERE id=?", (json.dumps(res, ensure_ascii=False), exec_id))
    if issues:
        try:
            from . import events
            events.add("active", "execution", "case", str(r["case_id"]), {"execution_id": exec_id, "issues": issues},
                       "system:execution-verify", ["execution_anomaly"], "high", case_id=r["case_id"])
        except Exception:  # noqa: BLE001 - 告警失败不影响核验结论
            pass
    return res


def listing(limit: int = 100) -> list[dict]:
    rows = db.q("SELECT * FROM executions ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["steps"], r["plan"] = json.loads(r["steps"] or "[]"), json.loads(r["plan"] or "{}")
        r["verified"] = json.loads(r["verified"]) if r["verified"] else None
    return rows


lifecycle.register_validator("penalty_matrix", validate_matrix)
lifecycle.register_check("penalty_matrix", _check_matrix)
