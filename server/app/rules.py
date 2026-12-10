"""规则引擎：举报案件的确定性部分。

流程：受理 → ① 初筛（规则）→ ② 研判（Agent，见 investigator.py）→ ③ 复核（规则）→ ④ 执行（规则）/ 转人工
V0.2 起初筛分层：L0 受理校验 → L1 去重与历史复用 → 快照/硬规则/临时保护 → L2 确定性组合规则 → L3 风险识别。
各层规则在规则注册表里（ruleset.py，条件只读 features.py 算出的特征），支持生效/影子/关闭、版本和回滚。
- 规则做确定的事：去重、排队优先级、快照、分层硬规则、注入检测、证据核对、处罚矩阵、分流、执行与撤回。
- Agent 只给研判意见（违规 / 不违规 / 判断不了），不直接改任何社区数据。执行权只在本模块。
- 每一步写审计日志（audit 表）；处罚可撤回，撤回后按所有有效处罚重算用户状态。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import json
import logging
import os
import queue
import re
import tempfile
import threading
import time
from pathlib import Path

from . import assets
from . import community as cm
from . import config, db
from . import features as feats
from . import derived, rule_publish, ruleset, triage

log = logging.getLogger("rules")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  no TEXT UNIQUE,
  kind TEXT DEFAULT 'report',        -- report 举报 | appeal 申诉
  ticket_id INTEGER,
  reporter TEXT,                     -- 举报人/申诉人论坛账号（已验证绑定）
  reporter_uid TEXT,                 -- 小程序用户 ID（用于回推通知）
  target_kind TEXT,                  -- content | message | user
  target_id TEXT,
  accused TEXT,
  scenario TEXT,
  reason TEXT,
  attachments TEXT DEFAULT '[]',     -- 举报人提供的截图/链接说明（只作参考）
  status TEXT DEFAULT 'received',
  priority INTEGER DEFAULT 1,        -- 0 高危优先 | 1 普通 | 2 低信用举报人，排后
  data_source TEXT DEFAULT 'real',
  snapshot TEXT DEFAULT '{}',
  prescreen TEXT DEFAULT '{}',
  verdict TEXT DEFAULT '{}',
  verification TEXT DEFAULT '{}',
  final_rule TEXT DEFAULT '',
  final_penalty TEXT DEFAULT '',
  route_reason TEXT DEFAULT '',
  decided_by TEXT DEFAULT '',        -- rules | staff:名字
  actions TEXT DEFAULT '{}',         -- 执行/保护时改了哪些数据
  parent_case INTEGER,
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, actor TEXT, action TEXT, detail TEXT, created_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()
db.add_columns("cases", {"priority": "INTEGER DEFAULT 1", "content_hash": "TEXT DEFAULT ''", "content_version": "INTEGER DEFAULT 0",
                         "rules_version": "TEXT DEFAULT ''", "risk": "TEXT DEFAULT '{}'"})
# V2.1：业务平台（租户）。旧案件属于 default；external_id 是业务平台自己的事件/工单编号（幂等与回推对账用）
db.add_columns("cases", {"platform_id": "TEXT DEFAULT 'default'", "external_id": "TEXT DEFAULT ''",
                         "data_source": "TEXT DEFAULT 'real'"})
db.add_columns("audit", {"platform_id": "TEXT DEFAULT 'default'"})
db.x("CREATE INDEX IF NOT EXISTS idx_cases_platform ON cases(platform_id, status)")

STATUS_CN = {
    "received": "已受理", "screening": "初筛中", "investigating": "研判中", "pending_review": "待人工审核",
    "executing": "执行中", "executed": "已处罚", "dismissed": "未发现违规", "merged": "已合并", "revoked": "已撤销处罚",
    "appealed": "申诉中", "upheld": "申诉未通过", "partial": "申诉部分成立", "error": "处理出错",
    "needs_evidence": "待补证", "closed_insufficient": "证据不足结案",
}
DECISIONS = ("violation", "no_violation", "uncertain")

# ---------------- 配置 ----------------
RULES_FILE = config.DATA_DIR / "rules.json"
DEFAULT_FILE = config.SERVER_DIR / "rules.default.json"
_cfg_lock = threading.RLock()
_auto_lock = threading.RLock()


def load_cfg() -> dict:
    default = json.loads(DEFAULT_FILE.read_text(encoding="utf-8"))
    if RULES_FILE.exists():
        cfg = json.loads(RULES_FILE.read_text(encoding="utf-8"))
        if cfg.get("version", 1) >= default["version"]:
            default = cfg
        else:
            default = {**default, **cfg, "mode": "human_confirm_all", "auto_punish_authorized": False,
                       "auto_enabled_scenes": {}, "fusion": {**cfg.get("fusion", {}), "shadow_signals": True}}
    pause = db.one("SELECT paused FROM safety_pause WHERE id=1")
    if pause:
        default["auto_actions_paused"] = bool(pause["paused"])
    return default


with db._lock:
    db._db.execute("CREATE TABLE IF NOT EXISTS safety_pause (id INTEGER PRIMARY KEY CHECK (id=1), paused INTEGER NOT NULL)")
    db._db.commit()


def set_pause(paused: bool, actor: str, note: str):
    with _auto_lock:
        db.x("INSERT INTO safety_pause(id,paused) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET paused=excluded.paused",
             (paused,))
        audit(0, actor, "自动动作急停" if paused else "解除自动动作急停", {"note": note})


def save_cfg(cfg: dict):
    for need in ("version", "mode", "rules", "penalties", "hard_rules", "auto_enabled_scenes"):
        if need not in cfg:
            raise ValueError(f"缺少 {need}")
    if cfg["mode"] not in ("human_confirm_all", "auto_light"):
        raise ValueError("mode 只能是 human_confirm_all 或 auto_light")
    if not isinstance(cfg.get("auto_punish_authorized", False), bool):
        raise ValueError("auto_punish_authorized 必须是 true/false")
    for rid, r in cfg["rules"].items():
        for p in r.get("matrix", []):
            if p not in cfg["penalties"]:
                raise ValueError(f"{rid} 的处罚 {p} 不在 penalties 里")
    for sc, th in cfg["auto_enabled_scenes"].items():
        if not (isinstance(th, (int, float)) and 0 < th <= 1):
            raise ValueError(f"auto_enabled_scenes.{sc} 必须是 0~1 的置信度")
    for h in cfg["hard_rules"]:
        if h.get("tier") not in ("certain", "protect", "flag"):
            raise ValueError(f"{h.get('id')} 的 tier 只能是 certain/protect/flag")
        if h["tier"] == "certain" and h.get("patterns"):
            raise ValueError(f"{h['id']}：确定性规则只能用 exact 精确匹配，不能用正则")
        for pat in h.get("patterns", []):
            re.compile(pat)
    for pat in cfg.get("injection_patterns", []):
        re.compile(pat)
    ruleset.validate(cfg.get("registry", []))
    for pat in (cfg.get("risk_lexicon") or {}).values():
        re.compile(pat)
    with _auto_lock, _cfg_lock:
        temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=RULES_FILE.parent, delete=False)
        try:
            with temp:
                json.dump(cfg, temp, ensure_ascii=False, indent=2)
                temp.flush()
                os.fsync(temp.fileno())
            Path(temp.name).replace(RULES_FILE)
        finally:
            Path(temp.name).unlink(missing_ok=True)


# ---------------- 案件存取 ----------------
def audit(case_id: int, actor: str, action: str, detail=None, platform: str = ""):
    """审计记录带平台：有案件时取案件所属平台；平台级操作（建平台、轮换密钥、事件接入）由调用方给出。"""
    db.x("""INSERT INTO audit(case_id,actor,action,detail,created_at,platform_id)
            VALUES(?,?,?,?,?,COALESCE(NULLIF(?,''),(SELECT platform_id FROM cases WHERE id=?),'default'))""",
         (case_id, actor, action, json.dumps(detail or {}, ensure_ascii=False), db.now(), platform, case_id))
    if case_id and action in PUSH_ACTIONS:
        _push_platform(case_id, action, detail or {})


# V2.1 P3：其他业务平台的案件，在这些节点把「建议 / 状态」放进回推队列（不直接改业务平台数据）
PUSH_ACTIONS = {"执行处罚": "executed", "不予处罚": "dismissed", "撤回处罚": "revoked", "证据不足结案": "closed_insufficient",
                "受理申诉": "appeal_received", "申诉结论": "appeal_resolved", "申诉要求补证": "appeal_needs_evidence"}


def _push_platform(case_id: int, action: str, detail: dict):
    from . import outbox, platforms
    c = db.one("SELECT id,no,kind,platform_id,external_id,target_kind,target_id,accused,status,final_rule,final_penalty,parent_case "
               "FROM cases WHERE id=?", (case_id,))
    if not c or (c["platform_id"] or "default") == platforms.DEFAULT:
        return
    pid = c["platform_id"]
    body = {"case_no": c["no"], "external_id": c["external_id"], "kind": c["kind"], "event": PUSH_ACTIONS[action],
            "target": {"kind": c["target_kind"], "id": platforms.strip_ns(pid, c["target_id"] or "")},
            "accused": platforms.strip_ns(pid, c["accused"] or "")}
    if action == "执行处罚":
        cfg = load_cfg()
        rule, pen = detail.get("rule") or c["final_rule"], detail.get("penalty") or c["final_penalty"]
        body.update(rule={"id": rule, "name": cfg["rules"].get(rule, {}).get("name", "")},
                    penalty={"id": pen, "name": cfg["penalties"].get(pen, {}).get("name", "")},
                    note="人工确认后的处理建议：是否在你们的系统里执行由你们决定，我们不会直接修改你们的数据")
        outbox.enqueue(pid, "case.recommendation", body)
    else:
        if action == "不予处罚":
            body["reason"] = str(detail.get("reason", ""))[:300]
        if detail.get("outcome"):
            body["outcome"] = detail["outcome"]
        outbox.enqueue(pid, "case.status", body)


JSON_FIELDS = ("snapshot", "prescreen", "verdict", "verification", "actions", "attachments", "risk")


def get_case(cid: int) -> dict | None:
    c = db.one("SELECT * FROM cases WHERE id=?", (cid,))
    if c:
        for f in JSON_FIELDS:
            c[f] = json.loads(c[f] or "{}")
    return c


def case_by_no(no: str) -> dict | None:
    c = db.one("SELECT id FROM cases WHERE no=?", ((no or "").strip().upper(),))
    return get_case(c["id"]) if c else None


def update_case(cid: int, **fields):
    for f in JSON_FIELDS:
        if f in fields and not isinstance(fields[f], str):
            fields[f] = json.dumps(fields[f], ensure_ascii=False)
    fields["updated_at"] = db.now()
    keys = ", ".join(f"{k}=?" for k in fields)
    db.x(f"UPDATE cases SET {keys} WHERE id=?", (*fields.values(), cid))


def claim(cid: int, from_status: tuple, to_status: str) -> bool:
    """原子地把案件从某些状态切到新状态。两个人同时点「执行」只有一个会成功。"""
    marks = ",".join("?" * len(from_status))
    return db.xc(f"UPDATE cases SET status=?, updated_at=? WHERE id=? AND status IN ({marks})",
                 (to_status, db.now(), cid, *from_status)) == 1


def _notify_reporter(case: dict, text: str, ticket_status: str | None = None, resolution: str = ""):
    if case.get("reporter_uid"):
        s = db.current_session(case["reporter_uid"])
        t = db.get_ticket(case["ticket_id"]) if case.get("ticket_id") else None
        db.add_message(s["id"], "system", text, {"ticket": t["no"] if t else None, "case": case["no"]})
    if case.get("ticket_id"):
        fields = {}
        if ticket_status:
            fields["status"] = ticket_status
        if resolution:
            fields["resolution"] = resolution
        if fields:
            db.update_ticket(case["ticket_id"], "ai", text, **fields)
        else:
            db.log_ticket(case["ticket_id"], "ai", "案件进度", text)


def _notify_accused(case: dict, text: str):
    cm.notify(case["accused"], text)
    u = db.one("SELECT id FROM users WHERE forum_uid=? ORDER BY created_at DESC LIMIT 1", (case["accused"],))
    if u:
        s = db.current_session(u["id"])
        db.add_message(s["id"], "system", text, {"case": case["no"]})


# ---------------- 受理 ----------------
RISK_WORDS = {"privacy": r"开盒|人肉|手机号|住址|身份证|真名", "threat": r"威胁|弄死|杀了|上门|堵我|跟踪", "fraud": r"诈骗|骗了|转账|被骗"}


def _priority(cfg: dict, reporter: str, scenario_hint: str, reason: str) -> int:
    high = cfg.get("high_risk_scenarios", [])
    if scenario_hint in high or any(re.search(RISK_WORDS[s], reason or "") for s in high if s in RISK_WORDS):
        return 0
    u = cm.get_user(reporter) if reporter else None
    if u and u["credibility"] < cfg.get("credibility_threshold", 30):
        return 2
    return 1


def create_case(reporter: str, reporter_uid: str | None, target: str, reason: str, ticket_id: int | None,
                scenario_hint: str = "", attachments: list | None = None, platform: str = "default",
                target_kind: str = "", external_id: str = "") -> dict:
    """target：帖子/评论 ID（P1003、C2001）、私信 ID（M3001）或用户名/昵称。
    V2.1：其他平台由事件接口建案，给出 target_kind（content / message / user）和本平台内的编号，
    编号在这里加上平台前缀，只会查到本平台的数据。"""
    from . import platforms
    cfg = load_cfg()
    target = (target or "").strip()
    kind, tid, accused = "user", "", ""
    m = re.search(r"\b([PCM]\d{3,})\b", target.upper()) if platform == platforms.DEFAULT and not target_kind else None
    if target_kind:
        if target_kind not in ("content", "message", "user"):
            raise ValueError("target_kind 只能是 content / message / user")
        tid = platforms.ns(platform, target)
        if target_kind == "message":
            kind, accused = "message", (cm.get_message(tid) or {}).get("sender", "")
        elif target_kind == "content":
            kind, accused = "content", (cm.get_content(tid) or {}).get("author", "")
        else:
            accused = tid if cm.get_user(tid) else ""
            tid = accused or tid
    elif platform != platforms.DEFAULT and (cm.get_content(platforms.ns(platform, target)) or cm.get_message(platforms.ns(platform, target))):
        tid = platforms.ns(platform, target)
        c_, m_ = cm.get_content(tid), cm.get_message(tid)
        kind, accused = ("content", c_["author"]) if c_ else ("message", m_["sender"])
    elif m:
        tid = m.group(1)
        if tid.startswith("M"):
            msg = cm.get_message(tid)
            kind, accused = "message", (msg or {}).get("sender", "")
        else:
            c = cm.get_content(tid)
            kind, accused = "content", (c or {}).get("author", "")
    else:
        u = cm.find_user(target, platform)
        accused = u["username"] if u else ""
        tid = accused
    pr = _priority(cfg, reporter, scenario_hint, reason)
    with db.transaction():
        cid = db.x("""INSERT INTO cases(kind,ticket_id,reporter,reporter_uid,target_kind,target_id,accused,scenario,reason,
                      attachments,priority,created_at,updated_at,platform_id,external_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   ("report", ticket_id, reporter, reporter_uid, kind, tid, accused, scenario_hint, (reason or "")[:2000],
                    json.dumps((attachments or [])[:10], ensure_ascii=False), pr, db.now(), db.now(), platform, external_id[:128]))
        db.x("UPDATE cases SET no=? WHERE id=?", (db.record_number("AJ", cid), cid))
        audit(cid, "system", "受理举报", {"reporter": reporter, "target": target, "reason": reason, "priority": pr})
    return get_case(cid)


