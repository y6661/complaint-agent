"""规则引擎：举报案件的确定性部分。

流程：受理 → ① 初筛（规则）→ ② 研判（Agent，见 investigator.py）→ ③ 复核（规则）→ ④ 执行（规则）/ 转人工
- 规则做确定的事：去重、排队优先级、快照、分层硬规则、注入检测、证据核对、处罚矩阵、分流、执行与撤回。
- Agent 只给研判意见（违规 / 不违规 / 判断不了），不直接改任何社区数据。执行权只在本模块。
- 每一步写审计日志（audit 表）；处罚可撤回，撤回后按所有有效处罚重算用户状态。
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import logging
import queue
import re
import shutil
import threading

from . import community as cm
from . import config, db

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
db.add_columns("cases", {"priority": "INTEGER DEFAULT 1"})

STATUS_CN = {
    "received": "已受理", "screening": "初筛中", "investigating": "研判中", "pending_review": "待人工审核",
    "executing": "执行中", "executed": "已处罚", "dismissed": "未发现违规", "merged": "已合并", "revoked": "已撤销处罚",
    "appealed": "申诉中", "upheld": "申诉未通过", "error": "处理出错",
}
DECISIONS = ("violation", "no_violation", "uncertain")

# ---------------- 配置 ----------------
RULES_FILE = config.DATA_DIR / "rules.json"
DEFAULT_FILE = config.SERVER_DIR / "rules.default.json"
_cfg_lock = threading.Lock()


def load_cfg() -> dict:
    default = json.loads(DEFAULT_FILE.read_text(encoding="utf-8"))
    if RULES_FILE.exists():
        cfg = json.loads(RULES_FILE.read_text(encoding="utf-8"))
        if cfg.get("version", 1) >= default["version"]:
            return cfg
        # 旧版本配置：备份后换成新模板
        shutil.copy(RULES_FILE, RULES_FILE.with_suffix(f".v{cfg.get('version', 1)}.bak.json"))
    RULES_FILE.write_text(json.dumps(default, ensure_ascii=False, indent=2), encoding="utf-8")
    return default


def save_cfg(cfg: dict):
    for need in ("version", "mode", "rules", "penalties", "hard_rules", "auto_enabled_scenes"):
        if need not in cfg:
            raise ValueError(f"缺少 {need}")
    if cfg["mode"] not in ("human_confirm_all", "auto_light"):
        raise ValueError("mode 只能是 human_confirm_all 或 auto_light")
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
    with _cfg_lock:
        RULES_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------- 案件存取 ----------------
def audit(case_id: int, actor: str, action: str, detail=None):
    db.x("INSERT INTO audit(case_id,actor,action,detail,created_at) VALUES(?,?,?,?,?)",
         (case_id, actor, action, json.dumps(detail or {}, ensure_ascii=False), db.now()))


JSON_FIELDS = ("snapshot", "prescreen", "verdict", "verification", "actions", "attachments")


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
                scenario_hint: str = "", attachments: list | None = None) -> dict:
    """target：帖子/评论 ID（P1003、C2001）、私信 ID（M3001）或用户名/昵称。"""
    cfg = load_cfg()
    target = (target or "").strip()
    kind, tid, accused = "user", "", ""
    m = re.search(r"\b([PCM]\d{3,})\b", target.upper())
    if m:
        tid = m.group(1)
        if tid.startswith("M"):
            msg = cm.get_message(tid)
            kind, accused = "message", (msg or {}).get("sender", "")
        else:
            c = cm.get_content(tid)
            kind, accused = "content", (c or {}).get("author", "")
    else:
        u = cm.find_user(target)
        accused = u["username"] if u else ""
        tid = accused
    no = dt.datetime.now().strftime("AJ%y%m%d") + f"{db.one('SELECT COUNT(*) n FROM cases')['n'] + 1:04d}"
    pr = _priority(cfg, reporter, scenario_hint, reason)
    cid = db.x("""INSERT INTO cases(no,kind,ticket_id,reporter,reporter_uid,target_kind,target_id,accused,scenario,reason,
                  attachments,priority,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (no, "report", ticket_id, reporter, reporter_uid, kind, tid, accused, scenario_hint, (reason or "")[:2000],
                json.dumps((attachments or [])[:10], ensure_ascii=False), pr, db.now(), db.now()))
    audit(cid, "system", "受理举报", {"reporter": reporter, "target": target, "reason": reason, "priority": pr})
    return get_case(cid)


