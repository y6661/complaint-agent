"""统一安全复核闸门（V0.8，任务书 L5）。

所有自动动作——规则触发的确定性处罚、研判+复核后的自动处罚、自动驳回——都必须经过 gate()。
LLM 没有执行权：它的结论只是 verdict，能不能执行由这里和 rules.verify 的阻断级复核项决定。

gate 不放宽任何已有限制，只会多拦：
- 复核清单里任何阻断级（block）项失败 → 拦截
- 全局急停 auto_actions_paused → 拦截所有自动动作
- 自动处罚授权（V1.1）：auto_punish_authorized 必须为 true（默认 false，只有管理员能改），且 mode 不是 human_confirm_all。
  这一条在闸门里检查，所以确定性规则、研判自动执行、融合辅助等所有自动处罚路径都受约束，不依赖各路径自己判断 mode。
- 自动处罚：重处罚一律拦截；同一被举报人 24 小时内自动处罚次数超过上限 → 拦截（防止规则失控连环处罚）
- 自动驳回：初筛有生效的高风险信号、内容仍处于临时保护、疑似注入 → 拦截
"""
from __future__ import annotations

import datetime as dt


def gate(case: dict, verdict: dict, ver: dict, action: str, penalty: str | None = None) -> dict:
    from . import db, rules
    cfg = rules.load_cfg()
    reasons = []
    checks = {}
    checks["block_items"] = not ver.get("block_failed") and ver.get("passed", False)
    if not checks["block_items"]:
        reasons.append("复核未通过：" + "；".join((ver.get("issues") or ["阻断级复核项失败"])[:3]))
    checks["not_paused"] = not cfg.get("auto_actions_paused")
    if not checks["not_paused"]:
        reasons.append("自动动作已被全局暂停（急停开关）")
    risk = case.get("risk") or (case.get("prescreen") or {}).get("risk") or {}
    high = [m for m in risk.get("matched_rules", []) if m.get("mode") == "enforce" and m.get("level") == "high"]
    if action == "execute":
        checks["punish_authorized"] = cfg.get("auto_punish_authorized") is True
        if not checks["punish_authorized"]:
            reasons.append("自动处罚未授权（auto_punish_authorized=false），处罚一律人工确认")
        checks["mode_allows"] = cfg.get("mode") == "auto_light"
        if not checks["mode_allows"]:
            reasons.append("当前模式 human_confirm_all：所有处罚人工确认")
        heavy = penalty in cfg.get("heavy_penalties", [])
        checks["light_penalty"] = not heavy
        if heavy:
            reasons.append("重处罚必须人工确认")
        checks["light_allowlisted"] = penalty in cfg.get("light_penalties", [])
        if not checks["light_allowlisted"]:
            reasons.append("处罚不在自动执行范围")
        scenario = cfg["rules"].get(verdict.get("rule_id"), {}).get("scenario")
        threshold = cfg.get("auto_enabled_scenes", {}).get(scenario)
        confidence = verdict.get("confidence")
        checks["scene_authorized"] = threshold is not None and isinstance(confidence, (int, float)) and confidence >= threshold
        if not checks["scene_authorized"]:
            reasons.append("规则所属场景未开放自动执行或置信度不足")
        since = (dt.datetime.now() - dt.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        n = db.one("""SELECT COUNT(*) n FROM cases WHERE accused=? AND status IN ('executed','appealed') AND decided_by='rules'
                      AND updated_at>=? AND id!=?""", (case["accused"], since, case["id"]))["n"]
        cap = cfg.get("auto_daily_cap_per_user", 3)
        checks["rate_cap"] = n < cap
        if n >= cap:
            reasons.append(f"该用户 24 小时内已被自动处罚 {n} 次（上限 {cap}），改由人工确认")
        checks["has_evidence"] = bool(verdict.get("evidence"))
        if not checks["has_evidence"]:
            reasons.append("没有可核实的平台证据")
    elif action == "dismiss":
        checks["no_high_risk"] = not (high or rules._is_high_risk(case, cfg)
                                     or ((case.get("prescreen") or {}).get("features") or {}).get("high_risk"))
        if not checks["no_high_risk"]:
            reasons.append("高风险案件不能自动驳回")
        acts = case.get("actions") or {}
        checks["not_protected"] = not acts.get("protect_hidden")
        if acts.get("protect_hidden"):
            reasons.append("内容处于临时保护中，解除保护需要人工确认")
        inj = (case.get("prescreen") or {}).get("injection_suspect")
        checks["no_injection"] = not inj
        if inj:
            reasons.append("被举报内容疑似注入审核指令")
    else:
        reasons.append("未知的自动动作")
    # V2 No.011 / 012：证据冲突阻断自动处置；自动处罚要求可核验直接证据（E3 以上），处罚不得重于处罚矩阵
    from . import evidence
    try:
        a = evidence.assess(case, verdict, ver)
    except Exception as e:  # noqa: BLE001 - 评估失败按冲突处理（只会更保守）
        a = {"conflicts": [f"证据评估失败：{e}"], "level": "E0"}
    checks["no_evidence_conflict"] = not a["conflicts"]
    if a["conflicts"]:
        reasons.append("证据冲突，不能自动处置：" + "；".join(a["conflicts"][:2]))
    if action == "execute":
        checks["direct_evidence"] = a["level"] in ("E3", "E4")
        if not checks["direct_evidence"]:
            reasons.append(f"证据等级 {a['level']}，自动处罚需要可核验直接证据（E3）")
        sug = ver.get("penalty")
        checks["policy_conformant"] = bool(penalty) and penalty in cfg["penalties"] and not (
            sug in cfg["penalties"] and penalty != sug and _rank(cfg, penalty) > _rank(cfg, sug))
        if not checks["policy_conformant"]:
            reasons.append("处罚重于处罚矩阵给出的档位")
    return {"allow": not reasons, "reasons": reasons, "checks": checks, "evidence_level": a.get("level")}


def _rank(cfg: dict, p: str) -> int:
    return cfg["penalties"].get(p, {}).get("rank", 0)
