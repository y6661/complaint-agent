"""V2 No.013：人工审核调度、分级复核、独立申诉、质检抽检与纠错闭环。

- 审核策略是生命周期对象 review_policy / default（技能、负载、盲审、额外双审场景、高危升级角色）。
- SLA（Aris 2026-12-06 决策 5）：按风险分五档，各有响应时限和处理时限（分钟），在运维参数 review_sla 里配置：
  紧急高危 15/120，一般高危 30/240，普通违规 240/1440，低风险 1440/4320，申诉 240/2880。
  响应 = 第一次有审核员对案件留下操作记录（投票、补证、改判等，分配动作不算）。超时只告警和升级（审计 + 排序靠前 + 驾驶舱告警），
  绝不自动处罚、自动驳回或改变案件状态。
- 强制双人独立盲审（底线，策略关不掉）：永久封禁 / 长期禁言（heavy_penalties）、高危（紧急高危和一般高危）、
  重大证据冲突（研判记录里有冲突）、原处罚为重处罚的申诉。意见不一致进入第三人仲裁；申诉的每一票都不能是原定案人员。
- 调度（只排序和建议，不自动处罚）：风险等级、处罚影响（重处罚 / 累犯）、等待时长相对 SLA 的老化、申诉优先；
  推荐审核员按技能（场景）、当前负载，排除原定案人和已投票的人。自动分配只写 staff_assignments 并留审计。
- 分级复核：AI 辅助单人（默认）→ 双人独立盲审（第二人看不到第一人的意见）→ 意见不一致时第三人仲裁 → 高危升级到指定角色。
  只有最终意见才会调用 rules.execute / rules.dismiss，人工执行仍然经过执行前安全检查。
- 质检：随机、高危、自动结案、人机分歧、新策略、申诉六类抽样；质检人员不能质检自己定案或投过票的案件。
- 纠错候选：申诉改判和质检不合格自动生成候选；候选只能变成生命周期草稿，走实验、评测、审批，不能直接上线。
"""
from __future__ import annotations

import datetime as dt
import random

from . import db, lifecycle

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_votes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, actor TEXT, round TEXT, decision TEXT, rule TEXT DEFAULT '',
  penalty TEXT DEFAULT '', reason TEXT DEFAULT '', created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_votes_case ON review_votes(case_id);
CREATE TABLE IF NOT EXISTS qa_samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, reason TEXT, batch TEXT, status TEXT DEFAULT 'open',
  passed INTEGER, finding TEXT DEFAULT '', target TEXT DEFAULT '', judged_by TEXT DEFAULT '', judged_at TEXT DEFAULT '',
  candidate_id INTEGER, created_by TEXT, created_at TEXT, UNIQUE(case_id, batch)
);
CREATE TABLE IF NOT EXISTS correction_candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, source_id INTEGER, case_id INTEGER, target TEXT, note TEXT,
  status TEXT DEFAULT 'open', gov_object_id INTEGER, created_by TEXT, created_at TEXT, updated_by TEXT DEFAULT '', updated_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

DEFAULT = {"double_review": {"heavy": True, "high_risk": True, "scenarios": []},
           "blind": True, "escalate_high_risk_to": "", "skills": {}, "max_load": 0}
RISK_CN = {"urgent_high": "紧急高危", "high": "一般高危", "normal": "普通违规", "low": "低风险", "appeal": "申诉"}
HIGH = ("urgent_high", "high")
FORCED_CN = {"heavy": "重处罚（永久封禁 / 长期禁言）", "high_risk": "高危案件", "evidence_conflict": "重大证据冲突",
             "heavy_appeal": "重处罚申诉", "pending_votes": "已有复核意见在进行中"}
TIERS_CN = {"ai_assisted": "AI 辅助单人审核", "double": "双人独立复核", "arbitration": "第三人仲裁", "escalated": "高危升级",
            "independent_appeal": "独立申诉复核"}
QA_KINDS = {"random": "随机抽检", "high_risk": "高危案件", "auto_closed": "自动结案", "disagreement": "人机分歧",
            "new_strategy": "新策略影响", "appeal": "申诉案件"}