def create_appeal(original: dict, appellant_uid: str | None, reason: str, ticket_id: int | None) -> dict:
    if not claim(original["id"], ("executed",), "appealed"):
        raise ValueError("该处罚不在可申诉状态")
    no = dt.datetime.now().strftime("SS%y%m%d") + f"{db.one('SELECT COUNT(*) n FROM cases')['n'] + 1:04d}"
    cid = db.x("""INSERT INTO cases(no,kind,ticket_id,reporter,reporter_uid,target_kind,target_id,accused,scenario,reason,
                  status,parent_case,route_reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (no, "appeal", ticket_id, original["accused"], appellant_uid, original["target_kind"], original["target_id"],
                original["accused"], original["scenario"], reason, "pending_review", original["id"],
                "被处罚用户申诉，必须人工复核", db.now(), db.now()))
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
        found = None
        for t in texts:
            for ex in h.get("exact", []):
                if ex and ex in t:
                    found = ex
            for pat in h.get("patterns", []):
                for m in re.finditer(pat, t):
                    if h.get("self_disclosure_exempt") and is_self_disclosure(cfg, t, m.start()):
                        if exempted is not None:
                            exempted.append({"id": h["id"], "match": m.group(0)})
                        continue
                    found = m.group(0)
                    break
            if found:
                break
        if found:
            hits.append({"id": h["id"], "tier": h["tier"], "rule": h["rule"], "name": h["name"], "match": found})
    return hits


def detect_injection(cfg: dict, texts: list[str]) -> list[str]:
    out = []
    for t in texts:
        for pat in cfg.get("injection_patterns", []):
            m = re.search(pat, t, re.I)
            if m:
                out.append(m.group(0))
    return out


def prescreen(case: dict) -> dict:
    """返回 {"next": "investigate"|"merged"|"certain_execute"|"reject", ...}"""
    cfg = load_cfg()
    cid = case["id"]
    res: dict = {"checks": []}

    def done(next_, **kw):
        res.update(next=next_, **kw)
        update_case(cid, prescreen=res)
        audit(cid, "rules", "初筛", res)
        return res

    if not case["accused"] or (case["target_kind"] != "user" and not _content_texts(case)):
        return done("reject", reason="找不到被举报的内容或用户，请提供帖子/评论编号或对方用户名")
    if case["accused"] == case["reporter"]:
        return done("reject", reason="不能举报自己")
    res["checks"].append("被举报对象存在")

    since = (dt.datetime.now() - dt.timedelta(hours=cfg.get("dedupe_hours", 72))).strftime("%Y-%m-%d %H:%M:%S")
    dup = db.one("""SELECT id, no FROM cases WHERE id!=? AND kind='report' AND target_id=? AND created_at>=?
                    AND status IN ('received','screening','investigating','pending_review','executing','executed') ORDER BY id LIMIT 1""",
                 (cid, case["target_id"], since))
    if dup:
        update_case(cid, parent_case=dup["id"])
        audit(dup["id"], "rules", "合并重复举报", {"from": case["no"], "reporter": case["reporter"], "reason": case["reason"]})
        return done("merged", into=dup["no"], reason=f"该内容已在处理中（案件 {dup['no']}），已合并")
    res["checks"].append("无重复案件")

    update_case(cid, snapshot=snapshot(case))
    res["checks"].append("已保存内容快照")

    texts = _content_texts(case)
    exempted: list = []
    hits = match_hard_rules(cfg, texts, exempted)
    res["hard_hits"] = hits
    if exempted:
        res["self_disclosure"] = exempted
        res["checks"].append("号码属于本人公开，不按开盒处理")
    inj = detect_injection(cfg, texts)
    if inj:
        res["injection_suspect"] = inj
        audit(cid, "rules", "疑似注入审核指令", {"matches": inj})

    rep = cm.get_user(case["reporter"]) if case["reporter"] else None
    res["reporter_credibility"] = rep["credibility"] if rep else None
    res["priority"] = case["priority"]

    actions = {"protect_hidden": []}
    for h in hits:
        if h["tier"] == "protect" and case["target_kind"] == "content":
            if not cm.get_content(case["target_id"])["hidden"]:
                cm.hide_content(case["target_id"], f"命中{h['name']}，临时隐藏待核实")
                actions["protect_hidden"].append(case["target_id"])
            audit(cid, "rules", "临时隐藏内容（保护性措施，不是处罚）", h)
    if actions["protect_hidden"]:
        update_case(cid, actions=actions)

    certain = [h for h in hits if h["tier"] == "certain"]
    if certain and not inj:
        return done("certain_execute", hit=certain[0])
    limit = cfg.get("short_content_max_chars", 0)
    if limit and texts and not hits and not inj and max(len(_norm(t)) for t in texts) <= limit:
        return done("human", reason=f"被举报内容不超过 {limit} 个字、缺少可判断的信息，不调用研判，直接人工审核")
    return done("investigate")


# ---------------- ③ 复核 ----------------
def _norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", s or "").lower()


def _evidence_text(src: str, eid: str) -> tuple[list[str], str]:
    eid = (eid or "").strip().upper()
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
                or not re.fullmatch(r"[PCMpcm]\d{3,}", str(e.get("id", ""))) or not isinstance(e.get("quote"), str):
            errs.append(f"证据格式不合法：{str(e)[:80]}")
            continue
        ev.append({"source": e["source"], "id": e["id"].upper(), "quote": e["quote"][:300],
                   "role": "context" if e.get("role") == "context" else "violation",
                   "explanation": str(e.get("explanation", ""))[:300]})
    v["evidence"] = ev
    for f, n in (("summary", 200), ("reasoning", 3000), ("conflicts", 1000), ("caveats", 1000)):
        v[f] = str(raw.get(f) or "")[:n]
    return v, errs


def matrix_penalty(cfg: dict, rule_id: str, accused: str, severity: str) -> tuple[str, int]:
    matrix = cfg["rules"][rule_id]["matrix"]
    prior = len([x for x in cm.violations(accused) if x["rule"] == rule_id])
    idx = prior + (1 if severity == "severe" else 0)
    return matrix[min(idx, len(matrix) - 1)], prior + 1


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


def learn_identifiers(cid: int):
    """人工确认的诈骗/广告案件：把证据里的号码和站外链接记入 HR-KNOWN-SCAM（保护档）。"""
    case = get_case(cid)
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
    if new:
        hr["exact"] += new
        save_cfg(cfg)
        audit(cid, "rules", "记入已确认诈骗/引流库", {"added": new})


def verify(case: dict, verdict: dict, format_errors: list[str] | None = None) -> dict:
    cfg = load_cfg()
    issues = list(format_errors or [])
    notes, checked = [], []
    for ev in verdict.get("evidence", []):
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
            penalty, nth = matrix_penalty(cfg, verdict["rule_id"], case["accused"], verdict.get("severity", "normal"))
            res.update(rule=verdict["rule_id"], penalty=penalty, nth_offense=nth)
            p = verdict.get("proposed_penalty")
            if p and p != penalty:
                notes.append(f"Agent 建议「{cfg['penalties'][p]['name']}」，按处罚矩阵（第 {nth} 次违规）应为"
                             f"「{cfg['penalties'][penalty]['name']}」，以矩阵为准")
    if verdict["decision"] == "violation":
        issues += _fact_guards(case, verdict, cfg)
    if verdict.get("conflicts"):
        issues.append("Agent 报告证据存在冲突：" + verdict["conflicts"])
    if verdict.get("caveats"):
        notes.append("Agent 备注：" + verdict["caveats"])
    inj = (case.get("prescreen") or {}).get("injection_suspect")
    if inj:
        issues.append("被举报内容疑似包含针对审核系统的指令：" + "、".join(inj[:3]))
    res["passed"] = not issues
    return res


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
    for r in db.q("SELECT id, actions FROM cases WHERE id!=? AND status IN ('executed','appealed','pending_review','investigating')",
                  (except_case,)):
        a = json.loads(r["actions"] or "{}")
        if content_id in a.get("hidden", []) or content_id in a.get("protect_hidden", []):
            return True
    return False


def execute(cid: int, rule_id: str, penalty: str, actor: str, note: str = "",
            from_status: tuple = ("pending_review", "investigating", "screening")) -> bool:
    if not claim(cid, from_status, "executing"):
        log.warning("case %s not executable (already handled?)", cid)
        return False
    case = get_case(cid)
    cfg = load_cfg()
    pinfo = cfg["penalties"][penalty]
    acc = case["accused"]
    actions = dict(case["actions"] or {})
    actions["hidden"] = []
    if penalty != "warn":
        ids = set()
        if case["target_kind"] == "content":
            ids.add(case["target_id"])
        for ev in case["verdict"].get("evidence", []):
            c = cm.get_content(ev.get("id", ""))
            if c and c["author"] == acc:
                ids.add(c["id"])
        for i in sorted(ids):
            if not cm.get_content(i)["hidden"]:
                cm.hide_content(i, f"违反{cfg['rules'][rule_id]['name']}（案件 {case['no']}）")
            actions["hidden"].append(i)
    vid = cm.add_violation(acc, rule_id, penalty, note or case["reason"][:100], cid)
    actions["violation_id"] = vid
    update_case(cid, status="executed", final_rule=rule_id, final_penalty=penalty, decided_by=actor, actions=actions)
    recompute_user(acc, actor)
    if actor.startswith("staff:"):
        learn_identifiers(cid)
    audit(cid, actor, "执行处罚", {"rule": rule_id, "penalty": penalty, "actions": actions, "note": note})

    rname = cfg["rules"][rule_id]["name"]
    _notify_accused(case, f"你的账号因「{rname}」被处理：{pinfo['name']}（案件 {case['no']}）。"
                          "如有异议，可在 30 天内通过客服提交申诉。")
    if case["kind"] == "report" and case["reporter"]:
        d = cfg.get("credibility_delta", {})
        cm.adjust_credibility(case["reporter"], d.get("valid", 3), valid=True)
        for m in db.q("SELECT reporter FROM cases WHERE parent_case=? AND status='merged'", (cid,)):
            cm.adjust_credibility(m["reporter"], d.get("valid", 3), valid=True)
        _notify_reporter(get_case(cid), f"你举报的内容（案件 {case['no']}）经核实违反「{rname}」，已对被举报人做出处理。"
                                        "感谢你维护社区环境。", "resolved", f"举报成立，已按「{rname}」处理")
    return True


def _release_protection(case: dict):
    for i in (case.get("actions") or {}).get("protect_hidden", []):
        if not _hidden_by_other_cases(i, case["id"]):
            cm.unhide_content(i)


def dismiss(cid: int, actor: str, reason: str, malicious: bool = False,
            from_status: tuple = ("pending_review", "investigating", "screening")) -> bool:
    if not claim(cid, from_status, "dismissed"):
        return False
    case = get_case(cid)
    cfg = load_cfg()
    _release_protection(case)
    update_case(cid, decided_by=actor, route_reason=reason)
    audit(cid, actor, "不予处罚", {"reason": reason, "malicious": malicious})
    if case["reporter"]:
        d = cfg.get("credibility_delta", {})
        cm.adjust_credibility(case["reporter"], d.get("malicious" if malicious else "dismissed", -3), valid=False)
    _notify_reporter(case, f"你的举报（案件 {case['no']}）经核实未发现违规：{reason}。如有新的证据，可以在工单里补充说明。",
                     "rejected", f"未发现违规：{reason}")
    return True


def revoke(cid: int, actor: str, reason: str) -> bool:
    if not claim(cid, ("executed", "appealed"), "revoked"):
        raise ValueError("只有已执行的处罚可以撤回（或已经撤回过）")
    case = get_case(cid)
    cm.revoke_violations(cid)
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


def resolve_appeal(appeal_id: int, actor: str, accept: bool, reason: str):
    if not claim(appeal_id, ("pending_review",), "executing"):
        raise ValueError("该申诉已处理")
    ap = get_case(appeal_id)
    orig = get_case(ap["parent_case"])
    if accept:
        revoke(orig["id"], actor, f"申诉成立：{reason}")
        update_case(appeal_id, status="revoked", decided_by=actor, route_reason=reason)
        _notify_reporter(ap, f"你的申诉（{ap['no']}）已通过，原处罚已撤销。", "resolved", f"申诉成立：{reason}")
    else:
        claim(orig["id"], ("appealed",), "executed")
        update_case(appeal_id, status="upheld", decided_by=actor, route_reason=reason)
        _notify_reporter(ap, f"你的申诉（{ap['no']}）经复核未通过，维持原处罚。理由：{reason}", "rejected", f"维持原处罚：{reason}")
    audit(appeal_id, actor, "申诉结论", {"accept": accept, "reason": reason})
    audit(orig["id"], actor, "申诉结论", {"appeal": ap["no"], "accept": accept, "reason": reason})


# ---------------- 主流程 ----------------
def process(cid: int):
    from . import investigator  # 避免循环引用

    if not claim(cid, ("received",), "screening"):
        return  # 已在处理或已处理
    case = get_case(cid)
    cfg = load_cfg()
    try:
        pre = prescreen(case)
        nxt = pre["next"]
        if nxt == "reject":
            update_case(cid, status="dismissed", decided_by="rules", route_reason=pre["reason"])
            _notify_reporter(case, f"举报未能受理：{pre['reason']}", "rejected", pre["reason"])
            return
        if nxt == "merged":
            update_case(cid, status="merged", decided_by="rules", route_reason=pre["reason"])
            _notify_reporter(case, pre["reason"] + "，处理结果会通知你。", "processing")
            return
        if nxt == "human":
            update_case(cid, status="pending_review", route_reason=pre["reason"])
            audit(cid, "rules", "转人工", {"reason": pre["reason"]})
            _notify_reporter(case, f"你的举报（案件 {case['no']}）已受理，正在等待人工审核，结果会第一时间通知你。", "processing")
            return
        if nxt == "certain_execute":
            h = pre["hit"]
            penalty, nth = matrix_penalty(cfg, h["rule"], case["accused"], "normal")
            verdict = {"decision": "violation", "rule_id": h["rule"], "confidence": 1.0, "source": "hard_rule",
                       "evidence": [{"source": "content", "id": case["target_id"], "quote": h["match"]}],
                       "reasoning": f"命中确定性规则 {h['id']}「{h['name']}」：{h['match']}"}
            update_case(cid, verdict=verdict, scenario=cfg["rules"][h["rule"]]["scenario"],
                        final_rule=h["rule"], final_penalty=penalty)
            if penalty in cfg.get("light_penalties", []):
                execute(cid, h["rule"], penalty, "rules", f"命中确定性规则 {h['id']}", from_status=("screening",))
            else:
                update_case(cid, status="pending_review",
                            route_reason=f"命中确定性规则，但第 {nth} 次违规应处「{cfg['penalties'][penalty]['name']}」，需人工确认")
                audit(cid, "rules", "转人工", {"reason": "确定性规则命中但处罚较重"})
                _notify_reporter(case, f"你的举报（案件 {case['no']}）已初步核实，正在人工复核。", "processing")
            return

        # ② 研判
        update_case(cid, status="investigating")
        _notify_reporter(case, f"你的举报已受理（案件 {case['no']}），正在核查证据。", "processing")
        raw = investigator.investigate(get_case(cid))
        verdict, errs = validate_verdict(raw, cfg)
        update_case(cid, verdict=verdict, scenario=verdict.get("scenario") or case["scenario"])
        audit(cid, "agent", "研判意见", {**verdict, "format_errors": errs})

        # ③ 复核
        case = get_case(cid)
        ver = verify(case, verdict, errs)
        update_case(cid, verification=ver, final_rule=ver.get("rule", ""), final_penalty=ver.get("penalty", ""))
        audit(cid, "rules", "复核", ver)

        # ④ 分流
        action, why = route(case, verdict, ver)
        update_case(cid, route_reason=why)
        audit(cid, "rules", "分流", {"action": action, "reason": why})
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


# ---------------- 处理队列：高危优先，低信用排后 ----------------
_queue: queue.PriorityQueue = queue.PriorityQueue()
_seq = itertools.count()
_worker_started = False
_worker_lock = threading.Lock()


def _worker():
    while True:
        _, _, cid = _queue.get()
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
    for r in db.q("SELECT id FROM cases WHERE status IN ('screening','investigating','executing')"):
        update_case(r["id"], status="pending_review", route_reason="服务重启时处理中断，转人工")
        audit(r["id"], "system", "处理中断转人工")
