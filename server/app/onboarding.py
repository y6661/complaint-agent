"""V2.4：接入引导。首次配置（/setup）完成后，引导管理员把 B 调查 Agent 要用的知识和数据接进来。

一页看清五件事，每件都可以跳过、之后再改：
1. 由谁决定案件去向：B 调查（B 版安装包默认）或 A 研判，一键切换；B 出错时自动退回 A。
2. AI 模型：有没有配置（Key 不回显）。
3. 规则库：社区规范文档（知识库页可编辑）和规则中心里的规则条数。
4. 判例库：人工定过的案件会自动进入（违规 / 不违规 / 疑难），B 每次开查前先查相似判例；
   也可以导入历史判例（JSONL）。导入的条目先进“待确认”，确认后 B 才会用到：一般由另一位有知识库权限的人员确认；
   负责人 2026-12-10 定：管理员可以自己确认自己导入的批次（单管理员装机时不会卡住），审计里记为“管理员自行确认”。
5. 业务平台接入：平台已有的规则引擎、向量库 / 相似案例库、只读数据接口（用户 / 内容 / 私信）。
   一张表单建平台 + 配回查；令牌只存在本机 config.local.json（文件权限 600），回查配置里只写环境变量名，
   不进数据库、不进审计、不交给模型，也不再回显。

写本机配置的项（AGENT_PRIMARY、LOOKUP_TOKEN_*）：环境变量 / server/.env 里已经设置的同名项优先，后台改不了，页面会注明。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import threading

from . import config, db

_lock = threading.Lock()
PRECEDENT_MAX = 2000


# ---------------- 本机配置（config.local.json） ----------------
def _read_local() -> dict:
    try:
        return json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def set_local_env(updates: dict) -> None:
    """把几项配置写进本机 config.local.json 并立即生效。值为空 = 删除该项。环境变量锁定的项拒绝修改。"""
    for k in updates:
        if not config.local_key_ok(k):
            raise ValueError(f"不能在后台设置 {k}")
        if k in config.ENV_LOCKED:
            raise ValueError(f"{k} 由环境变量或 server/.env 决定，请在那里修改")
    with _lock:
        body = _read_local()
        env = dict(body.get("env") or {})
        for k, v in updates.items():
            if v:
                env[k] = v
            else:
                env.pop(k, None)
        body["env"] = env
        body.setdefault("note", "含管理员口令和密钥，请勿提交到代码仓库或发给他人；环境变量 / server/.env 中的同名项优先。")
        tmp = config.LOCAL_CONFIG.with_suffix(".tmp")
        tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, config.LOCAL_CONFIG)
        for k, v in updates.items():
            if v:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)


# ---------------- 状态 ----------------
def status() -> dict:
    from . import agent_b, lookup, platforms, rules
    cfg = rules.load_cfg()
    primary = agent_b.primary()
    docs = sorted(config.KNOWLEDGE_DIR.glob("*.md"))
    sections = sum(len(re.findall(r"^## ", p.read_text(encoding="utf-8"), re.M)) for p in docs)
    prec = {r["kb"] + ":" + r["status"]: r["n"] for r in db.q(
        """SELECT kb, status, COUNT(*) n FROM vec_items WHERE kb IN ('violation','normal','hard')
           AND data_source IN ('staff_decided','human_labeled','imported') GROUP BY kb, status""")}
    plats = []
    for p in platforms.listing():
        if p["id"] == platforms.DEFAULT:
            continue
        lk = lookup.get_config(p["id"])
        res = sorted({r for s in lk.get("sources", []) for r in s.get("resources", [])}) if lk.get("enabled") else []
        plats.append({"id": p["id"], "name": p["name"], "status": p["status"], "resources": res,
                      "external_mode": (lk.get("external") or {}).get("mode", "shadow") if res else "",
                      "token_set": all(bool(os.environ.get(s.get("token_env") or "")) for s in lk.get("sources", []))
                      if lk.get("sources") else False})
    active = {k: prec.get(f"{k}:active", 0) for k in ("violation", "normal", "hard")}
    out = {
        "edition": "b" if config.env("CA_EDITION").lower() == "b" else "standard",
        "agent": {"primary": primary, "locked": "AGENT_PRIMARY" in config.ENV_LOCKED,
                  "shadow": agent_b.shadow_enabled() and primary == "a"},
        "model": {"configured": bool(config.LLM_API_KEY), "base_url": config.LLM_BASE_URL, "model": config.LLM_MODEL},
        "rules": {"documents": len(docs), "sections": sections, "rules": len(cfg.get("rules", {})),
                  "hard_rules": len(cfg.get("hard_rules", []))},
        "precedents": {"active": active, "pending": sum(v for k, v in prec.items() if k.endswith(":pending")),
                       "total_active": sum(active.values())},
        "platforms": plats,
    }
    out["steps"] = [
        {"key": "agent", "title": "选择研判 Agent", "done": True},
        {"key": "model", "title": "配置 AI 模型", "done": out["model"]["configured"]},
        {"key": "rules", "title": "核对规则库（社区规范）", "done": len(docs) > 0},
        {"key": "precedents", "title": "建立判例库", "done": out["precedents"]["total_active"] > 0},
        {"key": "platform", "title": "接入业务平台（规则引擎 / 向量库 / 数据接口）", "done": any(p["resources"] for p in plats)},
    ]
    return out


# ---------------- 切换研判 Agent ----------------
def set_primary(value: str, actor: str) -> dict:
    from . import rules
    if value not in ("a", "b"):
        raise ValueError("只能选 a（A 研判）或 b（B 调查）")
    set_local_env({"AGENT_PRIMARY": value})
    rules.audit(0, actor, "切换研判 Agent", {"primary": value})
    return status()["agent"]


# ---------------- 业务平台接入 ----------------
def connect_platform(body: dict, actor: str) -> dict:
    """一张表单：没有平台就新建；把只读接口地址、令牌、要接的资源、外部规则引擎的使用方式写进回查配置。"""
    from . import lookup, platforms, rules
    pid = (body.get("id") or "").strip()
    name = (body.get("name") or "").strip() or pid
    base_url = (body.get("base_url") or "").strip()
    token = (body.get("token") or "").strip()
    resources = [r for r in (body.get("resources") or []) if r in lookup.RESOURCES]
    mode = body.get("external_mode") or "shadow"
    label_map = _parse_label_map(body.get("label_map") or "")
    if not resources:
        raise ValueError("至少选一项要接入的内容")
    if token and (len(token) > 500 or any(c in token for c in "\r\n")):
        raise ValueError("令牌过长或含换行")
    created = None
    if not platforms.get(pid):
        created = platforms.create(pid, name, actor)
    elif pid == platforms.DEFAULT:
        raise ValueError("默认平台的数据就在本地，不需要接入")
    env_name = config.LOCAL_TOKEN_PREFIX + re.sub(r"[^A-Z0-9]", "_", pid.upper())[:40]
    cfg = {"enabled": True, "sources": [{"name": "main", "base_url": base_url, "token_env": env_name, "resources": resources}]}
    if "rules_engine" in resources or "similar_cases" in resources:
        cfg["external"] = {"mode": mode, "label_map": label_map}
    lookup.validate(cfg)                       # 先校验，通过了再写令牌
    if token:
        set_local_env({env_name: token})
    elif not os.environ.get(env_name):
        raise ValueError("请填写平台给的只读令牌")
    norm = lookup.set_config(pid, cfg, actor)
    rules.audit(0, actor, "接入引导：接入业务平台", {"platform": pid, "resources": resources, "external_mode": mode,
                                               "token_updated": bool(token)}, platform=pid)
    out = {"platform": pid, "lookup": norm}
    if created:
        out["keys"] = created.get("keys")       # 推送事件用的平台密钥，只在新建时显示一次
    return out


def _parse_label_map(text: str) -> dict:
    """“平台标签=规则编号”，一行一条。"""
    out = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        if "=" not in line:
            raise ValueError(f"标签对应关系格式是“平台标签=规则编号”：{line[:40]}")
        k, v = (x.strip() for x in line.split("=", 1))
        out[k] = v
    return out


# ---------------- 判例库导入 ----------------
def import_precedents(text: str, actor: str, platform: str = "default") -> dict:
    """导入历史判例。每行一个 JSON：{"text": 被举报的原文, "decision": "violation" | "no_violation",
    "rule": 规则编号（违规时）, "reason": 当时的理由, "scene": 场景（可选）}。
    入库前做隐私脱敏；按知识库治理规则先进“待审核”，另一位人员确认后 B 才会用到。"""
    from . import platforms, rules, vectors
    if platform != "default" and not platforms.get(platform):
        raise ValueError("平台不存在")
    known = set(rules.load_cfg().get("rules", {}))
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        raise ValueError("没有内容")
    if len(lines) > PRECEDENT_MAX:
        raise ValueError(f"一次最多导入 {PRECEDENT_MAX} 条")
    batch = "imp-" + dt.datetime.now().strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)
    ok, errors = 0, []
    for i, ln in enumerate(lines, 1):
        try:
            item = json.loads(ln)
            if not isinstance(item, dict):
                raise ValueError("不是 JSON 对象")
            t = str(item.get("text") or "").strip()
            d = item.get("decision")
            if not t:
                raise ValueError("缺少 text")
            if d not in ("violation", "no_violation"):
                raise ValueError("decision 只能是 violation / no_violation")
            rule = str(item.get("rule") or "")
            if d == "violation" and rule and rule not in known:
                raise ValueError(f"规则 {rule} 不存在")
            vectors.add("violation" if d == "violation" else "normal", t, label=d, scene=str(item.get("scene") or "")[:40],
                        rule_id=rule if d == "violation" else "", data_source="imported", added_by=actor, status="pending",
                        meta={"reason": str(item.get("reason") or "")[:300], "batch": batch}, platform=platform)
            ok += 1
        except (ValueError, TypeError) as e:
            if len(errors) < 20:
                errors.append(f"第 {i} 行：{e}")
    rules.audit(0, actor, "接入引导：导入历史判例", {"batch": batch, "imported": ok, "errors": len(lines) - ok, "platform": platform})
    return {"batch": batch, "imported": ok, "failed": len(lines) - ok, "errors": errors}


def approve_batch(batch: str, actor: str, role: str = "") -> dict:
    """确认一批导入的判例。非管理员不能确认自己导入的；管理员可以自行确认（审计里单独记明）。"""
    from . import rules, vectors
    rows = db.q("SELECT id, added_by FROM vec_items WHERE status='pending' AND json_extract(meta,'$.batch')=?", (batch,))
    if not rows:
        raise ValueError("这一批没有待确认的判例")
    own = any(r["added_by"] == actor for r in rows)
    if own and role != "admin":
        raise ValueError("不能确认自己导入的判例（需要另一人复核；管理员可以自行确认）")
    for r in rows:
        if r["added_by"] == actor:
            db.x("UPDATE vec_items SET status='active', meta=json_set(meta,'$.status_by',?,'$.self_approved',1) WHERE id=?",
                 (actor, r["id"]))
        else:
            vectors.set_status(r["id"], "active", actor)
    vectors._cache.clear()
    rules.audit(0, actor, "接入引导：管理员自行确认导入的判例" if own else "接入引导：确认导入的判例",
                {"batch": batch, "approved": len(rows)})
    return {"approved": len(rows), "self_approved": own}


def pending_batches() -> list[dict]:
    return db.q("""SELECT json_extract(meta,'$.batch') batch, added_by, COUNT(*) n, MIN(created_at) created_at FROM vec_items
                   WHERE status='pending' AND data_source='imported' AND json_extract(meta,'$.batch') IS NOT NULL
                   GROUP BY batch, added_by ORDER BY created_at DESC LIMIT 50""")
