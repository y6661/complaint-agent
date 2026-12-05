"""V2 No.011：证据分级、场景级决策矩阵、全局冲突协调。

证据分级（定义来自产品设计，不做扩展解释）：
  E0 未核验线索   只有举报描述，没有任何系统信号或可核验证据
  E1 弱风险信号   只有一个来源的风险信号（规则 / 风险资产 / 风险词 / 模型 / 相似案例 / 研判意见 其中之一）
  E2 多信号支持   两个及以上不同来源的风险信号，但没有通过复核的平台原文证据
  E3 可核验直接证据  复核通过，且至少一条被举报人本人的违规原文与平台数据逐字一致
  E4 已审核业务结论  案件已由人工定案（人工执行 / 人工驳回 / 申诉维持）

通用策略原则（产品设计里已确定的九条，编号 P1–P9 只是本系统的引用编号）：
  P1 高危风险 → 保护候选并进入人工审核
  P2 缺少证据 → 补证或人工处理
  P3 存在反向证据 → 深度研判
  P4 有充分直接证据 → 形成违规候选（仍经安全闸门，默认人工确认）
  P5 多方信号一致但缺少直接证据 → 人工审核或调查
  P6 模型高分但其他信号孤立 → 调用大模型进一步调查
  P7 低风险且证据完整 → 形成正常结案候选（仍经安全闸门）
  P8 多方信号冲突或系统故障 → 深度研判或人工兜底
  P9 其他情况 → 安全兜底（人工）

场景级决策矩阵：场景编号 F01–F99 由运营在后台配置（lifecycle kind=fusion_matrix，key=F01…F99），
每个场景写明名称、适用的违规场景，以及在允许范围内对 P2 / P5 / P8 的选择。**本系统不预置任何 F 编号的含义**；
没有配置时一律按通用原则。P1 / P3 / P4 / P6 / P7 / P9 的去向不可改（高危永远人工，证据冲突永远不自动处置）。

全局冲突协调：
  1. 不同场景的研判结论分别保留（每次评估写一条 decision_records）；
  2. 最终执行动作统一合并：同一内容已被其他案件按同一规则处罚过 → 视为重复动作，阻断自动处置；
  3. 证据冲突时阻断自动处置（review.gate 读取 assess() 的 conflicts）；
  4. 核查白名单 / 豁免资产及其版本；
  5. 核查规则、模型、检索与研判意见之间的冲突；
  6. 记录最终决策理由和实际执行路径。

融合层只决定下一步去哪里，不执行处罚。
"""
from __future__ import annotations

import json
import re

from . import db, lifecycle

LEVELS = {"E0": "未核验线索", "E1": "弱风险信号", "E2": "多信号支持", "E3": "可核验直接证据", "E4": "已审核业务结论"}
PRINCIPLES = {
    "P1": "高危风险：保护候选并进入人工审核",
    "P2": "缺少证据：补证或人工处理",
    "P3": "存在反向证据：深度研判",
    "P4": "有充分直接证据：形成违规候选",
    "P5": "多方信号一致但缺少直接证据：人工审核或调查",
    "P6": "模型高分但其他信号孤立：调用大模型进一步调查",
    "P7": "低风险且证据完整：形成正常结案候选",
    "P8": "多方信号冲突或系统故障：深度研判或人工兜底",
    "P9": "其他情况：安全兜底",
}
# 每条原则允许的去向（第一个是默认）。只有 P2 / P5 / P8 有两个选项，可由场景矩阵选择。
OUTCOMES = {
    "P1": ["protect_and_human"], "P2": ["needs_evidence", "human"], "P3": ["deep_investigation"], "P4": ["violation_candidate"],
    "P5": ["human", "investigate"], "P6": ["deep_investigation"], "P7": ["normal_candidate"], "P8": ["deep_investigation", "human"],
    "P9": ["human"],
}
OUTCOME_CN = {"protect_and_human": "保护候选 + 人工审核", "needs_evidence": "补证", "human": "人工审核", "deep_investigation": "深度研判",
              "violation_candidate": "违规候选（经安全闸门）", "investigate": "调查", "normal_candidate": "正常结案候选（经安全闸门）"}
SCENE_RE = re.compile(r"^F(0[1-9]|[1-9][0-9])$")
STAFF_FINAL = ("executed", "upheld", "dismissed", "revoked")

