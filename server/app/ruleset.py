"""规则注册表（V0.2）：每条规则都是数据，条件是对「特征」的 AND / OR / NOT 组合。

- 规则字段：rule_id, rule_version, rule_name, rule_type, risk_category, priority, conditions, exclusions, action,
  execution_mode, effective_time, expiry_time, enabled
- execution_mode：enforce 实际生效 | shadow 影子（只记录命中，不改变任何结果）| off 关闭
- 每次命中（含影子）写 rule_hits 表，用于命中统计、人工抽检准确率、增量贡献。
- 规则修改都会生成新版本写入 rule_versions 表；回滚 = 把旧版本内容存成一个新版本。
- 同一阶段多条生效规则：动作矛盾的（见 CONFLICTS）按「更保守的动作优先」裁决并记下冲突；其余按 priority 数字小的优先。

条件写法：
  {"all": [条件, ...]}  {"any": [条件, ...]}  {"not": 条件}
  {"f": "特征名", "op": "eq|ne|gt|gte|lt|lte|in|truthy|falsy|contains", "v": 值}
特征由 features.py 计算，规则本身不写正则、不碰数据库。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json

import re

from . import db, featurereg

SCHEMA = """
CREATE TABLE IF NOT EXISTS rule_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, rule_id TEXT, rule_version INTEGER, body TEXT, actor TEXT, note TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS rule_hits (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, rule_id TEXT, rule_version INTEGER, mode TEXT, stage TEXT,
  action TEXT, applied INTEGER, detail TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_rule_hits_rule ON rule_hits(rule_id);
CREATE INDEX IF NOT EXISTS idx_rule_hits_case ON rule_hits(case_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

REQUIRED = ("rule_id", "rule_version", "rule_name", "rule_type", "risk_category", "priority", "conditions",
            "exclusions", "action", "execution_mode", "effective_time", "expiry_time", "enabled")
STAGES = ("acceptance", "dedupe", "deterministic", "risk")
MODES = ("enforce", "shadow", "off")
OPS = ("eq", "ne", "gt", "gte", "lt", "lte", "in", "nin", "truthy", "falsy", "contains", "any_of", "regex", "between",
       "len_gte", "exists")
# V0.4 规则分类（任务书 12 类）。category 可选；填了必须是其中之一
CATEGORIES = ("acceptance", "dedupe", "content", "contact", "behavior", "account", "relation", "asset", "protection",
              "evidence", "reporter", "conflict")
# 动作。terminal=True 的动作会结束初筛并决定去向；其余只追加标记/优先级/保护措施
ACTIONS = {
    "reject": True,             # 不受理（对象从未存在、举报过于频繁）
    "customer_service": True,   # 举报自己的内容：转客服说明，不进审核
    "needs_evidence": True,     # 进入补证流程，等举报人补充
    "to_human": True,           # 直接人工
    "merge": True,              # 并入进行中的同一案件，追加举报记录和证据
    "reuse_executed": True,     # 已处罚过：复用结论，不重复处罚
    "reuse_dismissed": True,    # 已确认不违规：复用结论
    "punish_candidate": True,   # 确定性处罚候选（只轻处罚可自动；重处罚仍人工）
    "reinvestigate": False,     # 有新证据/内容改过/曾被撤销：必须重新研判（会压过 reuse_*）
    "investigate_with_context": False,  # 短内容：带上自动检索的上下文送研判
    "classify_by_content": False,       # 举报理由为空：按内容判断场景
    "protect": False,           # 临时保护（隐藏），有有效期和复核时限
    "flag": False,              # 风险标记，不是处罚依据
    "raise_priority": False,
    "lower_priority": False,
}
# 冲突裁决：数字小的更保守，优先
SAFETY = {"to_human": 0, "reinvestigate": 1, "needs_evidence": 2, "reject": 3, "customer_service": 3, "merge": 4,
          "reuse_executed": 5, "punish_candidate": 6, "reuse_dismissed": 7}
CONFLICTS = [{"reinvestigate", "reuse_executed"}, {"reinvestigate", "reuse_dismissed"}, {"to_human", "reuse_dismissed"},
             {"to_human", "punish_candidate"}, {"punish_candidate", "reuse_dismissed"}, {"protect", "reuse_dismissed"},
             {"needs_evidence", "punish_candidate"}]  # 进行中的案件有新证据：合并进去（追加证据）即可，不算冲突


# ---------------- 条件求值 ----------------
def _leaf(node: dict, f: dict) -> bool:
    val, op, ref = f.get(node["f"]), node.get("op", "truthy"), node.get("v")
    try:
        if op == "truthy":
            return bool(val)
        if op == "falsy":
            return not val
        if op == "eq":
            return val == ref
        if op == "ne":
            return val != ref
        if op == "in":
            return val in (ref or [])
        if op == "nin":
            return val not in (ref or [])
        if op == "contains":
            return ref in (val or [])
        if op == "any_of":
            return bool(set(val or []) & set(ref or []))
        if op == "exists":
            return val is not None
        if val is None:
            return False
        if op == "regex":
            return bool(re.search(ref, val if isinstance(val, str) else " ".join(map(str, val))))
        if op == "between":
            return ref[0] <= val <= ref[1]
        if op == "len_gte":
            return len(val) >= ref
        return {"gt": val > ref, "gte": val >= ref, "lt": val < ref, "lte": val <= ref}[op]
    except TypeError:
        return False


def evaluate(node, f: dict, path: list | None = None) -> bool:
    """path 不为 None 时，把命中的叶子条件追加进去（用于命中归因）。"""
    if not node:
        return True
    if "all" in node:
        sub = []
        ok = all(evaluate(n, f, sub) for n in node["all"])
        if ok and path is not None:
            path += sub
        return ok
    if "any" in node:
        for n in node["any"]:
            sub = []
            if evaluate(n, f, sub):
                if path is not None:
                    path += sub
                return True
        return False
    if "not" in node:
        ok = not evaluate(node["not"], f)
        if ok and path is not None:
            path.append("NOT(" + describe(node["not"]) + ")")
        return ok
    ok = _leaf(node, f)
    if ok and path is not None:
        path.append(f"{node['f']}={f.get(node['f'])!r}")
    return ok


def describe(node) -> str:
    if not node:
        return "（无条件）"
    if "all" in node:
        return "(" + " 且 ".join(describe(n) for n in node["all"]) + ")"
    if "any" in node:
        return "(" + " 或 ".join(describe(n) for n in node["any"]) + ")"
    if "not" in node:
        return "非" + describe(node["not"])
    op = node.get("op", "truthy")
    return node["f"] + ({"truthy": "", "falsy": " 为空"}.get(op) if op in ("truthy", "falsy") else f" {op} {node.get('v')!r}")


def features_used(node) -> set[str]:
    if not node:
        return set()
    for k in ("all", "any"):
        if k in node:
            return set().union(*(features_used(n) for n in node[k]))
    if "not" in node:
        return features_used(node["not"])
    return {node["f"]}


# ---------------- 校验 ----------------
def _check_node(node, where: str):
    if not node:
        return
    if not isinstance(node, dict):
        raise ValueError(f"{where}：条件必须是对象")
    if "all" in node or "any" in node:
        k = "all" if "all" in node else "any"
        if not isinstance(node[k], list) or not node[k]:
            raise ValueError(f"{where}：{k} 必须是非空列表")
        for n in node[k]:
            _check_node(n, where)
    elif "not" in node:
        _check_node(node["not"], where)
    else:
        if "f" not in node:
            raise ValueError(f"{where}：叶子条件缺少 f（特征名）")
        op = node.get("op", "truthy")
        if op not in OPS:
            raise ValueError(f"{where}：op 只能是 {'/'.join(OPS)}")
        if op == "regex":
            try:
                re.compile(node.get("v") or "")
            except re.error as e:
                raise ValueError(f"{where}：正则写错了：{e}")
        if op == "between" and not (isinstance(node.get("v"), list) and len(node["v"]) == 2):
            raise ValueError(f"{where}：between 的 v 必须是 [下限, 上限]")


def validate(reg: list[dict]):
    seen = set()
    for r in reg:
        rid = r.get("rule_id", "?")
        for k in REQUIRED:
            if k not in r:
                raise ValueError(f"规则 {rid} 缺少字段 {k}")
        if rid in seen:
            raise ValueError(f"规则编号重复：{rid}")
        seen.add(rid)
        if r["rule_type"] not in STAGES:
            raise ValueError(f"{rid}：rule_type 只能是 {'/'.join(STAGES)}")
        if r["execution_mode"] not in MODES:
            raise ValueError(f"{rid}：execution_mode 只能是 enforce/shadow/off")
        if (r["action"] or {}).get("type") not in ACTIONS:
            raise ValueError(f"{rid}：未知动作 {(r['action'] or {}).get('type')}")
        a = r["action"]
        if a["type"] == "punish_candidate" and a.get("penalty") and a["penalty"] not in ("warn", "remove_content", "mute_1d"):
            raise ValueError(f"{rid}：确定性规则只能给轻处罚候选，重处罚必须人工")
        _check_node(r["conditions"], f"{rid}.conditions")
        _check_node(r["exclusions"], f"{rid}.exclusions")
        bad = featurereg.unknown(features_used(r["conditions"]) | features_used(r["exclusions"]))
        if bad:
            raise ValueError(f"{rid}：引用了未登记的特征 {'、'.join(bad)}（先在 featurereg.py 登记来源和缺失处理）")
        if r.get("category") and r["category"] not in CATEGORIES:
            raise ValueError(f"{rid}：category 只能是 {'/'.join(CATEGORIES)}")
        for dep in r.get("requires") or []:
            if len(reg) > 1 and dep not in {x.get("rule_id") for x in reg}:
                raise ValueError(f"{rid}：前置规则 {dep} 不存在")
            dr = next((x for x in reg if x.get("rule_id") == dep), None)
            if dr and r.get("execution_mode") == "enforce" and r.get("enabled", True) and                     (dr.get("execution_mode") != "enforce" or not dr.get("enabled", True)):
                raise ValueError(f"{rid}：生效规则不能依赖未生效的前置规则 {dep}（先让 {dep} 生效，或把 {rid} 改回影子）")


def static_conflicts(reg: list[dict]) -> list[dict]:
    """同一阶段、都在启用、动作互相矛盾、用到的特征有交集的规则对 → 可能冲突，提醒人看。"""
    out = []
    live = [r for r in reg if r["enabled"] and r["execution_mode"] != "off"]
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            if a["rule_type"] != b["rule_type"]:
                continue
            if {a["action"]["type"], b["action"]["type"]} in CONFLICTS:
                fa = features_used(a["conditions"])
                fb = features_used(b["conditions"])
                if fa & fb or not fa or not fb:
                    win = a if SAFETY.get(a["action"]["type"], 9) <= SAFETY.get(b["action"]["type"], 9) else b
                    out.append({"rules": [a["rule_id"], b["rule_id"]], "actions": [a["action"]["type"], b["action"]["type"]],
                                "shared_features": sorted(fa & fb), "resolution": f"同时命中时按保守动作执行：{win['rule_id']}"})
    return out


def registry_hash(reg: list[dict], with_mode: bool = True) -> str:
    """规则内容哈希。with_mode=False 时不含执行模式/启停（只看规则「说了什么」）。"""
    keys = [k for k in REQUIRED if with_mode or k not in ("execution_mode", "enabled")]
    body = json.dumps([{k: r[k] for k in keys} for r in sorted(reg, key=lambda x: x["rule_id"])],
                      ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(body.encode()).hexdigest()[:10]


# ---------------- 运行 ----------------
def _active(r: dict, now: str) -> bool:
    if not r["enabled"] or r["execution_mode"] == "off":
        return False
    if r["effective_time"] and now < r["effective_time"]:
        return False
    if r["expiry_time"] and now > r["expiry_time"]:
        return False
    return True


def run_stage(reg: list[dict], stage: str, f: dict, case_id: int, now: str | None = None) -> dict:
    """返回 {"applied": [...生效命中], "shadow": [...影子命中], "conflicts": [...], "decision": 胜出的终结动作或 None}"""
    now = now or db.now()
    applied, shadow = [], []
    for r in sorted((r for r in reg if r["rule_type"] == stage), key=lambda r: r["priority"]):
        if not _active(r, now):
            continue
        why: list = []
        if not evaluate(r["conditions"], f, why):
            continue
        if r["exclusions"] and evaluate(r["exclusions"], f):
            continue
        done = f.setdefault("_hits", set())               # 全部命中（含影子）
        done_enf = f.setdefault("_hits_enforce", set())   # 只含生效命中
        # V1.1：生效规则的前置依赖只认「生效命中」，影子规则无论命中与否都不能改变生效规则的结果；影子规则可以看全部命中
        if r.get("requires") and not set(r["requires"]) <= (done_enf if r["execution_mode"] == "enforce" else done):
            continue
        done.add(r["rule_id"])
        if r["execution_mode"] == "enforce":
            done_enf.add(r["rule_id"])
        hit = {"rule_id": r["rule_id"], "rule_version": r["rule_version"], "name": r["rule_name"], "mode": r["execution_mode"],
               "risk_category": r["risk_category"], "category": r.get("category", ""), "action": r["action"], "why": why[:8]}
        (applied if r["execution_mode"] == "enforce" else shadow).append(hit)
    conflicts = []
    types = {h["action"]["type"] for h in applied}
    for pair in CONFLICTS:
        if pair <= types:
            conflicts.append(sorted(pair))
    # reinvestigate / to_human 压过 reuse_* 等更激进的动作
    blocked = set()
    for a, b in (tuple(sorted(p, key=lambda t: SAFETY.get(t, 9))) for p in conflicts):
        blocked.add(b)
    terminal = [h for h in applied if ACTIONS[h["action"]["type"]] and h["action"]["type"] not in blocked]
    decision = terminal[0] if terminal else None  # 已按 priority 排序；矛盾动作已在上面按保守原则裁掉
    if case_id:
        for h in applied + shadow:
            db.x("INSERT INTO rule_hits(case_id,rule_id,rule_version,mode,stage,action,applied,detail,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                 (case_id, h["rule_id"], h["rule_version"], h["mode"], stage, h["action"]["type"],
                  1 if h["mode"] == "enforce" and h["action"]["type"] not in blocked else 0,
                  json.dumps({"why": h["why"], "conflict_blocked": h["action"]["type"] in blocked}, ensure_ascii=False), now))
    return {"applied": [h for h in applied if h["action"]["type"] not in blocked],
            "blocked": [h for h in applied if h["action"]["type"] in blocked],
            "shadow": shadow, "conflicts": conflicts, "decision": decision}


# ---------------- 版本管理 ----------------
def record_version(rule: dict, actor: str, note: str):
    db.x("INSERT INTO rule_versions(rule_id,rule_version,body,actor,note,created_at) VALUES(?,?,?,?,?,?)",
         (rule["rule_id"], rule["rule_version"], json.dumps(rule, ensure_ascii=False), actor, note, db.now()))


def ensure_baseline(reg: list[dict]):
    """第一次加载时把每条规则的当前版本记下来，回滚才有起点。"""
    have = {(r["rule_id"], r["rule_version"]) for r in db.q("SELECT rule_id, rule_version FROM rule_versions")}
    for r in reg:
        if (r["rule_id"], r["rule_version"]) not in have:
            record_version(r, "system", "初始版本")


def versions(rule_id: str) -> list[dict]:
    rows = db.q("SELECT * FROM rule_versions WHERE rule_id=? ORDER BY id DESC", (rule_id,))
    for r in rows:
        r["body"] = json.loads(r["body"])
    return rows


def bump(old: dict, new: dict, actor: str, note: str) -> dict:
    new = dict(new, rule_id=old["rule_id"], rule_version=int(old["rule_version"]) + 1)
    validate([new])
    record_version(new, actor, note)
    return new


# ---------------- 统计（规则管理中心） ----------------
EXPECT = {"punish_candidate": "executed", "reuse_executed": "executed", "protect": "executed",
          "reuse_dismissed": "dismissed", "needs_evidence": None, "to_human": None}


def hit_stats(days: int = 30) -> dict:
    since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    out: dict = {}
    for r in db.q("""SELECT h.rule_id, h.mode, h.applied, h.action, c.status, c.decided_by FROM rule_hits h
                     LEFT JOIN cases c ON c.id=h.case_id WHERE h.created_at>=?""", (since,)):
        s = out.setdefault(r["rule_id"], {"enforce": 0, "shadow": 0, "blocked": 0, "sampled": 0, "agree": 0})
        if r["mode"] == "enforce":
            s["enforce" if r["applied"] else "blocked"] += 1
        else:
            s["shadow"] += 1
        want = EXPECT.get(r["action"])
        # 人工抽检准确率：只看最后由审核员定案的案件
        if want and (r["decided_by"] or "").startswith("staff:") and r["status"] in ("executed", "dismissed", "revoked", "upheld"):
            s["sampled"] += 1
            s["agree"] += int((r["status"] in ("executed", "upheld")) == (want == "executed"))
    for s in out.values():
        s["precision"] = round(s["agree"] / s["sampled"], 3) if s["sampled"] else None
    return out
