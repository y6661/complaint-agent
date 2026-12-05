"""V2 No.002：通用初筛 —— 多标签 + 按需调度。

对每个进入初筛的案件，汇总已有的确定性信号，给出「可能涉及哪些风险类型」（可以同时多个）和「接下来该调哪些能力」：

- 标签来源：举报人选的场景、违规规则硬命中、风险词（lex_*）、风险资产（黑 / 观察名单）、内容模型分（启用时）、
  违规案例库相似度。每个来源有权重，同一标签取各来源的「或」合成分：1 - Π(1 - w_i)。
- 高危标签（cfg.high_risk_scenarios，如开盒 / 威胁 / 诈骗）只要有任何来源达到低门槛 high_risk_floor 就标为高危，
  并且调度计划一定包含完整研判和人工复核 —— 高危永远检查，不因分数低而跳过。
- 调度分级（tier）：
  1 = 规则 + 模型 + 检索即可（单一明确标签、无冲突、非高危），不调用大模型；
  2 = 需要大模型轻量研判（标签不明确或有多个）；
  3 = 大模型调查 + 人工（高危、或信号互相矛盾）。
- 初筛分类器只有「建议权」：它只产出标签和调度建议，不能驳回、不能结案、不能处罚，也不会改变现有主流程的去向。
  调度建议由治理工作流（Batch 6）和 LLM 分级调度（Batch 5）读取。

配置是治理对象 kind=triage、key=default（走统一生命周期）；没有生产版本时用 DEFAULTS。
"""
from __future__ import annotations

from . import lifecycle

DEFAULTS = {
    "weights": {"reporter_scene": 0.35, "hard_rule": 0.8, "lexicon": 0.45, "asset_block": 0.7, "asset_watch": 0.3,
                "ml": 1.0, "vector": 0.5},
    "label_threshold": 0.4,      # 合成分 ≥ 此值才算一个标签
    "high_risk_floor": 0.2,      # 高危标签任一来源合成分 ≥ 此值即按高危处理
    "tier1_min_score": 0.75,     # 单一标签且分数 ≥ 此值、非高危、无冲突 → tier 1
    "vector_min_sim": 0.85,
}
LEX_TO_SCENE = {"marketing": "spam", "fraud": "fraud", "insult": "harassment", "porn": "porn", "rumor": "rumor",
                "copyright": "copyright", "impersonate": "impersonate", "address": "privacy", "threat": "threat"}
ASSET_CAT_TO_SCENE = {"marketing": "spam", "fraud": "fraud", "insult": "harassment", "porn": "porn", "privacy": "privacy",
                      "threat": "threat", "rumor": "rumor", "spam": "spam", "impersonate": "impersonate"}


def config() -> dict:
    o = lifecycle.active("triage", "default")
    return {**DEFAULTS, **(o["spec"] if o else {}), "weights": {**DEFAULTS["weights"], **((o or {}).get("spec", {}).get("weights") or {})},
            "_version": o["version"] if o else 0}


def validate(spec: dict, key: str = ""):
    if key and key != "default":
        raise ValueError("初筛配置的对象标识只能是 default")
    allowed = set(DEFAULTS)
    bad = set(spec) - allowed
    if bad:
        raise ValueError(f"不认识的配置项：{'、'.join(sorted(bad))}")
    for k, v in (spec.get("weights") or {}).items():
        if k not in DEFAULTS["weights"] or not isinstance(v, (int, float)) or not 0 <= v <= 1:
            raise ValueError(f"权重 {k} 必须是已知来源，取值 0–1")
    for k in ("label_threshold", "high_risk_floor", "tier1_min_score", "vector_min_sim"):
        if k in spec and not (isinstance(spec[k], (int, float)) and 0 < spec[k] <= 1):
            raise ValueError(f"{k} 取值 (0, 1]")
    if spec.get("high_risk_floor", DEFAULTS["high_risk_floor"]) > spec.get("label_threshold", DEFAULTS["label_threshold"]):
        raise ValueError("高危门槛不能高于普通标签门槛（高危必须更容易被检查到）")