TARGETS = {"rule": ("rule", "rule_tree", "penalty_matrix", "fusion_matrix", "triage", "review_policy"),
           "model": ("model", "prompt", "llm_model", "llm_dispatch"), "feature": ("derived_feature",),
           "asset": (), "kb": ("kb_config",), "eval_set": ("golden_set",)}
TARGETS_CN = {"rule": "规则 / 策略", "model": "模型 / Prompt", "feature": "特征", "asset": "风险资产", "kb": "知识库", "eval_set": "评测集"}
OPEN = ("pending_review", "needs_evidence")


class NeedsMore(Exception):
    """双人复核还没有形成最终意见。"""

    def __init__(self, info: dict):
        super().__init__(info.get("message", ""))
        self.info = info


# ---------------- 审核策略 ----------------
def validate_policy(spec: dict, key: str = ""):
    if key and key != "default":
        raise ValueError("审核策略的 key 只能是 default")
    bad = set(spec) - set(DEFAULT) - {"note"}
    if bad:
        raise ValueError(f"不认识的配置项：{'、'.join(sorted(bad))}")
    if "sla_hours" in spec:
        raise ValueError("SLA 已改为五档响应 / 处理时限，在运维参数 review_sla 里配置（/admin/api/ops/settings/review_sla）")
    d = spec.get("double_review", {})
    if not isinstance(d, dict) or set(d) - {"heavy", "high_risk", "scenarios"} or \
            not isinstance(d.get("scenarios", []), list):
        raise ValueError("double_review 只能配置 scenarios（列表，额外需要双审的场景）")
    if d.get("heavy", True) is not True or d.get("high_risk", True) is not True:
        raise ValueError("重处罚和高危案件的双人独立盲审是强制底线，不能关闭")
    if spec.get("escalate_high_risk_to", "") not in ("", "admin"):
        raise ValueError("高危升级目前只能指定 admin（只有 admin 同时具备审核和重处罚权限）")
    sk = spec.get("skills", {})
    if not isinstance(sk, dict) or not all(isinstance(v, list) for v in sk.values()):
        raise ValueError("skills 格式：{审核员名字: [场景, ...]}")
    if not isinstance(spec.get("max_load", 0), int) or not 0 <= spec.get("max_load", 0) <= 500:
        raise ValueError("max_load 须为 0–500（0 = 不限制）")
    if "blind" in spec and not isinstance(spec["blind"], bool):
        raise ValueError("blind 须为布尔值")


def policy() -> dict:
    o = lifecycle.active("review_policy", "default")
    s = (o or {}).get("spec") or {}
    out = {**DEFAULT, **{k: v for k, v in s.items() if k in DEFAULT}}
    out["double_review"] = {**DEFAULT["double_review"], "scenarios": (s.get("double_review") or {}).get("scenarios", [])}
    from . import opsconfig
    out["sla"] = opsconfig.get("review_sla")
    out["version"], out["source"] = (o["version"], "lifecycle") if o else (0, "default")
    return out


def _risk(case: dict, cfg: dict, sla: dict | None = None) -> str:
    from . import opsconfig, rules
    if case["kind"] == "appeal":
        return "appeal"
    if case.get("priority") == 0 or rules._is_high_risk(case, cfg):
        urgent = (sla or opsconfig.get("review_sla"))["urgent_scenarios"]
        return "urgent_high" if case.get("scenario") in urgent or (case.get("actions") or {}).get("protect_hidden") else "high"
    return "low" if case.get("priority") == 2 else "normal"


def _conflicts(cid: int) -> list:
    import json
    r = db.one("SELECT conflicts FROM decision_records WHERE case_id=? ORDER BY id DESC LIMIT 1", (cid,))
    return json.loads(r["conflicts"] or "[]") if r else []


def forced(case: dict, cfg: dict | None = None, penalty: str = "") -> list[str]:
    """强制双人独立盲审的原因（底线，策略关不掉）。"""
    from . import rules
    cfg = cfg or rules.load_cfg()
    heavy = cfg.get("heavy_penalties", [])
    out = []
    if case["kind"] == "appeal":
        orig = rules.get_case(case["parent_case"]) if case.get("parent_case") else None
        if orig and orig.get("final_penalty") in heavy:
            out.append("heavy_appeal")
    else:
        if penalty in heavy or case.get("final_penalty") in heavy:
            out.append("heavy")
        if _risk(case, cfg) in HIGH:
            out.append("high_risk")
        if _conflicts(case["id"]):
            out.append("evidence_conflict")
    if _votes(case["id"]):
        out.append("pending_votes")
    return out


