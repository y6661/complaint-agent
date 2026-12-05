"""八项发布校验（Aris 2026-12-06 确认的新清单；不是对历史原文的恢复）。

任何治理对象转为生产版本（canary → production、deprecated → production）前依次检查，全部通过才允许发布：
1. 结构校验      规格能通过该类对象的校验器（字段、取值、结构）。
2. 接口校验      规格里引用的能力（接口）都在接口注册中心登记；能力配置的 key 必须是已登记能力。
3. 变量校验      规格里的 $ 引用都指向存在的上游节点或输入；衍生特征 / 条件表达式只用白名单算子（由校验器检查）。
4. 权限校验      发布人有 release.production 权限，且不是创建者（职责分离）。
5. 安全校验      规格不能修改全局开关（自动处罚授权、执行模式、自动场景、影子信号等），不能带密钥；
                 各类对象自己的安全检查（处罚节点必须过闸门、首次即重处罚等）由该类检查函数执行。
6. 版本依赖校验  创建时记录的依赖对象，现在的生产版本必须和当时一致。
7. 实验与测试校验 有同一版本（哈希一致）、指标达标、且非创建者审批的实验（release_requires_experiment，默认开启）。
8. 发布与回滚校验 只能从灰度（或已替换的稳定版本）发布；发布后有明确的回滚目标（上一个生产版本或内置基线）。

草稿、测试、影子、灰度不经过这道门。紧急回滚（lifecycle.rollback）和安全暂停（lifecycle.pause）不被门禁阻塞，变更日志里记录豁免。
每次检查的结果写入对象的 checks.release_checks，后台「版本与发布」可以看到。
"""
from __future__ import annotations

import json

from . import db, lifecycle

NAMES = {"structure": "结构校验", "interface": "接口校验", "variables": "变量校验", "permission": "权限校验",
         "security": "安全校验", "dependencies": "版本依赖校验", "experiment": "实验与测试校验", "release_rollback": "发布与回滚校验"}
FORBIDDEN_KEYS = {"auto_punish_authorized", "auto_enabled_scenes", "real_execution", "shadow_signals", "auto_actions_paused",
                  "api_key", "apikey", "secret", "password", "token", "webhook"}


def _walk(x, path=""):
    if isinstance(x, dict):
        for k, v in x.items():
            yield path + "/" + str(k), k, v
            yield from _walk(v, path + "/" + str(k))
    elif isinstance(x, list):
        for i, v in enumerate(x):
            yield from _walk(v, f"{path}[{i}]")


def _refs(spec) -> set[str]:
    out = set()
    for _, _, v in _walk(spec):
        if isinstance(v, str) and v.startswith("$"):
            out.add(v[1:].split(".")[0])
    return out


def experiment_required() -> bool:
    from . import rules
    return rules.load_cfg().get("release_requires_experiment", True) is not False


def evaluate(o: dict) -> list[dict]:
    from . import capabilities
    res = []

    def add(key, ok, detail=""):
        res.append({"key": key, "name": NAMES[key], "ok": bool(ok), "detail": detail})

    spec = o["spec"] or {}
    # 1 结构
    try:
        if o["kind"] in lifecycle.VALIDATORS:
            lifecycle.VALIDATORS[o["kind"]](spec, o["key"])
        add("structure", True, "校验器通过" if o["kind"] in lifecycle.VALIDATORS else "该类对象没有专门校验器，规格为合法 JSON 对象")
    except ValueError as e:
        add("structure", False, str(e))
    # 2 接口
    caps = {n.get("capability") for n in spec.get("nodes", []) if isinstance(n, dict) and n.get("capability")} if o["kind"] == "workflow" else set()
    if o["kind"] == "capability_config":
        caps.add(o["key"])
    missing = sorted(c for c in caps if c not in capabilities.REGISTRY)
    add("interface", not missing, ("未登记的能力：" + "、".join(missing)) if missing else (f"引用 {len(caps)} 个已登记能力" if caps else "不引用接口"))
    # 3 变量
    refs = _refs(spec)
    if o["kind"] == "workflow":
        ids = {n.get("id") for n in spec.get("nodes", []) if isinstance(n, dict)}
        bad = sorted(r for r in refs if r != "input" and r not in ids)
        add("variables", not bad, ("引用了不存在的节点：" + "、".join(bad)) if bad else f"{len(refs)} 个引用均指向输入或上游节点（上游关系由结构校验检查）")
    else:
        add("variables", not refs, ("该类对象不支持 $ 变量引用：" + "、".join(sorted(refs))) if refs else "不含变量引用；表达式只用白名单算子（由结构校验检查）")
    # 4 权限
    actor, can_prod = o.get("_actor", ""), o.get("_can_production", False)
    perm_ok = can_prod and actor and actor != o["created_by"]
    add("permission", perm_ok, "发布人有生产发布权且不是创建者" if perm_ok else "发布人没有生产发布权，或是该版本的创建者")
    # 5 安全
    hits = sorted({p for p, k, _ in _walk(spec) if str(k).lower() in FORBIDDEN_KEYS})
    add("security", not hits, ("规格不能修改全局开关或携带密钥：" + "、".join(hits)) if hits else "不涉及全局开关和密钥；类别安全检查另行执行")
    # 6 依赖
    changed = []
    for dep, ver in (o.get("deps") or {}).items():
        dk, dkey = dep.split(":", 1)
        cur = lifecycle.active(dk, dkey, include_paused=True)
        if (cur["version"] if cur else None) != ver:
            changed.append(f"{dep} 创建时 v{ver}，现在 v{cur['version'] if cur else '无'}")
    add("dependencies", not changed, ("依赖已变化：" + "；".join(changed)) if changed else f"{len(o.get('deps') or {})} 个依赖与创建时一致")
    # 7 实验
    if experiment_required():
        from . import experiments
        ev = experiments.release_evidence(o)
        ok = bool(ev["approved_passed"])
        detail = (f"达标且已审批的实验：{ev['approved_passed']}" if ok else
                  "没有同一版本、指标达标且已审批的实验" + (f"（已审批但不达标：{ev['approved_not_passed']}）" if ev["approved_not_passed"] else "")
                  + (f"（待审批：{ev['pending']}）" if ev["pending"] else ""))
        add("experiment", ok, detail)
    else:
        add("experiment", True, "门禁已被管理员关闭（release_requires_experiment=false）")
    # 8 发布与回滚
    frm = o.get("_from", o["status"])
    prev = db.one("SELECT version FROM gov_objects WHERE kind=? AND key=? AND status IN ('production','deprecated') AND id!=? ORDER BY updated_at DESC LIMIT 1",
                  (o["kind"], o["key"], o["id"]))
    ok = frm in ("canary", "deprecated")
    add("release_rollback", ok, (f"从{'灰度' if frm == 'canary' else '已替换的稳定版本'}发布；回滚目标："
                                 + (f"v{prev['version']}" if prev else "内置基线（暂停即回到基线）")) if ok else "只能从灰度发布")
    return res


def _check(o: dict) -> list[str]:
    if o.get("_to") != "production":
        return []
    res = evaluate(o)
    cur = lifecycle.get(o["id"])["checks"] or {}
    db.x("UPDATE gov_objects SET checks=? WHERE id=?",
         (json.dumps({**cur, "release_checks": res, "release_checked_at": db.now()}, ensure_ascii=False), o["id"]))
    return [f"{r['name']}未通过：{r['detail']}" for r in res if not r["ok"]]


lifecycle.register_check("*", _check)