def assess(case: dict, f: dict, cfg: dict, hard_hits: list | None = None) -> dict:
    tc = config()
    w = tc["weights"]
    rules_def = cfg.get("rules", {})
    high = set(cfg.get("high_risk_scenarios", []))
    ev: dict[str, list] = {}

    def add(label, weight, source, detail=""):
        if label and weight > 0:
            ev.setdefault(label, []).append({"source": source, "w": round(weight, 3), "detail": str(detail)[:60]})

    if case.get("scenario"):
        add(case["scenario"], w["reporter_scene"], "举报人选择的场景")
    for h in hard_hits or []:
        add(rules_def.get(h.get("rule"), {}).get("scenario"), w["hard_rule"], "违规规则命中", h.get("id"))
    for lex, scene in LEX_TO_SCENE.items():
        words = f.get("lex_" + lex) or []
        if words:
            quoted = f.get("quoted_" + lex)
            add(scene, w["lexicon"] * (0.5 if quoted else 1), "风险词" + ("（全在引用里）" if quoted else ""), "、".join(words[:3]))
    for a in f.get("asset_hits") or []:
        scene = ASSET_CAT_TO_SCENE.get(a.get("category") or "")
        if a.get("list") == "block":
            add(scene, min(1.0, w["asset_block"] * (0.5 + float(a.get("confidence") or 0.5))), "黑名单资产", a.get("value"))
        elif a.get("list") == "watch":
            add(scene, w["asset_watch"], "观察名单资产", a.get("value"))
    for scene, p in (f.get("ml_scores") or {}).items():
        if isinstance(p, (int, float)) and scene != "normal":
            add(scene, w["ml"] * float(p), "内容模型", round(float(p), 3))
    if (f.get("vec_violation_sim") or 0) >= tc["vector_min_sim"]:
        top = next((t for t in f.get("vec_top") or [] if t.get("label") and t.get("label") != "normal"), None)
        if top:
            add(top.get("label"), w["vector"] * float(f["vec_violation_sim"]), "相似违规案例", top.get("label"))

    labels = []
    for label, items in ev.items():
        miss = 1.0
        for it in items:
            miss *= 1 - min(it["w"], 1.0)
        score = round(1 - miss, 3)
        is_high = label in high
        if score >= tc["label_threshold"] or (is_high and score >= tc["high_risk_floor"]):
            labels.append({"label": label, "score": score, "high_risk": is_high, "evidence": items})
    labels.sort(key=lambda x: -x["score"])
    high_risk = bool(f.get("high_risk")) or any(x["high_risk"] for x in labels)
    normal_sig = (f.get("vec_normal_sim") or 0) >= tc["vector_min_sim"] or bool(f.get("asset_exempt"))
    conflict = normal_sig and any(x["score"] >= tc["label_threshold"] for x in labels)
    if high_risk or conflict:
        tier = 3
    elif len(labels) == 1 and labels[0]["score"] >= tc["tier1_min_score"]:
        tier = 1
    else:
        tier = 2
    plan = ["rules", "assets", "features", "kb.search"] + (["ml.infer"] if f.get("ml_scores") is not None else [])
    if tier >= 2:
        plan.append("llm.light" if tier == 2 else "llm.investigate")
    if tier == 3:
        plan.append("human_review")
    reasons = []
    if high_risk:
        reasons.append("涉及高危场景：必须完整研判并人工复核")
    if conflict:
        reasons.append("风险信号与正常信号同时存在（互相矛盾）")
    if tier == 1:
        reasons.append(f"单一明确标签 {labels[0]['label']}（{labels[0]['score']}），无需大模型")
    if tier == 2:
        reasons.append("标签不明确或有多个，需要大模型辅助")
    if not labels:
        reasons.append("没有确定性风险信号")
    return {"labels": labels, "high_risk": high_risk, "conflict": conflict, "tier": tier, "plan": plan, "reasons": reasons,
            "config_version": tc["_version"], "authority": "recommend_only",
            "note": "初筛分类器只有建议权：标签和调度建议不是违规结论，不能驳回、结案或处罚"}


lifecycle.register_validator("triage", validate)