def tier(case: dict, pol: dict | None = None, cfg: dict | None = None, penalty: str = "") -> str:
    from . import rules
    pol, cfg = pol or policy(), cfg or rules.load_cfg()
    if forced(case, cfg, penalty) or (case["kind"] != "appeal" and case.get("scenario") in pol["double_review"]["scenarios"]):
        return "double"
    if case["kind"] == "appeal":
        return "independent_appeal"
    return "ai_assisted"


def _votes(cid: int) -> list[dict]:
    return db.q("SELECT * FROM review_votes WHERE case_id=? ORDER BY id", (cid,))


def deciders(cid: int) -> set[str]:
    """定过这个案件的人：最终定案人 + 投过票的人。"""
    c = db.one("SELECT decided_by FROM cases WHERE id=?", (cid,))
    out = {v["actor"] for v in _votes(cid)}
    if c and (c["decided_by"] or "").startswith("staff:"):
        out.add(c["decided_by"])
    return out


# ---------------- 调度 ----------------
def _hours_since(s: str) -> float:
    try:
        return max(0.0, (dt.datetime.now() - dt.datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600)
    except (TypeError, ValueError):
        return 0.0


def _load() -> dict[str, int]:
    return {r["name"]: r["n"] for r in db.q(f"""SELECT a.name, COUNT(*) n FROM staff_assignments a JOIN cases c ON c.id=a.object_id
                                              WHERE a.kind='case' AND c.status IN ({','.join('?' * len(OPEN))}) GROUP BY a.name""", OPEN)}


def queue(limit: int = 300, names: set[str] | None = None) -> list[dict]:
    from . import rules
    cfg, pol = rules.load_cfg(), policy()
    assigned = {r["object_id"]: r["name"] for r in db.q("SELECT object_id, name FROM staff_assignments WHERE kind='case'")}
    nvotes = {r["case_id"]: r["n"] for r in db.q("SELECT case_id, COUNT(*) n FROM review_votes GROUP BY case_id")}
    out = []
    for r in db.q(f"SELECT id FROM cases WHERE status IN ({','.join('?' * len(OPEN))}) ORDER BY id", OPEN):
        c = rules.get_case(r["id"])
        if names is not None and assigned.get(c["id"]) not in names:
            continue
        item = sla_state(c, cfg, pol["sla"])
        heavy = c.get("final_penalty") in cfg.get("heavy_penalties", [])
        prior = db.one("SELECT COUNT(*) n FROM c_violations WHERE user=? AND revoked=0", (c["accused"],))["n"] if c["accused"] else 0
        h = item["handle_min"]
        score = {"urgent_high": 130, "high": 100, "appeal": 70, "normal": 40, "low": 10}[item["risk"]] + (30 if heavy else 0) \
            + min(prior, 5) * 4 + min(item["waited_min"] / h, 2) * 50 + (50 if item["handle_overdue"] else 0) \
            + (40 if item["response_overdue"] else 0) - (30 if c["status"] == "needs_evidence" else 0)
        out.append({"id": c["id"], "no": c["no"], "kind": c["kind"], "status": c["status"], "scenario": c["scenario"],
                    "platform_id": c.get("platform_id") or "default",
                    **item, "tier": tier(c, pol, cfg), "forced": forced(c, cfg),
                    "proposed": [c["final_rule"], c["final_penalty"]], "heavy": heavy, "prior_violations": prior,
                    "waited_h": round(item["waited_min"] / 60, 2), "sla_h": round(h / 60, 2),
                    "remaining_h": round((h - item["waited_min"]) / 60, 2), "score": round(score, 1),
                    "assignee": assigned.get(c["id"]), "votes": nvotes.get(c["id"], 0)})
    out.sort(key=lambda x: (-x["score"], x["id"]))
    return out[:limit]


def _minutes_since(s: str | None) -> float:
    return _hours_since(s or "") * 60 if s else 0.0


def sla_state(c: dict, cfg: dict, sla: dict) -> dict:
    """单个待审案件的 SLA 状态。只用于排序、提示、告警和升级，不触发任何处罚。"""
    risk = _risk(c, cfg, sla)
    lim = sla[risk]
    waited = _minutes_since(c["created_at"])
    r = db.one("""SELECT MIN(created_at) t FROM audit WHERE case_id=? AND actor LIKE 'staff:%' AND action!='分配审核'""", (c["id"],))
    responded = r["t"] if r else None
    if responded is None:
        v = db.one("SELECT MIN(created_at) t FROM review_votes WHERE case_id=?", (c["id"],))
        responded = v["t"] if v else None
    resp_over = responded is None and waited > lim["response"]
    handle_over = waited > lim["handle"]
    return {"risk": risk, "risk_cn": RISK_CN[risk], "response_min": lim["response"], "handle_min": lim["handle"],
            "waited_min": round(waited, 1), "responded_at": responded, "response_overdue": resp_over, "handle_overdue": handle_over,
            "overdue": resp_over or handle_over, "escalate": handle_over or (resp_over and risk in HIGH)}


def sla_sweep(actor: str = "system:sla") -> list[dict]:
    """超时升级：只写审计（每个案件每个阶段一次）并在驾驶舱告警；不改案件状态、不执行、不驳回。"""
    from . import rules
    done = []
    for x in queue(limit=100000):
        if not x["escalate"]:
            continue
        stage = "handle" if x["handle_overdue"] else "response"
        seen = db.one("SELECT 1 FROM audit WHERE case_id=? AND action='SLA 超时升级' AND detail LIKE ?", (x["id"], f'%"stage": "{stage}"%'))
        if seen:
            continue
        rules.audit(x["id"], actor, "SLA 超时升级", {"stage": stage, "risk": x["risk"], "waited_min": x["waited_min"],
                                                 "limit_min": x["handle_min"] if stage == "handle" else x["response_min"],
                                                 "escalate_to": "admin / governance_lead", "note": "只告警和升级，不自动处罚"})
        done.append({"case_id": x["id"], "no": x["no"], "stage": stage, "risk": x["risk"]})
    return done


def suggest(cid: int) -> list[dict]:
    from . import rules, staff_access
    c = rules.get_case(cid)
    if not c:
        raise ValueError("案件不存在")
    pol, load = policy(), _load()
    excluded = deciders(cid) | (deciders(c["parent_case"]) if c.get("parent_case") else set())
    out = []
    for name, s in staff_access.staff_table().items():
        if s["role"] != "reviewer" or f"staff:{name}" in excluded:
            continue
        skills = pol["skills"].get(name)
        skill_ok = not skills or c["scenario"] in skills
        n = load.get(name, 0)
        if pol["max_load"] and n >= pol["max_load"]:
            continue
        out.append({"name": name, "load": n, "skill_match": skill_ok, "has_skills": bool(skills)})
    out.sort(key=lambda x: (not x["skill_match"], x["load"], x["name"]))
    return out


def auto_assign(actor: str, limit: int = 50) -> list[dict]:
    from . import rules
    done = []
    for item in queue():
        if len(done) >= limit:
            break
        if item["assignee"]:
            continue
        cands = [s for s in suggest(item["id"]) if s["skill_match"]]
        if not cands:
            continue
        name = cands[0]["name"]
        db.x("""INSERT INTO staff_assignments(kind,object_id,name) VALUES('case',?,?)
                ON CONFLICT(kind,object_id) DO UPDATE SET name=excluded.name""", (item["id"], name))
        rules.audit(item["id"], actor, "分配审核", {"kind": "case", "id": item["id"], "name": name, "by": "smart_schedule",
                                                 "score": item["score"], "risk": item["risk"]})
        done.append({"case_id": item["id"], "name": name})
    return done


# ---------------- 分级复核 ----------------
def vote(case: dict, actor: str, role: str, decision: str, rule: str = "", penalty: str = "", reason: str = "") -> dict:
    """返回 {"final": True, ...} 时由调用方执行最终意见；还需要其他人时抛 NeedsMore。"""
    from . import rules
    pol, cfg = policy(), rules.load_cfg()
    original_deciders = deciders(case["parent_case"]) if case["kind"] == "appeal" and case.get("parent_case") else set()
    if actor in original_deciders:
        raise PermissionError("申诉独立性：原定案人员不能处理这个申诉")
    if pol["escalate_high_risk_to"] and _risk(case, cfg) in HIGH and role not in ("admin", pol["escalate_high_risk_to"]):
        raise PermissionError(f"高危案件已升级，意见需要 {pol['escalate_high_risk_to']} 角色给出")
    t = tier(case, pol, cfg, penalty)
    if t != "double":
        return {"final": True, "tier": t, "decision": decision, "rule": rule, "penalty": penalty}
    vs = _votes(case["id"])
    if actor in {v["actor"] for v in vs}:
        raise PermissionError("你已经给出过意见，需要另一位审核员独立复核")
    if len(vs) >= 2 and len({(v["decision"], v["rule"], v["penalty"]) for v in vs[:2]}) == 1:
        raise ValueError("双人意见已一致，案件应已处理，请刷新")
    admin_only = (decision == "approve" and penalty in cfg.get("heavy_penalties", ())) or (
        case["kind"] == "appeal" and decision in ("revoke", "partial"))
    if not vs and admin_only:
        from . import staff_access
        peers = {"staff:" + staff["name"] for staff in staff_access.staff_table().values() if staff["role"] == "admin"}
        if not peers.difference(original_deciders, {actor}):
            raise ValueError("缺少另一位具备资格的管理员，请先配置独立复核账号。申诉复核人员不能参与原案定案")
    rnd = "first" if not vs else "second" if len(vs) == 1 else "arbitration"
    db.x("""INSERT INTO review_votes(case_id,actor,round,decision,rule,penalty,reason,created_at) VALUES(?,?,?,?,?,?,?,?)""",
         (case["id"], actor, rnd, decision, rule, penalty, reason[:300], db.now()))
    rules.audit(case["id"], actor, {"first": "初审意见", "second": "复核意见", "arbitration": "仲裁意见"}[rnd],
                {"decision": decision, "rule": rule, "penalty": penalty, "reason": reason, "tier": t,
                 "forced": forced(case, cfg, penalty)})
    if rnd == "first":
        raise NeedsMore({"tier": t, "stage": "need_second", "message": "已记录你的意见，需要另一位审核员独立复核后才会执行"})
    if rnd == "second" and (vs[0]["decision"], vs[0]["rule"], vs[0]["penalty"]) != (decision, rule, penalty):
        rules.audit(case["id"], "system", "双人意见不一致，待仲裁", {"first": vs[0]["actor"], "second": actor})
        raise NeedsMore({"tier": "arbitration", "stage": "need_arbitration", "message": "两位审核员意见不一致，需要第三人仲裁"})
    return {"final": True, "tier": t if rnd == "second" else "arbitration", "decision": decision, "rule": rule, "penalty": penalty}


def votes_view(cid: int, staff: dict) -> dict:
    vs = _votes(cid)
    me = f"staff:{staff['name']}"
    pol = policy()
    hide = pol["blind"] and staff["role"] != "admin" and me not in {v["actor"] for v in vs}
    return {"tier": tier(_case(cid), pol), "blind": hide, "count": len(vs),
            "votes": [] if hide else vs}


def _case(cid: int) -> dict:
    from . import rules
    return rules.get_case(cid)


# ---------------- 申诉 ----------------
def appeal_context(appeal_id: int) -> dict:
    from . import evidence, executions, rules
    """申诉复核读原案快照。传入举报案件时返回这个案件本身和它的申诉列表。"""
    c = rules.get_case(appeal_id)
    if not c:
        raise ValueError("案件不存在")
    ap = c if c["kind"] == "appeal" else None
    orig = rules.get_case(ap["parent_case"]) if ap else c
    return {"appeal": {k: ap[k] for k in ("id", "no", "status", "reason", "created_at")} if ap else None,
            "appeals": db.q("SELECT id, no, status, reason, decided_by, created_at FROM cases WHERE kind='appeal' AND parent_case=?",
                            (orig["id"],)),
            "original_snapshot_at_appeal": (ap.get("snapshot") or {}).get("original") if ap else None,
            "original": {k: orig[k] for k in ("id", "no", "status", "scenario", "reason", "final_rule", "final_penalty",
                                              "decided_by", "route_reason", "snapshot", "verdict", "verification", "actions")},
            "decisions": evidence.records(orig["id"]), "votes": _votes(orig["id"]), "executions": executions.of_case(orig["id"]),
            "excluded_reviewers": sorted(deciders(orig["id"]))}


# ---------------- 质检 ----------------
def _new_strategy_rules(days: int) -> set[str]:
    since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    return {r["key"] for r in db.q("""SELECT key FROM gov_objects WHERE kind IN ('rule','rule_tree','penalty_matrix')
                                       AND status IN ('production','canary') AND updated_at>=?""", (since,))}


def sample(actor: str, days: int = 30, per_kind: int = 5, seed: int | None = None) -> dict:
    """按六类抽样。同一批次同一案件只抽一次；只抽已结案件和已处理的申诉。"""
    from . import kpi
    rng = random.Random(seed)
    batch = dt.datetime.now().strftime("QA%Y%m%d%H%M%S")
    rs = [r for r in kpi.rows(start=kpi.since(days)) if r["closed"]]
    newr = _new_strategy_rules(days)
    pools = {
        "random": rs,
        "high_risk": [r for r in rs if r["high_risk"]],
        "auto_closed": [r for r in rs if r["decided_by"] == "rules"],
        "disagreement": [r for r in rs if r["pred"] and r["decided_by"].startswith("staff:") and r["label_src"] and r["label"]
                         and r["pred"] != r["label"]],
        "new_strategy": [r for r in rs if r["rule"] in newr],
    }
    appeals = db.q("SELECT id FROM cases WHERE kind='appeal' AND status IN ('upheld','revoked','partial') AND created_at>=?",
                   (kpi.since(days),))
    picked: dict[int, str] = {}
    for kind, pool in pools.items():
        cand = [r["id"] for r in pool if r["id"] not in picked]
        for cid in rng.sample(cand, min(per_kind, len(cand))):
            picked[cid] = kind
    cand = [a["id"] for a in appeals if a["id"] not in picked]
    for cid in rng.sample(cand, min(per_kind, len(cand))):
        picked[cid] = "appeal"
    for cid, kind in picked.items():
        db.x("INSERT OR IGNORE INTO qa_samples(case_id,reason,batch,created_by,created_at) VALUES(?,?,?,?,?)",
             (cid, kind, batch, actor, db.now()))
    return {"batch": batch, "n": len(picked), "by_kind": {k: sum(v == k for v in picked.values()) for k in QA_KINDS},
            "pool_sizes": {**{k: len(v) for k, v in pools.items()}, "appeal": len(appeals)}}


def judge(sid: int, actor: str, passed: bool, finding: str = "", target: str = "") -> dict:
    s = db.one("SELECT * FROM qa_samples WHERE id=?", (sid,))
    if not s:
        raise ValueError("抽检记录不存在")
    if s["status"] != "open":
        raise ValueError("该抽检已判定")
    if actor in deciders(s["case_id"]):
        raise PermissionError("质检独立性：不能质检自己定案或投过票的案件")
    if not passed and (not finding.strip() or target not in TARGETS):
        raise ValueError(f"不合格时必须写明问题，并选择纠错对象：{'/'.join(TARGETS)}")
    with db.transaction():
        cand = None
        if not passed:
            cand = candidate("qa", sid, s["case_id"], target, finding, actor)
        db.x("""UPDATE qa_samples SET status='judged', passed=?, finding=?, target=?, judged_by=?, judged_at=?, candidate_id=?
                WHERE id=? AND status='open'""", (int(passed), finding[:500], target, actor, db.now(), cand, sid))
    from . import rules
    rules.audit(s["case_id"], actor, "质检结论", {"sample": sid, "passed": passed, "finding": finding, "target": target})
    return db.one("SELECT * FROM qa_samples WHERE id=?", (sid,))


def qa_listing(status: str = "", limit: int = 300) -> list[dict]:
    rows = db.q("""SELECT q.*, c.no, c.status case_status, c.decided_by, c.scenario FROM qa_samples q LEFT JOIN cases c ON c.id=q.case_id"""
                + (" WHERE q.status=?" if status else "") + " ORDER BY q.id DESC LIMIT ?", ((status, limit) if status else (limit,)))
    return rows


def qa_stats(days: int = 30) -> dict:
    from . import kpi
    rows = db.q("SELECT reason, passed FROM qa_samples WHERE status='judged' AND judged_at>=?", (kpi.since(days),))
    by = {}
    for k in QA_KINDS:
        rs = [r for r in rows if r["reason"] == k]
        by[k] = {"n": len(rs), "pass_rate": round(sum(r["passed"] for r in rs) / len(rs), 4) if rs else None}
    return {"judged": len(rows), "pass_rate": round(sum(r["passed"] for r in rows) / len(rows), 4) if rows else None,
            "open": db.one("SELECT COUNT(*) n FROM qa_samples WHERE status='open'")["n"], "by_kind": by}


# ---------------- 纠错候选 ----------------
def candidate(source: str, source_id: int, case_id: int, target: str, note: str, actor: str) -> int:
    if target not in TARGETS:
        raise ValueError("纠错对象不正确")
    return db.x("""INSERT INTO correction_candidates(source,source_id,case_id,target,note,created_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)""", (source, source_id, case_id, target, note[:500], actor, db.now(), db.now()))


def candidates(status: str = "") -> list[dict]:
    return db.q("""SELECT k.*, c.no case_no FROM correction_candidates k LEFT JOIN cases c ON c.id=k.case_id"""
                + (" WHERE k.status=?" if status else "") + " ORDER BY k.id DESC LIMIT 300", (status,) if status else ())


def promote(kid: int, actor: str, kind: str, key: str, spec: dict, can) -> dict:
    """候选 → 生命周期草稿。之后必须走测试、审批、影子 / 灰度，不能直接上线。"""
    k = db.one("SELECT * FROM correction_candidates WHERE id=?", (kid,))
    if not k:
        raise ValueError("候选不存在")
    if k["status"] != "open":
        raise ValueError("该候选已处理")
    if kind not in TARGETS[k["target"]]:
        raise ValueError(f"「{TARGETS_CN[k['target']]}」类候选只能生成这些对象：{'/'.join(TARGETS[k['target']]) or '（风险资产请在风险资产页按复核流程处理）'}")
    if not can("release.submit") or not can(lifecycle.KINDS[kind]):
        raise PermissionError(f"需要权限 release.submit 和 {lifecycle.KINDS[kind]}")
    o = lifecycle.create(kind, key, spec, actor, f"纠错候选 #{kid}：{k['note'][:100]}")
    db.x("UPDATE correction_candidates SET status='in_experiment', gov_object_id=?, updated_by=?, updated_at=? WHERE id=?",
         (o["id"], actor, db.now(), kid))
    return {"candidate": db.one("SELECT * FROM correction_candidates WHERE id=?", (kid,)), "object": o}


def close_candidate(kid: int, actor: str, status: str, note: str = "") -> dict:
    if status not in ("accepted", "rejected"):
        raise ValueError("只能标记为 accepted 或 rejected")
    k = db.one("SELECT * FROM correction_candidates WHERE id=?", (kid,))
    if not k or k["status"] in ("accepted", "rejected"):
        raise ValueError("候选不存在或已关闭")
    if status == "accepted":
        o = lifecycle.get(k["gov_object_id"]) if k["gov_object_id"] else None
        if not o or o["status"] != "production":
            raise ValueError("只有对应的版本已经经过审批发布到生产，候选才能标记为已采纳")
    db.x("UPDATE correction_candidates SET status=?, note=note || ?, updated_by=?, updated_at=? WHERE id=?",
         (status, f"\n[{status}] {note[:200]}" if note else "", actor, db.now(), kid))
    return db.one("SELECT * FROM correction_candidates WHERE id=?", (kid,))


def summary() -> dict:
    return {"policy": policy(), "tiers": TIERS_CN, "qa_kinds": QA_KINDS, "targets": TARGETS_CN,
            "candidates": {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM correction_candidates GROUP BY status")},
            "objects": lifecycle.listing("review_policy")}


lifecycle.register_validator("review_policy", validate_policy)