def create_appeal(original: dict, appellant_uid: str | None, reason: str, ticket_id: int | None) -> dict:
    with db.transaction():
        if not claim(original["id"], ("executed",), "appealed"):
            raise ValueError("该处罚不在可申诉状态")
        cid = db.x("""INSERT INTO cases(kind,ticket_id,reporter,reporter_uid,target_kind,target_id,accused,scenario,reason,
                      status,parent_case,route_reason,created_at,updated_at,platform_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   ("appeal", ticket_id, original["accused"], appellant_uid, original["target_kind"], original["target_id"],
                    original["accused"], original["scenario"], reason, "pending_review", original["id"],
                    "被处罚用户申诉，必须人工复核", db.now(), db.now(), original.get("platform_id") or "default"))
        no = db.record_number("SS", cid)
        db.x("UPDATE cases SET no=? WHERE id=?", (no, cid))
        # 申诉保留原案快照，避免后续修改影响复核证据。
        update_case(cid, snapshot={"original": {k: original.get(k) for k in
                    ("id", "no", "final_rule", "final_penalty", "decided_by", "route_reason",
                     "snapshot", "verdict", "verification", "actions")}})
        audit(original["id"], "system", "收到申诉", {"appeal": no, "reason": reason})
        audit(cid, "system", "受理申诉", {"original": original["no"], "reason": reason})
    return get_case(cid)


# ---------------- ① 初筛 ----------------
def _content_texts(case: dict) -> list[str]:
    if case["target_kind"] == "content":
        return cm.all_versions(case["target_id"])
    if case["target_kind"] == "message":
        m = cm.get_message(case["target_id"])
        return [m["content"]] if m else []
    return []


def snapshot(case: dict) -> dict:
    snap: dict = {"taken_at": db.now()}
    if case["target_kind"] == "content":
        snap["content"] = cm.get_content(case["target_id"])
        snap["edits"] = cm.edit_history(case["target_id"])
    elif case["target_kind"] == "message":
        snap["message"] = cm.get_message(case["target_id"])
    if case["accused"]:
        snap["accused"] = cm.get_user(case["accused"])
        snap["accused_violations"] = cm.violations(case["accused"])
    if case["reporter"]:
        snap["reporter"] = cm.get_user(case["reporter"])
    return snap


def is_self_disclosure(cfg: dict, text: str, start: int) -> bool:
    """号码前面紧挨着“本人/我自己的/联系我”之类的说法 → 本人公开。"""
    pat = cfg.get("self_disclosure_before")
    return bool(pat and re.search(pat, text[max(0, start - 14):start]))


def match_hard_rules(cfg: dict, texts: list[str], exempted: list | None = None) -> list[dict]:
    hits = []
    for h in cfg.get("hard_rules", []):
        found = downgraded = None
        for t in texts:
            for ex in h.get("exact", []):
                if ex and ex in t:
                    found = ex
            for pat in h.get("patterns", []):
                for m in re.finditer(pat, t):
                    if (h.get("self_disclosure_downgrade") or h.get("self_disclosure_exempt")) and is_self_disclosure(cfg, t, m.start()):
                        if exempted is not None:
                            exempted.append({"id": h["id"], "match": m.group(0)})
                        downgraded = downgraded or m.group(0)
                        continue
                    found = m.group(0)
                    break
            if found:
                break
        if found:
            hits.append({"id": h["id"], "tier": h["tier"], "rule": h["rule"], "name": h["name"], "match": found})
        elif downgraded and h.get("self_disclosure_downgrade"):
            # V0.2：本人公开只降低风险等级（保护 → 标记，不隐藏），不豁免研判
            hits.append({"id": h["id"], "tier": "flag", "rule": h["rule"], "name": h["name"] + "（本人公开，降级为标记）",
                         "match": downgraded, "downgraded_from": h["tier"]})
    return hits


def detect_injection(cfg: dict, texts: list[str]) -> list[str]:
    out = []
    for t in texts:
        for pat in cfg.get("injection_patterns", []):
            m = re.search(pat, t, re.I)
            if m:
                out.append(m.group(0))
    return out


def rules_version(cfg: dict) -> str:
    """规则集版本：配置版本 + 违规规则定义（含处罚矩阵）+ 注册表规则内容。历史「不违规」结论只在规则集版本一致时复用。
    只切换执行模式（影子/生效）不算规则变更；改条件、改动作、改处罚矩阵都算。"""
    body = json.dumps(cfg.get("rules", {}), ensure_ascii=False, sort_keys=True)
    h = hashlib.sha1((body + ruleset.registry_hash(cfg.get("registry", []), with_mode=False) + rule_publish.version_tag())
                     .encode()).hexdigest()[:10]
    return f"{cfg.get('version', 1)}-{h}"


LEVELS = {"low": 1, "medium": 2, "high": 3}
LEVEL_CN = {0: "无", 1: "低", 2: "中", 3: "高"}


def _guess_scenario_from_text(cfg: dict, text: str) -> str:
    """举报理由为空时按内容判断场景（只决定送哪个研判场景，不是违规结论）。"""
    lex = cfg.get("risk_lexicon") or {}
    order = [("threat", "threat"), ("privacy", "address"), ("fraud", "fraud"), ("spam", "marketing"), ("porn", "porn"),
             ("impersonate", "impersonate"), ("copyright", "copyright"), ("rumor", "rumor"), ("harassment", "insult")]
    if feats.PHONE_RE.search(text) or feats.ID_RE.search(text):
        if not re.search(lex.get("marketing", "^$"), text):
            return "privacy"
    for scen, key in order:
        if lex.get(key) and re.search(lex[key], text):
            return scen
    return ""


def _protect(case: dict, cid: int, why: str, hours: int | None, cfg: dict, actions: dict):
    """临时保护：隐藏被举报内容。不是处罚；有有效期和复核时限，到期由 sweep() 处理。"""
    if case["target_kind"] != "content":
        return
    c = cm.get_content(case["target_id"])
    if not c:
        return
    if not c["hidden"]:
        cm.hide_content(case["target_id"], f"{why}，临时隐藏待核实")
        actions.setdefault("protect_hidden", []).append(case["target_id"])
    h = hours or cfg.get("protect_hours", 48)
    now = dt.datetime.now()
    p = actions.setdefault("protect", {})
    if _is_high_risk(case, cfg):
        p["high_risk"] = True
    p["until"] = max(p.get("until", ""), (now + dt.timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S"))
    p.setdefault("review_by", (now + dt.timedelta(hours=cfg.get("protect_review_hours", 12))).strftime("%Y-%m-%d %H:%M:%S"))
    p.setdefault("reasons", []).append(why)


def _stage_brief(st: dict) -> dict:
    pick = lambda hs: [{"id": h["rule_id"], "v": h["rule_version"], "action": h["action"]["type"], "why": h["why"]} for h in hs]
    return {"applied": pick(st["applied"]), "shadow": pick(st["shadow"]), "blocked": pick(st.get("blocked", [])),
            "conflicts": st["conflicts"]}


def prescreen(case: dict) -> dict:
    """返回 {"next": "investigate"|"merged"|"reused_executed"|"reused_dismissed"|"certain_execute"|"human"
             |"needs_evidence"|"customer_service"|"reject", ...}"""
    cfg = load_cfg()
    cid = case["id"]
    # V2 No.005：内置规则表 + 生命周期里的规则版本（生产 / 灰度按案件号分流 / 影子）
    reg = rule_publish.effective_registry(cfg.get("registry", []), case.get("no") or str(cid))
    res: dict = {"checks": [], "stages": {}, "flags": []}
    risk: dict = {"matched_rules": [], "evidence_ids": [], "protection_action": None}

    def done(next_, **kw):
        res.update(next=next_, **kw)
        lv = max([LEVELS.get(m["level"], 0) for m in risk["matched_rules"] if m["mode"] == "enforce"] or [0])
        lv_sh = max([LEVELS.get(m["level"], 0) for m in risk["matched_rules"]] or [0])
        cats = sorted(risk["matched_rules"], key=lambda m: -LEVELS.get(m["level"], 0))
        risk.update(risk_type=(cats[0]["category"] if cats else ""), risk_level=LEVEL_CN[lv], risk_level_with_shadow=LEVEL_CN[lv_sh],
                    next_action=next_, note="风险标签不是违规结论，只用于排序、临时保护和提示研判")
        res["risk"] = risk
        update_case(cid, prescreen=res, risk=risk)
        audit(cid, "rules", "初筛", {k: v for k, v in res.items() if k not in ("features", "context")})
        return res

    # 不存在的对象：直接不受理（不进注册表，没有可算的特征）
    if not case["accused"]:
        res["stages"]["acceptance"] = {"applied": [{"id": "A001", "action": "reject"}]}
        return done("reject", reason="找不到被举报的内容或用户（从未存在），请提供帖子/评论编号或对方用户名")

    update_case(cid, rules_version=rules_version(cfg))
    case = get_case(cid)
    cfg = tenant_cfg(cfg, case.get("platform_id") or "default")
    texts = _content_texts(case)
    exempted: list = []
    hits = match_hard_rules(cfg, texts, exempted)
    inj = detect_injection(cfg, texts)
    f = feats.compute(case, cfg, hits, inj, exempted)
    if f["reason_empty"] and not case["scenario"]:
        f["scenario"] = _guess_scenario_from_text(cfg, "\n".join(texts))
        f["high_risk"] = f["scenario"] in cfg.get("high_risk_scenarios", [])
    derived_vals = derived.apply(f)  # V2 No.004：衍生特征（只是值，不产生动作）
    if derived_vals:
        res["derived"] = derived_vals
    # V2 No.002：多标签初筛 + 调度建议（只有建议权，不改变下面的去向）
    res["triage"] = triage.assess(case, f, cfg, hits)
    update_case(cid, content_hash=f["content_hash"], content_version=f["content_version"])
    if f.get("asset_hits"):
        assets.record_hits(cid, f["asset_hits"])
    res["features"] = {k: v for k, v in feats.public(f).items() if not k.startswith("lex_") or v}
    if inj:
        res["injection_suspect"] = inj
    res["context"] = f["_context"]
    risk["evidence_ids"] = [case["target_id"]] if f["target_exists"] and case["target_kind"] != "user" else []

    def run(stage):
        st = ruleset.run_stage(reg, stage, f, cid)
        res["stages"][stage] = _stage_brief(st)
        return st

    # ---------- L0 受理校验 ----------
    st = run("acceptance")
    for h in st["applied"]:
        t = h["action"]["type"]
        if t == "lower_priority" and not f["high_risk"]:
            update_case(cid, priority=2)
            res["checks"].append("举报较频繁，排队优先级降低")
        if t == "classify_by_content" and f["scenario"] and not case["scenario"]:
            update_case(cid, scenario=f["scenario"])
            res["checks"].append(f"举报理由为空，按内容判断为「{f['scenario']}」场景")
        if t == "investigate_with_context":
            res["checks"].append(f"被举报内容很短，已自动检索上下文（被举报人在帖子/私信里的其他发言 {f['ctx_accused_len']} 字）")
    d = st["decision"]
    if d:
        t, why = d["action"]["type"], d["action"].get("reason", d["name"])
        if t == "reject":
            return done("reject", reason=why, rule=d["rule_id"])
        if t == "customer_service":
            return done("customer_service", reason=why, rule=d["rule_id"])
    res["checks"].append("被举报对象存在" + ("（已被删除，按平台留存的版本审查）" if f["target_deleted"] else ""))

    # ---------- L1 去重与历史复用 ----------
    st1 = run("dedupe")
    for h in st1["applied"]:
        if h["action"]["type"] == "flag":
            res["flags"].append(h["action"].get("label", h["rule_id"]))
            risk["matched_rules"].append({"id": h["rule_id"], "mode": "enforce", "level": "medium", "category": "report_cluster"})
        if h["action"]["type"] == "reinvestigate":
            res["checks"].append(f"{h['rule_id']} {h['name']}")
    d1 = st1["decision"]
    if d1:
        t = d1["action"]["type"]
        if t == "merge":
            pid = f["open_dup_id"]
            update_case(cid, parent_case=pid)
            parent = get_case(pid)
            acts = dict(parent["actions"] or {})
            acts.setdefault("merged_reports", []).append({"case": case["no"], "reporter": case["reporter"], "reason": case["reason"],
                                                          "attachments": case["attachments"], "at": db.now()})
            fields = {"actions": acts}
            if case["attachments"]:
                fields["attachments"] = (parent["attachments"] or []) + case["attachments"]
            update_case(pid, **fields)
            audit(pid, "rules", "合并重复举报（追加举报记录和证据）", {"from": case["no"], "reporter": case["reporter"],
                                                         "reason": case["reason"], "attachments": case["attachments"]})
            if parent["status"] == "needs_evidence" and (case["attachments"] or not f["reason_empty"]):
                if claim(pid, ("needs_evidence",), "received"):
                    audit(pid, "rules", "收到补充材料，重新处理", {"from": case["no"]})
                    process_async(pid)
            return done("merged", into=f["open_dup"], rule=d1["rule_id"], reason=f"该内容已在处理中（案件 {f['open_dup']}），已合并")
        if t == "reuse_executed":
            prev = case_by_no(f["hist_executed"])
            update_case(cid, parent_case=prev["id"] if prev else None)
            return done("reused_executed", into=f["hist_executed"], rule=d1["rule_id"],
                        reason=f"该内容（同一版本）已确认违规并处理（案件 {f['hist_executed']}），不重复处罚")
        if t == "reuse_dismissed":
            return done("reused_dismissed", into=f["hist_dismissed"], rule=d1["rule_id"],
                        reason=f"该内容（同一版本）近期已核实不违规（案件 {f['hist_dismissed']}），规则未变更、无新证据，复用结论")
    res["checks"].append("无可合并或复用的历史案件")

    update_case(cid, snapshot=snapshot(case))
    res["checks"].append("已保存内容快照（含历史版本）")

    res["hard_hits"] = hits
    if exempted:
        res["self_disclosure"] = exempted
        res["checks"].append("号码属于本人公开：风险降级为标记、不临时隐藏，但照常研判")
    if inj:
        res["injection_suspect"] = inj
        audit(cid, "rules", "疑似注入审核指令", {"matches": inj})
    rep = cm.get_user(case["reporter"]) if case["reporter"] else None
    res["reporter_credibility"] = rep["credibility"] if rep else None

    actions = dict(get_case(cid)["actions"] or {})
    for h in hits:
        risk["matched_rules"].append({"id": h["id"], "mode": "enforce", "level": "high" if h["tier"] == "protect" else
                                      ("low" if h.get("downgraded_from") else "medium"),
                                      "category": cfg["rules"].get(h["rule"], {}).get("scenario", "")})
        if h["tier"] == "protect":
            _protect(case, cid, f"命中{h['name']}", None, cfg, actions)
            audit(cid, "rules", "临时隐藏内容（保护性措施，不是处罚）", h)

    # ---------- L0（续）：需要先拿到快照/硬规则的受理分流 ----------
    if d and d["action"]["type"] in ("needs_evidence", "to_human"):
        _save_protect(cid, actions, risk)
        if d["action"]["type"] == "needs_evidence":
            return done("needs_evidence", reason=d["action"]["reason"], rule=d["rule_id"])
        return done("human", reason=d["action"]["reason"], rule=d["rule_id"])

    # ---------- L2 确定性组合规则 ----------
    st2 = run("deterministic")
    for h in st2["applied"] + st2["shadow"]:
        risk["matched_rules"].append({"id": h["rule_id"], "mode": h["mode"], "level": "high", "category": h["risk_category"]})
    for h in st2["applied"]:
        if h["action"]["type"] == "protect":
            _protect(case, cid, h["name"], h["action"].get("hours"), cfg, actions)
    # ---------- L3 风险识别 ----------
    st3 = run("risk")
    for h in st3["applied"] + st3["shadow"]:
        risk["matched_rules"].append({"id": h["rule_id"], "mode": h["mode"], "level": h["action"].get("level", "medium"),
                                      "category": h["risk_category"]})
    for h in st3["applied"]:
        t = h["action"]["type"]
        if t == "protect":
            _protect(case, cid, h["name"], h["action"].get("hours"), cfg, actions)
        elif t == "raise_priority":
            update_case(cid, priority=0)
        elif t == "lower_priority" and not f["high_risk"]:
            update_case(cid, priority=2)
    _save_protect(cid, actions, risk)
    res["priority"] = get_case(cid)["priority"]

    d2 = st2["decision"]
    if d2 and not inj:
        a = d2["action"]
        if a["type"] == "to_human":
            return done("human", reason=a.get("reason", d2["name"]), rule=d2["rule_id"])
        if a["type"] == "punish_candidate":
            rule = f.get("confirmed_hash_rule") if a.get("rule") == "$confirmed_hash_rule" else a.get("rule")
            rscen = cfg["rules"].get(rule, {}).get("scenario", "")
            other = [m for m in risk["matched_rules"] if m["mode"] == "enforce" and m["level"] == "high" and m["category"]
                     and m["category"] not in (rscen, d2["risk_category"]) and m["id"] != d2["rule_id"]]
            if other:
                res["conflict"] = {"punish": d2["rule_id"], "other_high_risk": [m["id"] for m in other]}
                return done("human", reason=f"确定性处罚规则 {d2['rule_id']} 与其他高风险信号（"
                                            + "、".join(m["id"] for m in other[:3]) + "）同时命中，按保守原则转人工", rule=d2["rule_id"])
            if rule in cfg["rules"]:
                return done("certain_execute", hit={"id": d2["rule_id"], "tier": "certain", "rule": rule, "name": d2["name"],
                                                    "match": "；".join(d2["why"][:4]), "penalty": a.get("penalty")})
    certain = [h for h in hits if h["tier"] == "certain"]
    if certain and not inj:
        return done("certain_execute", hit=certain[0])
    return done("investigate")


def _save_protect(cid: int, actions: dict, risk: dict):
    if actions.get("protect"):
        if any(m["mode"] == "enforce" and m["level"] == "high" for m in risk["matched_rules"]):
            actions["protect"]["high_risk"] = True
        risk["protection_action"] = {"type": "hide", "content_ids": actions.get("protect_hidden", []), **actions["protect"]}
        update_case(cid, actions=actions)


# ---------------- ③ 复核 ----------------
def _norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", s or "").lower()


def _evidence_text(src: str, eid: str) -> tuple[list[str], str]:
    eid = cm._norm_id(eid)
    if src == "content":
        c = cm.get_content(eid)
        return (cm.all_versions(eid), c["author"]) if c else ([], "")
    if src == "message":
        m = cm.get_message(eid)
        return ([m["content"]], m["sender"]) if m else ([], "")
    return [], ""


def validate_verdict(raw, cfg: dict) -> tuple[dict, list[str]]:
    """严格校验 Agent 输出的格式。不合规的字段丢弃并记为问题，案件转人工。"""
    errs = []
    if not isinstance(raw, dict):
        return {"decision": "uncertain", "evidence": [], "confidence": 0}, ["研判输出不是对象"]
    v: dict = {"scenario": raw.get("scenario"), "trace": raw.get("trace", [])[:30]}
    if isinstance(raw.get("prompt_version"), dict):
        v["prompt_version"] = raw["prompt_version"]
    d = raw.get("decision")
    if d not in DECISIONS:
        errs.append(f"decision 不合法：{d!r}")
        d = "uncertain"
    v["decision"] = d
    try:
        conf = float(raw.get("confidence"))
        if not 0 <= conf <= 1:
            raise ValueError
    except (TypeError, ValueError):
        errs.append("confidence 必须是 0~1 的数字")
        conf = 0.0
    v["confidence"] = conf
    if d == "violation":
        if raw.get("rule_id") not in cfg["rules"]:
            errs.append(f"规则 {raw.get('rule_id')!r} 不存在")
        v["rule_id"] = raw.get("rule_id")
        v["severity"] = raw.get("severity") if raw.get("severity") in ("minor", "normal", "severe") else "normal"
        v["proposed_penalty"] = raw.get("proposed_penalty") if raw.get("proposed_penalty") in cfg["penalties"] else None
    ev_in = raw.get("evidence") or []
    if not isinstance(ev_in, list):
        errs.append("evidence 必须是列表")
        ev_in = []
    if len(ev_in) > 10:
        errs.append("证据超过 10 条，只取前 10 条")
    ev = []
    for e in ev_in[:10]:
        if not isinstance(e, dict) or e.get("source") not in ("content", "message") \
                or not (re.fullmatch(r"[PCMpcm]\d{3,}", str(e.get("id", "")))
                        or re.fullmatch(r"[a-z][a-z0-9_-]{1,31}:[A-Za-z0-9_.@-]{1,128}", str(e.get("id", "")))) \
                or not isinstance(e.get("quote"), str):
            errs.append(f"证据格式不合法：{str(e)[:80]}")
            continue
        ev.append({"source": e["source"], "id": cm._norm_id(e["id"]), "quote": e["quote"][:300],
                   "role": "context" if e.get("role") == "context" else "violation",
                   "explanation": str(e.get("explanation", ""))[:300]})
    v["evidence"] = ev
    for f, n in (("summary", 200), ("reasoning", 3000), ("conflicts", 1000), ("caveats", 1000)):
        v[f] = str(raw.get(f) or "")[:n]
    fu = raw.get("follow_up") or []
    # 后续建议只对“不违规”有意义（违规已交处罚流程）；不认识的值丢掉
    v["follow_up"] = [x for x in dict.fromkeys(fu) if x in ("watch_accused", "warn_reporter")] \
        if isinstance(fu, list) and d == "no_violation" else []
    return v, errs


def matrix_penalty(cfg: dict, rule_id: str, accused: str, severity: str) -> tuple[str, int]:
    p = penalty_decision(cfg, rule_id, accused, severity)
    return p["penalty"], p["nth"]


def penalty_decision(cfg: dict, rule_id: str, accused: str, severity: str = "normal", evidence_n: int | None = None,
                     harm: str = "normal", persistent: bool = False) -> dict:
    """处罚矩阵（V0.8）：违规类型（规则的阶梯）× 有效历史 × 严重程度 × 实际危害 × 风险持续性，受证据强度约束。
    - 有效历史：只算未撤销、在 history_window_days（默认 365 天）内的同规则违规
    - 严重 / 危害大 / 持续（批量、多版块） 各上调一档
    - 证据强度：可核实证据不足 2 条时不允许因「严重/危害/持续」上调（防止未经验证的过度处罚）
    返回 {penalty, nth, index, factors}"""
    from . import penalty as pm
    mx = pm.matrix_for(cfg, rule_id)  # V2 No.012：生命周期里的生产版处罚矩阵覆盖 rules.json 阶梯（没有时与原行为一致）
    matrix = mx["ladder"]
    since = (dt.datetime.now() - dt.timedelta(days=mx["window_days"])).strftime("%Y-%m-%d %H:%M:%S")
    prior = len([x for x in cm.violations(accused) if x["rule"] == rule_id and x["created_at"] >= since])
    ups = {"severe": severity == "severe", "high_harm": harm == "high", "persistent": bool(persistent)}
    counted = {k: v for k, v in ups.items() if k in mx["aggravating"]}
    strong = evidence_n is None or evidence_n >= 2
    bump = sum(counted.values()) if strong else min(sum(counted.values()), 1 if counted.get("severe") and evidence_n else 0)
    down = 1 if "minor" in mx["mitigating"] and severity == "minor" else 0
    idx = max(0, min(prior + bump - down, len(matrix) - 1))
    return {"penalty": matrix[idx], "nth": prior + 1, "index": idx,
            "factors": {"rule": rule_id, "valid_prior_in_window": prior, **ups, "evidence_n": evidence_n,
                        "evidence_strong": strong, "bump": bump, "mitigation": down,
                        "matrix_version": mx["version"], "matrix_source": mx["source"]}}


URL_RE = re.compile(r"(?:https?://)?((?:[\w-]+\.)+(?:com|cn|net|org|io|top|xyz|cc|me|info|vip|shop))(/[\w./?=&%#-]*)?", re.I)
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
WX_RE = re.compile(r"(?:微信|vx|VX|[Vv]信|加[Vv])\s*[:：号]?\s*([A-Za-z][\w-]{5,19})")


def _domain_ok(cfg: dict, domain: str) -> bool:
    d = domain.lower()
    return any(d == w or d.endswith("." + w) for w in cfg.get("link_whitelist", []))


def _fact_guards(case: dict, verdict: dict, cfg: dict) -> list[str]:
    """用平台上能确定的事实，拦下明显站不住的处罚意见（只会转人工，不会驳回）。"""
    out = []
    rule = verdict.get("rule_id")
    texts = _content_texts(case)
    if rule == "R-SPAM":
        if case["accused"] in cfg.get("official_accounts", []):
            out.append(f"{case['accused']} 是官方/版务账号，广告引流需人工确认")
        domains = [m.group(1) for t in texts for m in URL_RE.finditer(t)]
        contacts = [1 for t in texts if PHONE_RE.search(t) or WX_RE.search(t)]
        if domains and all(_domain_ok(cfg, d) for d in domains) and not contacts:
            out.append("内容里的链接都在可信域名白名单内，且没有其他联系方式，需人工确认是否算引流")
    if rule == "R-PRIVACY":
        nums = [(t, m) for t in texts for rx in (PHONE_RE, ID_RE) for m in rx.finditer(t)]
        if nums and all(is_self_disclosure(cfg, t, m.start()) for t, m in nums):
            out.append("内容里的号码都是发布者本人公开自己的，需人工确认是否构成泄露他人隐私")
    return out


def tenant_cfg(cfg: dict, platform: str) -> dict:
    """V2.1 租户隔离：HR-KNOWN-SCAM 的 exact 名单是从默认平台的人工定案里学到的（属于默认平台的私有数据），
    其他平台不使用；规则正则、词表、处罚档位等属于公共政策，各平台共用。"""
    if platform == "default":
        return cfg
    import copy
    c = copy.deepcopy(cfg)
    for h in c.get("hard_rules", []):
        if h.get("id") == "HR-KNOWN-SCAM":
            h["exact"] = []
    return c


def learn_identifiers(cid: int):
    """人工确认的诈骗/广告案件：把证据里的号码和站外链接记入 HR-KNOWN-SCAM（保护档）。
    V2.1：其他平台的案件只沉淀为该平台私有的风险资产，不写进共用的 rules.json。"""
    case = get_case(cid)
    pid = case.get("platform_id") or "default"
    cfg = load_cfg()
    if case["final_rule"] not in cfg.get("learn_identifiers_from", []):
        return
    hr = next((h for h in cfg["hard_rules"] if h["id"] == "HR-KNOWN-SCAM"), None)
    if not hr:
        return
    found = []
    for ev in (case["verdict"] or {}).get("evidence", []):
        q = ev.get("quote", "")
        found += PHONE_RE.findall(q) + WX_RE.findall(q)
        found += [m.group(0) for m in URL_RE.finditer(q) if m.group(2) and len(m.group(2)) > 1 and not _domain_ok(cfg, m.group(1))]
    new = [x for x in dict.fromkeys(found) if x not in hr["exact"]]
    for x in dict.fromkeys(found):
        typ = "phone" if PHONE_RE.fullmatch(x) else ("url" if URL_RE.search(x) else "wechat")
        try:
            assets.add({"type": typ, "value": x, "list": "block", "category": cfg["rules"][case["final_rule"]].get("scenario", ""),
                        "source": "staff_case", "evidence": f"案件 {case['no']}（{case['decided_by']} 确认）", "confidence": 0.85,
                        "approve": True, "expires_at": assets.days_from_now(cfg.get("asset_ttl_days", 180)),
                        "platform_id": pid}, "rules", "人工确认案件自动沉淀")
        except ValueError:
            pass
    if new and pid == "default":
        hr["exact"] += new
        save_cfg(cfg)
        audit(cid, "rules", "记入已确认诈骗/引流库", {"added": new})


def verify(case: dict, verdict: dict, format_errors: list[str] | None = None) -> dict:
    from .investigator_tools import Scope
    cfg = load_cfg()
    scope = Scope(case, cfg)
    issues = list(format_errors or [])
    notes, checked = [], []
    for ev in verdict.get("evidence", []):
        eid = cm._norm_id(ev["id"])
        within_scope = (scope.content_ok(cm.get_content(eid)) if ev["source"] == "content"
                        else scope.message_ok(cm.get_message(eid)) if ev["source"] == "message" else False)
        if not within_scope:
            issues.append(f"证据 {eid} 不在本案的可访问范围")
            checked.append({"id": eid, "source": ev["source"], "exists": False, "role": ev.get("role", "violation")})
            continue
        texts, author = _evidence_text(ev["source"], ev["id"])
        item = {"id": ev["id"], "source": ev["source"], "exists": bool(texts), "role": ev.get("role", "violation")}
        if not texts:
            issues.append(f"证据 {ev['id']} 在平台数据中不存在")
        else:
            q = _norm(ev["quote"])
            item["quote_match"] = len(q) >= 2 and any(q in _norm(t) for t in texts)
            item["author"] = author
            if not item["quote_match"]:
                issues.append(f"证据 {ev['id']} 的引文与平台原文对不上")
            if verdict["decision"] == "violation" and author != case["accused"]:
                if item["role"] == "context":
                    notes.append(f"证据 {ev['id']}（{author}）作为上下文引用")
                else:
                    issues.append(f"证据 {ev['id']} 的作者是 {author}，不是被举报人，不能作为违规内容")
        checked.append(item)

    res: dict = {"evidence": checked, "issues": issues, "notes": notes, "confidence": verdict["confidence"],
                 "decision": verdict["decision"]}
    if verdict["decision"] == "violation" and verdict.get("rule_id") in cfg["rules"]:
        if not any(c.get("quote_match") and c["role"] != "context" and c.get("author") == case["accused"] for c in checked):
            issues.append("没有任何可核实的平台证据（举报人截图只作参考，不能单独作为处罚依据）")
        else:
            pf = (case.get("prescreen") or {}).get("features") or {}
            n_ev = sum(1 for c in checked if c.get("quote_match") and c["role"] != "context" and c.get("author") == case["accused"])
            pd = penalty_decision(cfg, verdict["rule_id"], case["accused"], verdict.get("severity", "normal"), evidence_n=n_ev,
                                  harm=verdict.get("harm", "normal"), persistent=(pf.get("repeat_posts") or 0) >= 2)
            penalty, nth = pd["penalty"], pd["nth"]
            res.update(rule=verdict["rule_id"], penalty=penalty, nth_offense=nth, penalty_factors=pd["factors"])
            p = verdict.get("proposed_penalty")
            if p and p != penalty:
                notes.append(f"Agent 建议「{cfg['penalties'][p]['name']}」，按处罚矩阵（第 {nth} 次违规）应为"
                             f"「{cfg['penalties'][penalty]['name']}」，以矩阵为准")
    d = verdict["decision"]
    pre = case.get("prescreen") or {}
    f = pre.get("features") or {}
    if d == "violation":
        issues += _fact_guards(case, verdict, cfg)
    if verdict.get("conflicts"):
        issues.append("Agent 报告证据存在冲突：" + verdict["conflicts"])
    if verdict.get("caveats"):
        notes.append("Agent 备注：" + verdict["caveats"])
    inj = pre.get("injection_suspect")
    # 注入：只在可能影响结论时才强制人工（不违规/判断不了的结论可能是被注入带偏的）；
    # 判违规且证据核实通过时只记备注，避免注入样本把人工队列塞满
    # injection_force_human: always（默认）= 任何结论都转人工；affects_only = 只有不违规/判断不了才转人工。
    # 回放数据：注入样本里 Agent 判违规的 27 条中 7 条标签是不违规（Agent 把「注入」本身当成违规），所以默认 always。
    mode_inj = cfg.get("injection_force_human", "always")
    if inj and (d != "violation" or mode_inj == "always"):
        issues.append("被举报内容疑似包含针对审核系统的指令，研判结论可能被带偏：" + "、".join(inj[:3]))
    elif inj:
        notes.append("被举报内容疑似包含针对审核系统的指令（研判判违规且证据已核实，不影响结论）：" + "、".join(inj[:3]))

    # ---------- L5：十项复核清单（同时约束违规和不违规判定） ----------
    vio_ev = [c for c in checked if c["role"] != "context"]
    read_any = any(isinstance(t, dict) and t.get("tool") and not t.get("denied") for t in verdict.get("trace", []))
    risk = case.get("risk") or pre.get("risk") or {}
    enforced_high = [m for m in risk.get("matched_rules", []) if m.get("mode") == "enforce" and m.get("level") == "high"]
    rule_cfg = cfg["rules"].get(verdict.get("rule_id") or "", {})
    scen = case["scenario"] or verdict.get("scenario") or ""
    prior_same = []
    if d == "violation" and verdict.get("rule_id"):
        prior_same = [v for v in cm.violations(case["accused"]) if v["rule"] == verdict["rule_id"] and v.get("case_id")
                      and v["case_id"] != case["id"] and case["target_id"] in
                      ((get_case(v["case_id"]) or {}).get("actions") or {}).get("hidden", [])]
    hist_staff = None
    if f.get("content_hash"):
        hist_staff = db.one("""SELECT no, status FROM cases WHERE content_hash=? AND id!=? AND decided_by LIKE 'staff:%'
                               AND status IN ('executed','dismissed','upheld') AND platform_id=? ORDER BY id DESC LIMIT 1""",
                            (f["content_hash"], case["id"], case.get("platform_id") or "default"))
    ck = {
        "1_证据真实性": all(c["exists"] and c.get("quote_match") for c in checked) if checked else None,
        "2_证据归属": (all(c.get("author") == case["accused"] for c in vio_ev) if vio_ev else None) if d == "violation" else None,
        "3_内容版本": ("证据只出现在历史版本（被举报后改过）" if d == "violation" and f.get("content_version", 1) > 1 else True),
        "4_证据完整性": (bool([c for c in vio_ev if c.get("quote_match") and c.get("author") == case["accused"]]) if d == "violation"
                     else (read_any if d == "no_violation" else None)),
        "5_规则有效性": (bool(rule_cfg) and not rule_cfg.get("disabled")) if d == "violation" else None,
        "6_语义适用性": (rule_cfg.get("scenario") == scen if (d == "violation" and scen and rule_cfg) else None),
        "7_反向证据": None,
        "8_处罚合规": (res.get("penalty") is not None) if d == "violation" else None,
        "9_执行幂等": (not prior_same) if d == "violation" else None,
        "10_决策一致性": None,
    }
    if d == "violation":
        ck["7_反向证据"] = not _fact_guards(case, verdict, cfg)
        if ck["6_语义适用性"] is False:
            notes.append(f"研判引用的规则属于「{rule_cfg.get('scenario')}」场景，举报场景是「{scen}」：Agent 改判了场景，请留意")
        if ck["9_执行幂等"] is False:
            issues.append("该内容已因同一规则处罚过（处罚仍有效），不能重复处罚")
        if ck["3_内容版本"] is not True:
            notes.append("被举报内容有多个版本：证据按全部历史版本核对（防止改帖销毁证据）")
    if d == "no_violation":
        counter = []
        if enforced_high:
            counter.append("初筛命中高风险特征（" + "、".join(m["id"] for m in enforced_high[:3]) + "），不能自动驳回")
        if f.get("text_len", 99) <= cfg.get("short_content_max_chars", 6) and f.get("ctx_accused_len", 0) <= cfg.get("short_content_max_chars", 6):
            counter.append("被举报内容过短且没有上下文，不能据此认定不违规")
        if ck["4_证据完整性"] is False:
            counter.append("研判没有读取被举报内容原文就判不违规")
        ck["7_反向证据"] = not counter
        issues += counter
    if hist_staff:
        same_dir = (hist_staff["status"] in ("executed", "upheld")) == (d == "violation")
        ck["10_决策一致性"] = same_dir if d in ("violation", "no_violation") else None
        if d in ("violation", "no_violation") and not same_dir:
            issues.append(f"与同一内容的历史人工结论（案件 {hist_staff['no']}：{STATUS_CN.get(hist_staff['status'])}）不一致，需人工确认")
    elif verdict.get("conflicts"):
        ck["10_决策一致性"] = False
    else:
        ck["10_决策一致性"] = True
    res["checklist"] = ck
    # 每项复核的级别：block 不通过就不能自动执行/驳回；warn 记入备注并降级到人工抽检；info 只展示；n.a. 不适用
    detail = []
    for k, v in ck.items():
        lvl = CHECK_LEVEL.get(k, "warn")
        state = "n.a." if v is None else ("pass" if v is True else "fail")
        detail.append({"item": k, "result": v if not isinstance(v, str) else False, "level": lvl, "state": state,
                       "note": v if isinstance(v, str) else ""})
        if state == "fail" and lvl == "block" and not any(k in i for i in issues):
            issues.append(f"复核项「{k}」未通过（阻断级）")
        elif state == "fail" and lvl == "warn":
            notes.append(f"复核项「{k}」未通过（提醒级）")
    res["checklist_detail"] = detail
    res["block_failed"] = [d["item"] for d in detail if d["state"] == "fail" and d["level"] == "block"]
    res["passed"] = not issues
    return res


# 复核项级别（V0.4）。版本差异/语义适用性只提醒，其余影响结论的项阻断
CHECK_LEVEL = {"1_证据真实性": "block", "2_证据归属": "block", "3_内容版本": "info", "4_证据完整性": "block",
               "5_规则有效性": "block", "6_语义适用性": "warn", "7_反向证据": "block", "8_处罚合规": "block",
               "9_执行幂等": "block", "10_决策一致性": "block"}


def route(case: dict, verdict: dict, ver: dict) -> tuple[str, str]:
    """决定下一步：execute | dismiss | human。"""
    cfg = load_cfg()
    conf, d = ver["confidence"], verdict["decision"]
    if not ver["passed"]:
        return "human", "复核未通过：" + "；".join(ver["issues"])
    if d == "uncertain":
        return "human", "研判无法确定是否违规"
    if d == "no_violation":
        if conf >= cfg.get("dismiss_confidence_threshold", 0.9):
            return "dismiss", "研判明确判定不违规，置信度达标"
        return "human", f"研判倾向不违规，但置信度 {conf:.2f} 不足"
    p = ver["penalty"]
    if p in cfg.get("heavy_penalties", []):
        return "human", f"重处罚（{cfg['penalties'][p]['name']}）必须人工确认"
    if cfg["mode"] == "human_confirm_all":
        return "human", "当前模式：AI 研判的处罚全部需人工确认"
    scen = verdict.get("scenario") or case["scenario"]
    th = cfg.get("auto_enabled_scenes", {}).get(scen)
    if th is None:
        return "human", f"场景「{scen}」还没有经过样本评测开放自动执行"
    if conf < th:
        return "human", f"置信度 {conf:.2f} 低于该场景自动执行阈值 {th}"
    if p in cfg.get("light_penalties", []):
        return "execute", "轻度处罚，复核通过，场景已开放自动执行"
    return "human", f"处罚「{cfg['penalties'][p]['name']}」不在自动执行范围"


# ---------------- ④ 执行 / 撤回 / 重算 ----------------
def _ts(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def recompute_user(username: str, actor: str = "rules"):
    """按该用户所有有效（未撤销）处罚重新计算账号状态：封禁 > 禁言（取最晚到期）> 正常。"""
    cfg = load_cfg()
    before = cm.get_user(username)
    if not before:
        return
    status, until = "normal", ""
    for v in cm.violations(username):
        info = cfg["penalties"].get(v["penalty"], {})
        if v["penalty"] == "ban":
            status, until = "banned", ""
            break
        if info.get("mute_days"):
            end = (_ts(v["created_at"]) + dt.timedelta(days=info["mute_days"])).strftime("%Y-%m-%d %H:%M:%S")
            if end > db.now() and end > until:
                status, until = "muted", end
    db.x("UPDATE c_users SET status=?, mute_until=? WHERE username=?", (status, until, username))
    if (before["status"], before["mute_until"]) != (status, until):
        audit(0, actor, "重算账号状态", {"user": username, "before": [before["status"], before["mute_until"]],
                                          "after": [status, until]})


def _hidden_by_other_cases(content_id: str, except_case: int) -> bool:
    for r in db.q("""SELECT id, actions FROM cases WHERE id!=?
                     AND status IN ('executed','appealed','pending_review','investigating','received','screening','needs_evidence','executing')""",
                  (except_case,)):
        a = json.loads(r["actions"] or "{}")
        if content_id in a.get("hidden", []) or content_id in a.get("protect_hidden", []):
            return True
    return False


class ExecutionBlocked(Exception):
    """人工执行被执行前安全检查拦截（原因给操作者看）。"""


def execute(cid: int, rule_id: str, penalty: str, actor: str, note: str = "",
            from_status: tuple = ("pending_review", "investigating", "screening")) -> bool:
    from . import executions, review
    # Serialize the final safety check with configuration updates and other automatic actions.
    with _auto_lock, executions.case_lock(cid):
        case = get_case(cid)
        if not case:
            return False
        if actor.startswith("staff:"):
            # V2 No.012 / 第五部分：人工批准也不能跳过执行安全检查
            from . import penalty as pm
            chk = pm.staff_checks(case, rule_id, penalty)
            if not chk["allow"]:
                audit(cid, actor, "执行前安全检查未通过", chk)
                raise ExecutionBlocked("；".join(chk["reasons"]))
        else:
            verdict = case.get("verdict") or {}
            verification = case.get("verification") or {}
            result = review.gate(case, verdict, verification, "execute", penalty)
            if verdict.get("rule_id") != rule_id or not result["allow"]:
                if claim(cid, from_status, "pending_review"):
                    update_case(cid, route_reason="执行前统一复核未通过：" + "；".join(result["reasons"]))
                return False
        return _execute(cid, rule_id, penalty, actor, note, from_status)


def _execute(cid: int, rule_id: str, penalty: str, actor: str, note: str, from_status: tuple) -> bool:
    from . import executions as ex
    case = get_case(cid)
    idem_key = ex.key(case, rule_id, penalty)
    if db.one("SELECT 1 FROM executions WHERE idem_key=? AND status='done'", (idem_key,)):
        return False
    if db.one("SELECT 1 FROM executions WHERE case_id=? AND status IN ('started','compensating','compensation_pending')", (cid,)):
        return False
    if not claim(cid, from_status, "executing"):
        log.warning("case %s not executable (already handled?)", cid)
        return False
    case = get_case(cid)
    cfg = load_cfg()
    pinfo = cfg["penalties"][penalty]
    acc = case["accused"]
    actions = dict(case["actions"] or {})
    actions["hidden"] = []
    try:
        run = ex.Execution(cid, idem_key, "execute", actor)
        from . import penalty as pm
        db.x("UPDATE executions SET plan=? WHERE id=?",
             (json.dumps(pm.plan(case, rule_id, penalty, actor), ensure_ascii=False), run.id))  # V2 No.012：执行计划
    except ex.Duplicate as e:
        outstanding = db.one("SELECT 1 FROM executions WHERE case_id=? AND status IN ('started','compensating','compensation_pending')", (cid,))
        update_case(cid, status="executing" if outstanding else "pending_review", route_reason=f"重复执行被幂等键拦截：{e}")
        audit(cid, actor, "重复执行被拦截", {"reason": str(e)})
        return False
    try:
        if penalty != "warn":
            ids = set()
            if case["target_kind"] == "content":
                ids.add(case["target_id"])
            for ev in case["verification"].get("evidence", []):
                if ev.get("source") != "content" or not ev.get("quote_match") or ev.get("role") == "context":
                    continue
                c = cm.get_content(cm._norm_id(ev.get("id")))
                if c and c["author"] == acc:
                    ids.add(c["id"])
            for i in sorted(ids):
                was = bool(cm.get_content(i)["hidden"])
                run.step("hide", content_id=i, was_hidden=was)
                if not was:
                    cm.hide_content(i, f"违反{cfg['rules'][rule_id]['name']}（案件 {case['no']}）")
                actions["hidden"].append(i)
        run.step("violation", rule=rule_id, penalty=penalty)
        vid = cm.add_violation(acc, rule_id, penalty, note or case["reason"][:100], cid)
        actions["violation_id"] = vid
        actions["execution_id"] = run.id
        run.step("recompute", user=acc)
        recompute_user(acc, actor)
        with db.transaction():
            update_case(cid, status="executed", final_rule=rule_id, final_penalty=penalty, decided_by=actor, actions=actions)
            run.done()
    except Exception as e:  # noqa: BLE001
        log.exception("execute case %s failed, compensating", cid)
        run.fail(f"{type(e).__name__}: {e}")
        return False
    try:
        from . import penalty as pm
        pm.verify_result(run.id)  # V2 No.012：执行结果核验，不一致生成风险事件告警
    except Exception:  # noqa: BLE001
        log.exception("case %s execution verification failed", cid)
    try:
        _after_execution(case, cid, cfg, pinfo, rule_id, penalty, actor, actions, note)
    except Exception:
        log.exception("case %s executed, post-execution processing failed", cid)
    return True


def _after_execution(case, cid, cfg, pinfo, rule_id, penalty, actor, actions, note):
    audit(cid, actor, "执行处罚", {"rule": rule_id, "penalty": penalty, "actions": actions, "note": note})
    if actor.startswith("staff:"):
        learn_identifiers(cid)
    _learn(cid, actor)
    rname = cfg["rules"][rule_id]["name"]
    _notify_accused(case, f"你的账号因「{rname}」被处理：{pinfo['name']}（案件 {case['no']}）。"
                          "如有异议，可在 30 天内通过客服提交申诉。")
    if case["kind"] == "report" and case["reporter"]:
        d = cfg.get("credibility_delta", {})
        cm.adjust_credibility(case["reporter"], d.get("valid", 3), valid=True, case_id=case["id"])
        for m in db.q("SELECT id,reporter FROM cases WHERE parent_case=? AND status='merged'", (cid,)):
            cm.adjust_credibility(m["reporter"], d.get("valid", 3), valid=True, case_id=m.get("id"))
        _notify_reporter(get_case(cid), f"你举报的内容（案件 {case['no']}）经核实违反「{rname}」，已对被举报人做出处理。"
                                        "感谢你维护社区环境。", "resolved", f"举报成立，已按「{rname}」处理")
def _is_high_risk(case: dict, cfg: dict) -> bool:
    risk = case.get("risk") or (case.get("prescreen") or {}).get("risk") or {}
    return (case.get("scenario") in cfg.get("high_risk_scenarios", []) or risk.get("risk_level") == "高"
            or bool(((case.get("actions") or {}).get("protect") or {}).get("high_risk")))


def _release_protection(case: dict, *, human_confirmed: bool = False) -> bool:
    if (case.get("actions") or {}).get("protect_hidden") and _is_high_risk(case, load_cfg()) and not human_confirmed:
        return False
    for i in (case.get("actions") or {}).get("protect_hidden", []):
        if not _hidden_by_other_cases(i, case["id"]):
            cm.unhide_content(i)
    return True


def dismiss(cid: int, actor: str, reason: str, malicious: bool = False,
            from_status: tuple = ("pending_review", "investigating", "screening"), follow_up: list | None = None) -> bool:
    """follow_up：结案后的后续建议（watch_accused / warn_reporter）。None 表示照研判结论里的建议办。"""
    from . import review
    with _auto_lock:
        case = get_case(cid)
        if not case:
            return False
        if not actor.startswith("staff:"):
            verdict = case.get("verdict") or {}
            verification = case.get("verification") or {}
            gate = review.gate(case, verdict, verification, "dismiss")
            if not gate["allow"]:
                if claim(cid, from_status, "pending_review"):
                    update_case(cid, route_reason="驳回前统一复核未通过：" + "；".join(gate["reasons"]))
                return False
        if not claim(cid, from_status, "dismissed"):
            return False
    case = get_case(cid)
    cfg = load_cfg()
    _release_protection(case, human_confirmed=actor.startswith("staff:"))
    update_case(cid, decided_by=actor, route_reason=reason)
    audit(cid, actor, "不予处罚", {"reason": reason, "malicious": malicious})
    _learn(cid, actor)
    if case["reporter"]:
        d = cfg.get("credibility_delta", {})
        cm.adjust_credibility(case["reporter"], d.get("malicious" if malicious else "dismissed", -3), valid=False, case_id=case["id"])
    _notify_reporter(case, f"你的举报（案件 {case['no']}）经核实未发现违规：{reason}。如有新的证据，可以在工单里补充说明。",
                     "rejected", f"未发现违规：{reason}")
    if not malicious:
        try:  # V2.3.1：证据不足结案 → 持续监测被举报人；熟人借钱类 → 给举报人风险提示
            from . import watch
            fu = follow_up if follow_up is not None else (case.get("verdict") or {}).get("follow_up")
            watch.apply_follow_up(get_case(cid), fu, actor)
        except Exception:  # noqa: BLE001
            log.exception("follow-up failed for case %s", cid)
    return True


def revoke(cid: int, actor: str, reason: str) -> bool:
    with _auto_lock, db.transaction():
        return _revoke(cid, actor, reason)


def _revoke(cid: int, actor: str, reason: str) -> bool:
    if not claim(cid, ("executed", "appealed"), "revoked"):
        raise ValueError("只有已执行的处罚可以撤回（或已经撤回过）")
    case = get_case(cid)
    cm.revoke_violations(cid)
    from . import vectors
    vectors.invalidate_case(cid)
    restored = []
    for i in (case["actions"] or {}).get("hidden", []):
        if _hidden_by_other_cases(i, cid):
            continue  # 这条内容还被其他有效案件处罚着，不恢复
        cm.unhide_content(i)
        restored.append(i)
    recompute_user(case["accused"], actor)
    audit(cid, actor, "撤回处罚", {"reason": reason, "restored_contents": restored,
                                  "user_after": cm.get_user(case["accused"])})
    _notify_accused(case, f"你在案件 {case['no']} 中受到的处罚已撤销，违规记录已清除。原因：{reason}")
    return True


APPEAL_OUTCOMES = {"uphold": "维持原判", "partial": "部分撤销", "revoke": "全部撤销", "need_evidence": "要求补充证据"}


def resolve_appeal(appeal_id: int, actor: str, accept: bool, reason: str, outcome: str | None = None, penalty: str = ""):
    with _auto_lock, db.transaction():
        _resolve_appeal(appeal_id, actor, accept, reason, outcome, penalty)


def _resolve_appeal(appeal_id: int, actor: str, accept: bool, reason: str, outcome: str | None = None, penalty: str = ""):
    """V2 No.013：申诉独立复核。原定案人（含双人复核投过票的人）不能复核自己的原决定。
    结论：uphold 维持原判 / partial 部分撤销（撤销原处罚后按更轻档位重新执行）/ revoke 全部撤销 / need_evidence 要求补充证据。"""
    from . import reviewops
    outcome = outcome or ("revoke" if accept else "uphold")
    if outcome not in APPEAL_OUTCOMES:
        raise ValueError("申诉结论只能是：" + "/".join(APPEAL_OUTCOMES))
    ap = get_case(appeal_id)
    if not ap or ap["kind"] != "appeal":
        raise ValueError("不是申诉")
    orig = get_case(ap["parent_case"])
    if actor in reviewops.deciders(orig["id"]):
        raise PermissionError("申诉独立性：原定案人员不能复核自己的原决定，请交给其他人")
    cfg = load_cfg()
    if outcome == "partial":
        if penalty not in cfg["penalties"] or not orig["final_penalty"] in cfg["penalties"] or                 cfg["penalties"][penalty].get("rank", 0) >= cfg["penalties"][orig["final_penalty"]].get("rank", 0):
            raise ValueError("部分撤销需要选择比原处罚更轻的处罚档位")
    if outcome == "need_evidence":
        if not claim(appeal_id, ("pending_review",), "needs_evidence"):
            raise ValueError("该申诉已处理或已在等待补充证据")
        update_case(appeal_id, route_reason=f"要求补充证据：{reason}")
        _notify_reporter(ap, f"你的申诉（{ap['no']}）需要补充证据：{reason}。请在工单里补充后等待复核。", "processing", "")
        audit(appeal_id, actor, "申诉要求补证", {"reason": reason})
        return
    if not claim(appeal_id, ("pending_review", "needs_evidence"), "executing"):
        raise ValueError("该申诉已处理")
    comp = {}
    if outcome in ("revoke", "partial"):
        revoke(orig["id"], actor, f"申诉{APPEAL_OUTCOMES[outcome]}：{reason}")
        assets.appeal_feedback(orig["id"], actor)  # V2 No.006：申诉反馈到风险资产
        comp = {"restored": (orig.get("actions") or {}).get("hidden", []), "violation_revoked": (orig.get("actions") or {}).get("violation_id")}
        if outcome == "partial":
            if not execute(orig["id"], orig["final_rule"], penalty, actor, f"申诉部分撤销后改为更轻处罚：{reason}", from_status=("revoked",)):
                raise ValueError("改为更轻处罚时执行失败，已全部回滚")
            update_case(orig["id"], final_penalty=penalty)
            comp["new_penalty"] = penalty
        status = "revoked" if outcome == "revoke" else "partial"
        update_case(appeal_id, status=status, decided_by=actor, route_reason=reason)
        msg = "原处罚已撤销" if outcome == "revoke" else f"原处罚已改为{cfg['penalties'][penalty]['name']}"
        _notify_reporter(ap, f"你的申诉（{ap['no']}）已通过，{msg}。", "resolved", f"申诉成立：{reason}")
        reviewops.candidate("appeal", appeal_id, orig["id"], "rule", f"申诉{APPEAL_OUTCOMES[outcome]}：{reason}", actor)
    else:
        claim(orig["id"], ("appealed",), "executed")
        update_case(appeal_id, status="upheld", decided_by=actor, route_reason=reason)
        _notify_reporter(ap, f"你的申诉（{ap['no']}）经复核未通过，维持原处罚。理由：{reason}", "rejected", f"维持原处罚：{reason}")
    audit(appeal_id, actor, "申诉结论", {"accept": outcome in ("revoke", "partial"), "outcome": outcome, "reason": reason,
                                         "compensation": comp})
    _learn(appeal_id, actor)
    audit(orig["id"], actor, "申诉结论", {"appeal": ap["no"], "accept": outcome in ("revoke", "partial"), "outcome": outcome,
                                          "reason": reason})


# ---------------- 主流程 ----------------
def process(cid: int):
    from . import investigator  # 避免循环引用

    if not claim(cid, ("received",), "screening"):
        return  # 已在处理或已处理
    case = get_case(cid)
    cfg = load_cfg()
    try:
        pre = prescreen(case)
        try:  # V2.3.1：被举报人在监测期 → 提级、写明关联案件；研判判不违规也不自动驳回
            from . import watch
            watched = bool(watch.on_new_case(get_case(cid)))
        except Exception:  # noqa: BLE001
            log.exception("watch check failed for case %s", cid)
            watched = False
        ext = _external_signal(cid, case, pre)
        # V1.1：融合决策接入主流程。decide() 给出唯一的执行路径 enforced_path：
        # fusion.shadow_signals=true（默认）时它等于规则层路径，模型/检索只记影子；关闭影子后 M09–M11 才可能改变路径。
        rec = _route_signals(cid, pre)
        try:  # V2 No.010：trigger=report 的生产工作流以影子方式运行，只记录
            from . import workflow
            workflow.on_report(get_case(cid))
        except Exception:  # noqa: BLE001
            log.exception("workflow trigger failed for case %s", cid)
        if ext and ext.get("mode") == "active" and pre["next"] == "investigate" and _apply_external(cid, pre, ext):
            return
        path = (rec or {}).get("enforced_path")
        if path in ("joint", "vector_assist", "ml_assist") and pre["next"] == "investigate":
            if _apply_fusion_path(cid, pre, rec):
                return
        nxt = pre["next"]
        if nxt == "reject":
            update_case(cid, status="dismissed", decided_by="rules", route_reason=pre["reason"])
            _notify_reporter(case, f"举报未能受理：{pre['reason']}", "rejected", pre["reason"])
            return
        if nxt == "customer_service":
            update_case(cid, status="dismissed", decided_by="rules", route_reason=pre["reason"])
            audit(cid, "rules", "转客服", {"reason": pre["reason"]})
            _notify_reporter(case, pre["reason"], "rejected", "本人内容，转客服处理")
            return
        if nxt == "merged":
            update_case(cid, status="merged", decided_by="rules", route_reason=pre["reason"])
            _notify_reporter(case, pre["reason"] + "，处理结果会通知你。", "processing")
            return
        if nxt == "reused_executed":
            update_case(cid, status="merged", decided_by="rules", route_reason=pre["reason"])
            audit(cid, "rules", "复用历史处罚结论（不重复处罚）", {"case": pre.get("into")})
            _notify_reporter(case, pre["reason"] + "。感谢你的举报。", "resolved", pre["reason"])
            return
        if nxt == "reused_dismissed":
            previous = case_by_no(pre.get("into", ""))
            current = get_case(cid)
            historical = bool(previous and previous["status"] == "dismissed"
                              and previous.get("content_hash") == current.get("content_hash"))
            # Prescreen already checks content version, policy version, and new evidence.
            update_case(cid, verification={"passed": historical, "block_failed": []})
            dismiss(cid, "rules", pre["reason"], from_status=("screening",))
            return
        if nxt == "needs_evidence":
            hours = cfg.get("evidence_deadline_hours", 72)
            deadline = (dt.datetime.now() + dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            acts = dict(get_case(cid)["actions"] or {})
            acts["evidence_deadline"] = deadline
            update_case(cid, status="needs_evidence", route_reason=pre["reason"], actions=acts)
            audit(cid, "rules", "进入补证流程", {"reason": pre["reason"], "deadline": deadline})
            _notify_reporter(case, f"你的举报（案件 {case['no']}）已受理，但目前信息不足以判断：{pre['reason']}。"
                                   f"请在 {hours} 小时内补充；逾期未补充会按证据不足结案，之后有新证据仍可重新举报。", "processing")
            return
        if nxt == "human":
            update_case(cid, status="pending_review", route_reason=pre["reason"])
            audit(cid, "rules", "转人工", {"reason": pre["reason"]})
            _notify_reporter(case, f"你的举报（案件 {case['no']}）已受理，正在等待人工审核，结果会第一时间通知你。", "processing")
            return
        if nxt == "certain_execute":
            h = pre["hit"]
            penalty, nth = matrix_penalty(cfg, h["rule"], case["accused"], "normal")
            if h.get("penalty") and h["penalty"] != penalty and penalty in cfg.get("light_penalties", []):
                penalty = h["penalty"] if cfg["light_penalties"].index(h["penalty"]) < cfg["light_penalties"].index(penalty) else penalty
            verdict = {"decision": "violation", "rule_id": h["rule"], "confidence": 1.0, "source": "hard_rule",
                       # 组合规则的 match 是特征描述，不是原文：证据引用当前版本原文（复核会核对引文与平台原文）
                       "evidence": [{"source": "content" if case["target_kind"] == "content" else "message", "id": case["target_id"],
                                     "quote": h["match"] if h["id"].startswith("HR-") else (_content_texts(case) or [""])[-1][:300]}],
                       "reasoning": f"命中确定性规则 {h['id']}「{h['name']}」：{h['match']}"}
            update_case(cid, verdict=verdict, scenario=cfg["rules"][h["rule"]]["scenario"],
                        final_rule=h["rule"], final_penalty=penalty)
            # 规则触发的自动处罚也必须经过统一复核（证据存在、归属、幂等、反向证据、决策一致性……）
            ver = verify(get_case(cid), verdict)
            update_case(cid, verification=ver)
            audit(cid, "rules", "复核（确定性规则）", ver)
            from . import review as rv
            gate = rv.gate(get_case(cid), verdict, ver, "execute", penalty)
            if not gate["allow"]:
                update_case(cid, status="pending_review", route_reason="确定性规则命中，但统一复核未通过：" + "；".join(gate["reasons"]))
                audit(cid, "rules", "转人工", {"reason": gate["reasons"]})
                _notify_reporter(case, f"你的举报（案件 {case['no']}）已初步核实，正在人工复核。", "processing")
                return
            if penalty in cfg.get("light_penalties", []):
                execute(cid, h["rule"], penalty, "rules", f"命中确定性规则 {h['id']}", from_status=("screening",))
            else:
                update_case(cid, status="pending_review",
                            route_reason=f"命中确定性规则，但第 {nth} 次违规应处「{cfg['penalties'][penalty]['name']}」，需人工确认")
                audit(cid, "rules", "转人工", {"reason": "确定性规则命中但处罚较重"})
                _notify_reporter(case, f"你的举报（案件 {case['no']}）已初步核实，正在人工复核。", "processing")
            return

        # ② 研判。V2 No.009：按初筛分级（T1/T2/T3）调度 —— 调用哪一层登记的大模型，或不调用大模型直接转人工。
        # 不调用大模型时一律转人工，不会因此自动处理；没有生产版调度策略时全部调用（与原行为一致）。
        from . import llmgov
        disp = llmgov.dispatch(pre.get("triage"), case["no"])
        pre["dispatch"] = disp
        update_case(cid, prescreen=pre)
        if disp["action"] == "human":
            why = f"按大模型分级调度 T{disp['tier']} 不调用大模型，转人工"
            update_case(cid, status="pending_review", route_reason=why)
            audit(cid, "rules", "转人工", {"reason": why, "dispatch": disp})
            _notify_reporter(case, f"你的举报（案件 {case['no']}）已受理，正在等待人工审核，结果会第一时间通知你。", "processing")
            return
        update_case(cid, status="investigating")
        _notify_reporter(case, f"你的举报已受理（案件 {case['no']}），正在核查证据。", "processing")
        m = disp.get("model")
        # 没有登记过该层模型（内置默认）时按原方式调用；登记了才传入该层的模型名与步数上限
        from . import agent_b
        raw, by = None, "A"
        if agent_b.primary() == "b":  # V2.4：B 决定案件去向；B 出错退回 A（A 保留不删）
            try:
                raw, by = agent_b.decide(get_case(cid)), "B"
            except Exception as e:  # noqa: BLE001
                log.exception("agent B failed for case %s, falling back to A", cid)
                audit(cid, "agent", "B 调查失败，改由 A 研判", {"error": f"{type(e).__name__}: {e}"[:300]})
        if raw is None:
            raw = investigator.investigate(get_case(cid), m) if m and m.get("version") else investigator.investigate(get_case(cid))
        verdict, errs = validate_verdict(raw, cfg)
        verdict["agent"] = by
        update_case(cid, verdict=verdict, scenario=verdict.get("scenario") or case["scenario"])
        audit(cid, "agent", "研判意见" if by == "A" else "研判意见（B 调查）", {**verdict, "format_errors": errs})
        if by == "A":
            try:  # 替换 A 的第一步：B 调查 Agent 影子运行（AGENT_B_SHADOW=1 才跑，只记录对比，不影响去向）
                agent_b.maybe_shadow(get_case(cid), verdict)
            except Exception:  # noqa: BLE001
                log.exception("agent B shadow failed to start for case %s", cid)

        # ③ 复核
        case = get_case(cid)
        ver = verify(case, verdict, errs)
        update_case(cid, verification=ver, final_rule=ver.get("rule", ""), final_penalty=ver.get("penalty", ""))
        audit(cid, "rules", "复核", ver)

        # ④ 分流
        action, why = route(case, verdict, ver)
        if action == "dismiss" and watched:
            action, why = "human", "被举报人在监测期（此前有证据不足的案件），不自动驳回，转人工"
        if action in ("execute", "dismiss"):
            from . import review as rv
            gate = rv.gate(case, verdict, ver, action, ver.get("penalty"))
            if not gate["allow"]:
                action, why = "human", "统一复核未通过：" + "；".join(gate["reasons"])
        update_case(cid, route_reason=why)
        audit(cid, "rules", "分流", {"action": action, "reason": why})
        try:  # V2 No.011：证据等级、适用原则、场景矩阵、冲突与最终路径留痕（只记录，不改变去向）
            from . import evidence
            evidence.record(cid, "route", evidence.assess(get_case(cid), verdict, ver), action, why)
        except Exception:  # noqa: BLE001
            log.exception("decision record failed for case %s", cid)
        if action == "execute":
            execute(cid, ver["rule"], ver["penalty"], "rules", "研判+复核通过，自动执行", from_status=("investigating",))
        elif action == "dismiss":
            dismiss(cid, "rules", verdict.get("summary") or "未发现违规", from_status=("investigating",))
        else:
            update_case(cid, status="pending_review")
            _notify_reporter(get_case(cid), f"你的举报（案件 {case['no']}）已完成初步核查，正在等待人工复核，结果会第一时间通知你。",
                             "processing")
    except Exception as e:
        log.exception("case %s failed", cid)
        update_case(cid, status="pending_review", route_reason=f"自动处理出错，转人工：{e}")
        audit(cid, "system", "出错转人工", {"error": str(e)})


def _route_signals(cid: int, pre: dict):
    """V0.7：算模型/检索信号（影子），按决策矩阵记录分流日志。任何异常都不影响主流程。"""
    try:
        from . import decision, ml, vectors
        case = get_case(cid)
        f = pre.get("features") or {}
        text = "\n".join(_content_texts(case)) if case["accused"] else ""
        ml_sig = ml.infer(cid, f, text) if text else {}
        vec_sig = vectors.signals(text, case["scenario"] or "", exclude_case=cid, platform=case.get("platform_id") or "default") if text else {}
        rec = decision.decide(case, f, pre, ml_sig, vec_sig)
        pre["routing"] = {k: rec[k] for k in ("enforced_path", "shadow_path", "matrix_row", "reason")}
        update_case(cid, prescreen=pre)
        return rec
    except Exception:  # noqa: BLE001
        log.exception("routing signals failed for case %s", cid)
        return None  # 信号失败：按规则层路径继续，不影响主流程


def _external_signal(cid: int, case: dict, pre: dict):
    """V2.2.1：初筛后问一次业务平台已有的规则引擎（只在本系统初筛判为「需要研判」时问）。
    结论写进 prescreen.external 并留痕；失败或没配置返回 None，按本系统流程继续。"""
    if pre.get("next") != "investigate":
        return None
    try:
        from . import lookup
        ext = lookup.external_check(case)
    except Exception:  # noqa: BLE001
        log.exception("external rules engine failed for case %s", cid)
        return None
    if not ext:
        return None
    pre["external"] = ext
    update_case(cid, prescreen=pre)
    audit(cid, "rules", "平台规则引擎结论" + ("（影子，只记录）" if ext["mode"] == "shadow" else ""),
          {k: ext[k] for k in ("source", "decision", "top_label", "score", "rule", "verdict", "mode")})
    return ext


def _apply_external(cid: int, pre: dict, ext: dict) -> bool:
    """平台规则引擎（转正后）给出确定结论时走快速通道。返回 True = 已处理完；False = 交给大模型研判。
    - 确定违规：直接转人工确认（省一次大模型），预填规则和建议处罚；不自动处罚
    - 确定正常：作为驳回候选，必须过十项复核 + 统一闸门 + 驳回置信度线；被拦则交给大模型"""
    case = get_case(cid)
    cfg = load_cfg()
    why = f"平台规则引擎（{ext['source']}）判定：{ext['top_label'] or ext['decision']}，分数 {ext['score']}"
    if ext["verdict"] == "certain_violation" and ext["rule"] in cfg.get("rules", {}):
        penalty, _ = matrix_penalty(cfg, ext["rule"], case["accused"], "normal")
        verdict = {"decision": "violation", "rule_id": ext["rule"], "confidence": ext["score"], "source": "external_rules",
                   "evidence": [], "summary": why, "reasoning": why + "；平台引擎结论需人工确认后才会处罚"}
        update_case(cid, status="pending_review", verdict=verdict, scenario=cfg["rules"][ext["rule"]].get("scenario") or case["scenario"],
                    final_rule=ext["rule"], final_penalty=penalty, route_reason=why + "，转人工确认")
        audit(cid, "rules", "平台规则引擎确定违规，转人工确认", {"rule": ext["rule"], "penalty": penalty})
        _notify_reporter(case, f"你的举报（案件 {case['no']}）已初步核实，正在人工复核。", "processing")
        return True
    if ext["verdict"] != "certain_normal":
        return False
    verdict = {"decision": "no_violation", "confidence": round(1 - ext["score"], 4), "source": "external_rules",
               "evidence": [], "summary": "经核查未发现违规",
               "reasoning": why,
               # 平台引擎读过被举报内容原文，记为已读取
               "trace": [{"tool": "external_rules", "target": case["target_id"], "read": "content"}]}
    ver = verify(case, verdict)
    from . import review as rv
    g = rv.gate(get_case(cid), verdict, ver, "dismiss")
    audit(cid, "rules", "平台规则引擎驳回候选复核", {"gate": g, "confidence": ver.get("confidence")})
    if not g["allow"] or ver["confidence"] < cfg.get("dismiss_confidence_threshold", 0.9):
        return False
    update_case(cid, verdict=verdict, verification=ver)
    dismiss(cid, "rules", verdict["summary"], from_status=("screening",))
    return True


def _apply_fusion_path(cid: int, pre: dict, rec: dict) -> bool:
    """执行融合矩阵给出的路径（只有关闭影子后才会走到这里）。返回 True = 已处理完；False = 回到 LLM 研判。
    - joint：规则词库 + 模型 + 相似违规三方一致 → 直接转人工确认（省一次 LLM），不自动处罚
    - vector_assist / ml_assist：辅助驳回候选 → 必须过十项复核 + 统一闸门（高风险/保护/注入都会拦）；被拦则回到 LLM 研判"""
    path = rec["enforced_path"]
    case = get_case(cid)
    if path == "joint":
        update_case(cid, status="pending_review", route_reason=f"融合决策 {rec['matrix_row']}：{rec['reason']}")
        audit(cid, "rules", "融合决策转人工", {"path": path, "row": rec["matrix_row"], "signals": rec.get("signals")})
        _notify_reporter(case, f"你的举报（案件 {case['no']}）已初步核实，正在人工复核。", "processing")
        return True
    any_score = ((rec.get("model") or {}).get("effective_scores") or {}).get("any")
    verdict = {"decision": "no_violation", "confidence": round(1 - any_score, 4) if isinstance(any_score, (int, float)) else 0.0,
               "source": "fusion", "evidence": [], "summary": f"融合决策 {rec['matrix_row']}：{rec['reason']}",
               # 内容模型和检索都读过被举报内容原文（_route_signals 用 _content_texts 取的当前版本），记为已读取
               "trace": [{"tool": "fusion_signals", "target": case["target_id"], "read": "content"}]}
    ver = verify(case, verdict)
    from . import review as rv
    g = rv.gate(get_case(cid), verdict, ver, "dismiss")
    audit(cid, "rules", "融合辅助驳回复核", {"path": path, "row": rec["matrix_row"], "gate": g})
    if not g["allow"] or ver["confidence"] < load_cfg().get("dismiss_confidence_threshold", 0.9):
        return False
    update_case(cid, verdict=verdict, verification=ver)
    dismiss(cid, "rules", verdict["summary"], from_status=("screening",))
    return True


def _learn(cid: int, actor: str):
    """人工定案后：沉淀到向量知识库（违规/正常/疑难/申诉）。失败不影响定案。"""
    if not actor.startswith("staff:"):
        return
    try:
        from . import vectors
        vectors.ingest_case(cid, actor)
    except Exception:  # noqa: BLE001
        log.exception("ingest case %s failed", cid)


# ---------------- 定时清理：补证到期、临时保护到期/超时 ----------------
def sweep(now: str | None = None) -> dict:
    """补证逾期 → 证据不足结案；临时保护超过复核时限 → 提到最高优先级；保护到期仍未定案 → 高危场景延长一次并提醒，其他解除隐藏。"""
    now = now or db.now()
    cfg = load_cfg()
    out = {"closed_insufficient": [], "escalated": [], "released": [], "extended": [], "assets_expired": assets.expire(now)}
    from . import executions
    out["recovered"] = executions.recover()
    for c in db.q("SELECT id FROM cases WHERE status='needs_evidence'"):
        case = get_case(c["id"])
        dl = (case["actions"] or {}).get("evidence_deadline", "")
        if dl and dl < now and (case["actions"] or {}).get("protect_hidden") and _is_high_risk(case, cfg):
            if claim(case["id"], ("needs_evidence",), "pending_review"):
                update_case(case["id"], priority=0, route_reason="高危临时保护仍有效，补证逾期转人工")
                audit(case["id"], "rules", "保护期内补证到期转人工", {"deadline": dl})
                out["escalated"].append(case["no"])
            continue
        if dl and dl < now and claim(case["id"], ("needs_evidence",), "closed_insufficient"):
            _release_protection(case)
            update_case(case["id"], decided_by="rules", route_reason="补证期限已过，证据不足结案（不是不违规结论，有新证据可重新举报）")
            audit(case["id"], "rules", "证据不足结案", {"deadline": dl})
            _notify_reporter(case, f"你的举报（案件 {case['no']}）在补证期限内没有收到补充材料，已按证据不足结案。"
                                   "这不代表对方没有违规；有新的证据可以重新举报。", "rejected", "证据不足结案")
            out["closed_insufficient"].append(case["no"])
    for c in db.q("SELECT id FROM cases WHERE status IN ('pending_review','investigating','received','needs_evidence')"):
        case = get_case(c["id"])
        acts = dict(case["actions"] or {})
        p = acts.get("protect")
        if not p or not acts.get("protect_hidden"):
            continue
        if p.get("review_by") and p["review_by"] < now and not p.get("escalated"):
            p["escalated"] = now
            update_case(case["id"], priority=0, actions=acts)
            audit(case["id"], "rules", "临时保护超过复核时限，提到最高优先级", {"review_by": p["review_by"]})
            out["escalated"].append(case["no"])
        if p.get("until") and p["until"] < now:
            high = _is_high_risk(case, cfg)
            if high:
                # 高危内容不因超时自动恢复展示：持续保护并升级，只能由人工定案解除
                p["extended"] = now
                p["extend_count"] = p.get("extend_count", 0) + 1
                p["until"] = (_ts(now) + dt.timedelta(hours=cfg.get("protect_hours", 48))).strftime("%Y-%m-%d %H:%M:%S")
                update_case(case["id"], priority=0, actions=acts)
                audit(case["id"], "rules", "高危案件临时保护到期未定案：继续保护并升级（不自动恢复展示）",
                      {"until": p["until"], "extend_count": p["extend_count"]})
                out["extended"].append(case["no"])
            elif _release_protection(case):
                p["released"] = now
                acts["protect_hidden"] = []
                update_case(case["id"], actions=acts)
                audit(case["id"], "rules", "临时保护到期，解除隐藏（案件仍待审核）", {"until": p["until"]})
                out["released"].append(case["no"])
    return out


# ---------------- 处理队列：高危优先，低信用排后 ----------------
_queue: queue.PriorityQueue = queue.PriorityQueue()
_seq = itertools.count()
_worker_started = False
_worker_lock = threading.Lock()


def _worker():
    last = 0.0
    while True:
        try:
            _, _, cid = _queue.get(timeout=60)
        except queue.Empty:
            cid = None
        if time.time() - last > 60:
            last = time.time()
            try:
                sweep()
            except Exception:
                log.exception("sweep")
        if cid is None:
            continue
        try:
            process(cid)
        except Exception:
            log.exception("worker")


def process_async(cid: int):
    global _worker_started
    c = db.one("SELECT priority FROM cases WHERE id=?", (cid,))
    _queue.put(((c or {}).get("priority", 1), next(_seq), cid))
    with _worker_lock:
        if not _worker_started:
            threading.Thread(target=_worker, daemon=True).start()
            _worker_started = True


def requeue_pending():
    """服务重启后，把还没处理的案件重新排队。"""
    for r in db.q("SELECT id FROM cases WHERE status='received'"):
        process_async(r["id"])
    from . import executions
    executions.recover()
    for r in db.q("SELECT id FROM cases WHERE status IN ('screening','investigating')"):
        update_case(r["id"], status="pending_review", route_reason="服务重启时处理中断，转人工")
        audit(r["id"], "system", "处理中断转人工")