SCHEMA = """
CREATE TABLE IF NOT EXISTS decision_records (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, stage TEXT, level TEXT, principle TEXT, outcome TEXT,
  scene_code TEXT, scene_version INTEGER, signals TEXT, conflicts TEXT, final_path TEXT, reason TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_decision_records_case ON decision_records(case_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


# ---------------- 场景矩阵（生命周期对象） ----------------
def validate_scene(spec: dict, key: str = ""):
    if key and not SCENE_RE.match(key):
        raise ValueError("场景编号只能是 F01–F99")
    bad = set(spec) - {"name", "scenarios", "choices", "note"}
    if bad:
        raise ValueError(f"不认识的配置项：{'、'.join(sorted(bad))}")
    if not isinstance(spec.get("name"), str) or not spec["name"].strip():
        raise ValueError("必须写明场景名称（由运营定义，系统不预置 F 编号含义）")
    sc = spec.get("scenarios")
    if not isinstance(sc, list) or not sc or not all(isinstance(x, str) and x for x in sc):
        raise ValueError("scenarios 须为非空的违规场景列表")
    from . import rules
    known = {r.get("scenario") for r in rules.load_cfg()["rules"].values() if r.get("scenario")}
    unknown = [x for x in sc if x not in known]
    if unknown:  # Aris 2026-12-06：禁止编造场景，只能选规则里已有的违规场景
        raise ValueError(f"不存在的违规场景：{'、'.join(unknown)}（可选：{'、'.join(sorted(known))}）")
    for p, choice in (spec.get("choices") or {}).items():
        if p not in OUTCOMES:
            raise ValueError(f"未知原则 {p}")
        if choice not in OUTCOMES[p]:
            raise ValueError(f"{p} 只能选 {'/'.join(OUTCOMES[p])}（高危、反向证据、冲突的去向不能放宽）")


def _check_scene(o: dict) -> list[str]:
    if o.get("_to") not in ("canary", "production"):
        return []
    errs = []
    mine = set(o["spec"]["scenarios"])
    for other in lifecycle.listing("fusion_matrix", "production"):
        if other["key"] != o["key"] and not other["paused"] and mine & set(other["spec"].get("scenarios", [])):
            errs.append(f"违规场景 {'、'.join(sorted(mine & set(other['spec']['scenarios'])))} 已被 {other['key']} 覆盖")
    return errs


def scene_for(scenario: str, unit: str = "") -> dict | None:
    if not scenario:
        return None
    for o in sorted(lifecycle.listing("fusion_matrix"), key=lambda x: x["key"]):
        if o["status"] not in ("production", "canary") or o["paused"] or scenario not in o["spec"].get("scenarios", []):
            continue
        r = lifecycle.resolve("fusion_matrix", o["key"], unit)
        if r and scenario in r["spec"].get("scenarios", []):
            return r
    return None


# ---------------- 信号与证据分级 ----------------
def _routing_signals(case: dict) -> dict:
    if not case.get("id"):
        return {}
    r = db.one("SELECT signals, counter_evidence FROM routing_log WHERE case_id=? ORDER BY id DESC LIMIT 1", (case["id"],))
    if not r:
        return {}
    return {"signals": json.loads(r["signals"] or "{}"), "counter": json.loads(r["counter_evidence"] or "[]")}


def signals(case: dict, verdict: dict | None = None) -> dict:
    """各来源的风险信号（只是信号）与反向证据。"""
    pre = case.get("prescreen") or {}
    f = pre.get("features") or {}
    risk = case.get("risk") or pre.get("risk") or {}
    rt = _routing_signals(case)
    s = rt.get("signals") or {}
    src = {
        "rule": bool(pre.get("hard_hits")) or any(m.get("mode") == "enforce" for m in risk.get("matched_rules", [])),
        "asset": bool(f.get("asset_hits")),
        "lexicon": any(f.get("lex_" + k) for k in ("fraud", "threat", "insult", "porn", "marketing", "address")),
        "model": s.get("ml_content") == "strong_pos",
        "retrieval": s.get("vec") == "violation_close",
        "agent": (verdict or {}).get("decision") == "violation",
    }
    counter = list(rt.get("counter") or [])
    if f.get("asset_exempt") and "命中豁免/正常实体资产" not in counter:
        counter.append("命中豁免/正常实体资产")
    return {"sources": [k for k, v in src.items() if v], "counter": counter,
            "high_risk": bool(f.get("high_risk")) or risk.get("risk_level") == "高"
            or ((pre.get("triage") or {}).get("high_risk") or []) != [],
            "evidence_complete": bool(f.get("target_has_text", True)) and not f.get("injection"),
            "injection": bool(f.get("injection") or pre.get("injection_suspect")),
            "model_strong_neg": s.get("ml_content") == "strong_neg", "retrieval_normal": s.get("vec") == "normal_close"}


def grade(case: dict, verdict: dict | None = None, ver: dict | None = None, sig: dict | None = None) -> str:
    sig = sig or signals(case, verdict)
    if (case.get("decided_by") or "").startswith("staff:") and case.get("status") in STAFF_FINAL:
        return "E4"
    ver = ver or {}
    direct = [e for e in ver.get("evidence", []) if e.get("quote_match") and e.get("role") != "context"]
    if ver.get("passed") and direct and (verdict or {}).get("decision") == "violation":
        return "E3"
    n = len(sig["sources"])
    return "E2" if n >= 2 else ("E1" if n == 1 else "E0")


def conflicts(case: dict, verdict: dict | None, ver: dict | None, sig: dict) -> list[str]:
    out = []
    d = (verdict or {}).get("decision")
    if d == "violation" and sig["counter"]:
        out.append("研判认定违规，但存在反向证据：" + "、".join(sig["counter"]))
    if d == "no_violation" and (sig["high_risk"] or "rule" in sig["sources"] or {"model", "retrieval"} <= set(sig["sources"])):
        out.append("研判认定不违规，但存在高危或多来源风险信号")
    if (verdict or {}).get("conflicts"):
        out.append("研判报告证据冲突：" + str(verdict["conflicts"])[:120])
    if ver and ver.get("block_failed"):
        out.append("阻断级复核项未通过")
    if sig["injection"]:
        out.append("被举报内容疑似注入审核指令")
    # 同一内容已被其他案件按同一规则处罚：执行动作合并，避免重复处罚
    rule = (ver or {}).get("rule") or (verdict or {}).get("rule_id")
    if rule and case.get("target_kind") == "content" and case.get("id"):
        dup = db.one("""SELECT no FROM cases WHERE id!=? AND target_id=? AND final_rule=? AND status IN ('executed','appealed','upheld')
                        LIMIT 1""", (case["id"], case.get("target_id"), rule))
        if dup:
            out.append(f"同一内容已由案件 {dup['no']} 按同一规则处罚，执行动作合并")
    return out


def _principle(level: str, sig: dict, confl: list[str], verdict: dict | None) -> str:
    d = (verdict or {}).get("decision")
    if sig["high_risk"]:
        return "P1"
    failed = (verdict or {}).get("summary") == "研判未完成"
    if failed or (confl and d in ("violation", "no_violation")):
        return "P8"
    if not sig["evidence_complete"]:
        return "P2"
    if sig["counter"] and d != "no_violation":
        return "P3"
    if level in ("E3", "E4") and d == "violation":
        return "P4"
    if level == "E2":
        return "P5"
    if sig["sources"] == ["model"]:
        return "P6"
    if not sig["sources"] and (d in (None, "no_violation")):
        return "P7"
    return "P9"


def assess(case: dict, verdict: dict | None = None, ver: dict | None = None, unit: str = "") -> dict:
    sig = signals(case, verdict)
    level = grade(case, verdict, ver, sig)
    confl = conflicts(case, verdict, ver, sig)
    p = _principle(level, sig, confl, verdict)
    scene = scene_for(case.get("scenario") or (verdict or {}).get("scenario") or "", unit or case.get("no", ""))
    outcome = OUTCOMES[p][0]
    if scene and (scene["spec"].get("choices") or {}).get(p) in OUTCOMES[p]:
        outcome = scene["spec"]["choices"][p]
    return {"level": level, "level_cn": LEVELS[level], "principle": p, "principle_cn": PRINCIPLES[p], "outcome": outcome,
            "outcome_cn": OUTCOME_CN[outcome], "signals": sig, "conflicts": confl, "blocks_auto": bool(confl) or p in ("P1", "P8"),
            "scene": {"code": scene["key"], "name": scene["spec"]["name"], "version": scene["version"], "status": scene["status"]}
            if scene else None}


def record(case_id: int, stage: str, a: dict, final_path: str, reason: str) -> int:
    sc = a.get("scene") or {}
    return db.x("""INSERT INTO decision_records(case_id,stage,level,principle,outcome,scene_code,scene_version,signals,conflicts,
                   final_path,reason,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (case_id, stage, a["level"], a["principle"], a["outcome"], sc.get("code", ""), sc.get("version", 0),
                 json.dumps(a["signals"], ensure_ascii=False), json.dumps(a["conflicts"], ensure_ascii=False), final_path,
                 reason[:500], db.now()))


def records(case_id: int) -> list[dict]:
    rows = db.q("SELECT * FROM decision_records WHERE case_id=? ORDER BY id", (case_id,))
    for r in rows:
        r["signals"], r["conflicts"] = json.loads(r["signals"] or "{}"), json.loads(r["conflicts"] or "[]")
    return rows


def summary(days: int = 30) -> dict:
    import datetime as dt
    since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.q("SELECT level, principle, final_path, conflicts FROM decision_records WHERE created_at>=?", (since,))
    out = {"n": len(rows), "levels": {k: 0 for k in LEVELS}, "principles": {k: 0 for k in PRINCIPLES}, "paths": {}, "with_conflict": 0}
    for r in rows:
        out["levels"][r["level"]] = out["levels"].get(r["level"], 0) + 1
        out["principles"][r["principle"]] = out["principles"].get(r["principle"], 0) + 1
        out["paths"][r["final_path"]] = out["paths"].get(r["final_path"], 0) + 1
        out["with_conflict"] += r["conflicts"] not in ("[]", "", None)
    return out


lifecycle.register_validator("fusion_matrix", validate_scene)
lifecycle.register_check("fusion_matrix", _check_scene)
