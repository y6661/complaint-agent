"""V2 No.005：规则走统一生命周期（草稿 → 测试 → 审核 → 影子 → 审批 → 灰度 → 生产）。

规则本身仍是 ruleset 的数据格式（条件树 AND / OR / NOT 任意嵌套 + 标准动作），这里只决定「哪个版本以什么模式参与初筛」：

- rules.json 里的 registry 是内置基线（原有的配置方式保留不动）；
- 生命周期里 kind=rule、key=rule_id 的对象覆盖同名基线规则：
    生产（未暂停）→ enforce；灰度 → 命中灰度分流的案件 enforce，其余案件 shadow；影子 → shadow；
    暂停 → 去掉覆盖，回到基线（基线没有这条规则就不参与）；草稿 / 测试 / 审核 / 已替换 / 归档 → 不参与。
- 影子版本与生产版本同时存在时两者都跑：生产版本给结果，影子版本只记录命中（rule_hits.mode=shadow）。

检查（进入审核、灰度、生产前）：
- 规则格式、条件树、动作、只能给轻处罚候选（ruleset.validate）；
- 与当前生效规则的静态冲突（提示，不拦截；运行时按保守动作裁决）；
- 进灰度前必须在沙箱里回放过历史案件（checks 记录回放结果）；
- 上生产时：引用的衍生特征必须已是生产版本；依赖的前置规则必须已在生效。
"""
from __future__ import annotations

import hashlib
import json

from . import derived, lifecycle, ruleset, sandbox

EXEC_FIELDS = ("execution_mode", "enabled")


def _spec_rule(o: dict, mode: str) -> dict:
    r = {k: v for k, v in o["spec"].items() if k not in EXEC_FIELDS}
    r.update(rule_id=o["key"], rule_version=int(o["version"]), execution_mode=mode, enabled=True,
             lifecycle_id=o["id"], lifecycle_status=o["status"])
    r.setdefault("effective_time", "")
    r.setdefault("expiry_time", "")
    r.setdefault("exclusions", {})
    return r


def validate(spec: dict, key: str = ""):
    if not isinstance(spec, dict):
        raise ValueError("规则规格必须是对象")
    if spec.get("rule_id") not in (None, "", key):
        raise ValueError("rule_id 必须与对象标识一致")
    body = {"rule_name": "", "rule_type": "", "risk_category": "", "priority": 100, "conditions": {}, "exclusions": {},
            "action": {}, "effective_time": "", "expiry_time": "", **spec,
            "rule_id": key or spec.get("rule_id") or "?", "rule_version": 1, "execution_mode": "shadow", "enabled": True,
            "requires": []}
    if not body["rule_name"]:
        raise ValueError("缺少规则名 rule_name")
    ruleset.validate([body])


def _lifecycle_rules() -> dict[str, dict]:
    """rule_id → {production, canary, shadow}（各取一个；同一状态有多个时取版本号最大的）。"""
    out: dict[str, dict] = {}
    for o in lifecycle.listing("rule"):
        if o["status"] in ("production", "canary", "shadow"):
            slot = out.setdefault(o["key"], {})
            if o["status"] not in slot or o["version"] > slot[o["status"]]["version"]:
                slot[o["status"]] = o
    return out


def effective_registry(base: list[dict], unit: str = "") -> list[dict]:
    """初筛实际使用的规则表。unit 是灰度分流单元（案件号）。"""
    lc = _lifecycle_rules()
    out = [r for r in base if r["rule_id"] not in lc]
    for rid, slot in lc.items():
        prod, can, sh = slot.get("production"), slot.get("canary"), slot.get("shadow")
        live_prod = prod if prod and not prod["paused"] else None
        base_rule = next((r for r in base if r["rule_id"] == rid), None)
        if can and unit and lifecycle.in_canary(unit, can["canary_percent"], f"rule:{rid}"):
            out.append(_spec_rule(can, "enforce"))
            if live_prod:
                out.append(_spec_rule(live_prod, "shadow"))
        else:
            if live_prod:
                out.append(_spec_rule(live_prod, "enforce"))
            elif base_rule:
                out.append(base_rule)
            if can:
                out.append(_spec_rule(can, "shadow"))
        if sh:
            out.append(_spec_rule(sh, "shadow"))
    return out


