"""规则沙箱（V0.4）：新规则 / 改过的规则先在历史案件上试跑，看会命中哪些案件、这些案件最后人工怎么定的。

- 用的是每个案件初筛时保存下来的特征（prescreen.features），不重新算、不改任何数据、不写命中表。
- 「人工结论」只看审核员定案的案件；规则/模型自动定的不算真值。
- 新增规则上线必须先影子：new_rules_must_shadow 在保存配置时强制检查。
"""
from __future__ import annotations

from collections import Counter

from . import db, ruleset

EXPECT = {"punish_candidate": "violation", "protect": "violation", "reuse_executed": "violation", "flag": "violation",
          "raise_priority": "violation", "reuse_dismissed": "no_violation", "reject": None, "needs_evidence": None, "to_human": None}


def new_rules_must_shadow(old_reg: list[dict], new_reg: list[dict]):
    have = {r["rule_id"] for r in old_reg}
    bad = [r["rule_id"] for r in new_reg if r["rule_id"] not in have and r.get("execution_mode") == "enforce"]
    if bad:
        raise ValueError(f"新增规则必须先以影子模式（shadow）上线，验证后再切生效：{'、'.join(bad)}")


def _staff_label(status: str, decided_by: str) -> str | None:
    if not (decided_by or "").startswith("staff:"):
        return None
    if status in ("executed", "upheld"):
        return "violation"
    if status in ("dismissed", "revoked"):
        return "no_violation"
    return None


def run(rule: dict, limit: int = 500, compare_with: dict | None = None) -> dict:
    """rule: 一条完整规则（会先校验）。返回命中统计、命中案件列表、与人工结论的一致率，以及与现行版本的差异。"""
    import json
    ruleset.validate([dict(rule, requires=[])])  # 沙箱单条试跑，不检查前置规则是否存在
    rows = db.q("""SELECT id, no, status, decided_by, scenario, prescreen FROM cases WHERE kind='report' AND prescreen!='{}'
                   ORDER BY id DESC LIMIT ?""", (limit,))
    hits, old_hits = [], set()
    labels = Counter()
    for r in rows:
        f = (json.loads(r["prescreen"] or "{}").get("features")) or {}
        if not f:
            continue
        f = dict(f)
        f["_hits"] = set(rule.get("requires") or [])  # 假设前置规则已命中
        f["_hits_enforce"] = set(rule.get("requires") or [])
        ok = ruleset.evaluate(rule["conditions"], f) and not (rule["exclusions"] and ruleset.evaluate(rule["exclusions"], f))
        if compare_with:
            f2 = dict(f)
            if ruleset.evaluate(compare_with["conditions"], f2) and not (compare_with["exclusions"] and ruleset.evaluate(compare_with["exclusions"], f2)):
                old_hits.add(r["id"])
        if ok:
            lab = _staff_label(r["status"], r["decided_by"])
            labels[lab or "未经人工定案"] += 1
            hits.append({"case_id": r["id"], "no": r["no"], "status": r["status"], "scenario": r["scenario"], "staff_label": lab})
    want = EXPECT.get((rule.get("action") or {}).get("type"))
    reviewed = labels["violation"] + labels["no_violation"]
    new_ids = {h["case_id"] for h in hits}
    return {"scanned": len(rows), "hits": len(hits), "labels": dict(labels),
            "precision_vs_staff": round(labels[want] / reviewed, 3) if want and reviewed else None,
            "expected_label": want, "reviewed": reviewed,
            "diff": {"newly_hit": len(new_ids - old_hits), "no_longer_hit": len(old_hits - new_ids)} if compare_with else None,
            "sample": hits[:50],
            "note": "精确率只按审核员定案的案件算；样本少时不可信。沙箱不写任何数据。"}