def version_tag() -> str:
    """生产版本规则内容的哈希：并入 rules_version，规则上线 / 回滚后旧的「不违规」结论不再复用。"""
    prods = sorted((o["key"], o["spec_sha256"]) for o in lifecycle.listing("rule", "production") if not o["paused"])
    return hashlib.sha1(json.dumps(prods).encode()).hexdigest()[:8] if prods else ""


def _check(o: dict) -> list[str]:
    from . import rules
    to = o.get("_to")
    errs: list[str] = []
    cand = _spec_rule(o, "enforce")
    base = rules.load_cfg().get("registry", [])
    reg = effective_registry(base)
    conflicts = ruleset.static_conflicts([r for r in reg if r["rule_id"] != o["key"]] + [cand])
    mine = [c for c in conflicts if o["key"] in c["rules"]]
    replay = None
    if to in ("canary", "production"):
        prev = next((r for r in reg if r["rule_id"] == o["key"] and r["execution_mode"] == "enforce"), None)
        replay = sandbox.run(cand, limit=500, compare_with=prev)
        replay = {k: replay[k] for k in ("scanned", "hits", "labels", "precision_vs_staff", "reviewed", "diff")}
    if to == "production":
        for f in ruleset.features_used(cand["conditions"]) | ruleset.features_used(cand.get("exclusions") or {}):
            if f.startswith(derived.PREFIX) and not lifecycle.active("derived_feature", f):
                errs.append(f"引用的衍生特征 {f} 还不是生产版本")
        live = {r["rule_id"] for r in reg if r["execution_mode"] == "enforce" and r.get("enabled", True)}
        for dep in cand.get("requires") or []:
            if dep not in live:
                errs.append(f"前置规则 {dep} 还没有生效")
    # 把检查结论写回对象，审批时可以看到（不改变状态）
    from . import db
    db.x("UPDATE gov_objects SET checks=? WHERE id=?",
         (json.dumps({"at": db.now(), "stage": to, "conflicts": mine, "replay": replay, "errors": errs}, ensure_ascii=False), o["id"]))
    return errs


def preview(spec: dict, key: str) -> dict:
    """编辑器里「试跑」：校验 + 冲突 + 沙箱回放，不写库。"""
    from . import rules
    validate(spec, key)
    o = {"key": key, "version": 0, "id": 0, "status": "draft", "spec": spec}
    cand = _spec_rule(o, "enforce")
    reg = effective_registry(rules.load_cfg().get("registry", []))
    prev = next((r for r in reg if r["rule_id"] == key and r["execution_mode"] == "enforce"), None)
    conflicts = [c for c in ruleset.static_conflicts([r for r in reg if r["rule_id"] != key] + [cand]) if key in c["rules"]]
    return {"describe": ruleset.describe(cand["conditions"]), "conflicts": conflicts, "replay": sandbox.run(cand, compare_with=prev)}


def palette() -> dict:
    """可视化编辑器用的选项：特征、算子、动作。"""
    from . import featurereg
    return {"features": [{"name": f["name"], "type": f["type"], "group": f["group"], "logic": f["logic"]} for f in featurereg.listing()
                         if not f["name"].endswith("*")],
            "prefix_features": [f["name"] for f in featurereg.listing() if f["name"].endswith("*")],
            "ops": list(ruleset.OPS), "stages": list(ruleset.STAGES), "actions": ruleset.ACTIONS,
            "categories": list(ruleset.CATEGORIES), "light_penalties": ["warn", "remove_content", "mute_1d"]}


lifecycle.register_validator("rule", validate)
lifecycle.register_check("rule", _check)
