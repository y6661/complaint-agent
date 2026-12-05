"""案件特征（V0.2）：规则注册表里的条件只读这里算出来的特征。

只读社区数据和历史案件，不写任何东西。每个特征都是确定的、可复现的；没有一个特征本身等于「违规」。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re

from . import community as cm
from . import db

URL_RE = re.compile(r"(?:https?://)?((?:[\w-]+\.)+(?:com|cn|net|org|io|top|xyz|cc|me|info|vip|shop))(/[\w./?=&%#-]*)?", re.I)
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
WX_RE = re.compile(r"(?:微信|vx|VX|[Vv]信|加[Vv]|wx|WX)\s*[:：号]?\s*([A-Za-z][\w-]{5,19})")
QQ_RE = re.compile(r"(?:QQ|qq|扣扣|企鹅)\s*(?:群|号)?\s*[:：]?\s*(\d{5,11})")
OPEN = ("received", "screening", "investigating", "pending_review", "executing", "needs_evidence")


def norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", s or "").lower()


def content_hash(text: str) -> str:
    return hashlib.sha1(norm(text).encode()).hexdigest()[:16] if norm(text) else ""


def _ts(s: str) -> dt.datetime:
    return dt.datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")


def _ago(hours: float, ref: str | None = None) -> str:
    base = _ts(ref) if ref else dt.datetime.now()
    return (base - dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def _domain_ok(cfg: dict, domain: str) -> bool:
    d = domain.lower()
    return any(d == w or d.endswith("." + w) for w in cfg.get("link_whitelist", []))


def _lex(cfg: dict, key: str, text: str) -> list[str]:
    pat = (cfg.get("risk_lexicon") or {}).get(key)
    return sorted(set(m.group(0) for m in re.finditer(pat, text))) if pat and text else []


def target_texts(case: dict) -> list[str]:
    if case["target_kind"] == "content":
        return [t for t in cm.all_versions(case["target_id"]) if t]
    if case["target_kind"] == "message":
        m = cm.get_message(case["target_id"])
        return [m["content"]] if m and m["content"] else []
    return []


def context(case: dict) -> dict:
    """自动检索上下文：同帖子里被举报人的其他发言 + 双方私信 + 整个帖子（给研判和人工看）。"""
    acc, rep, tid = case["accused"], case["reporter"], case["target_id"]
    items = cm.thread_items(tid) if case["target_kind"] == "content" else []
    mine = [p for p in items if p["author"] == acc and p["id"] != tid and p["content"]]
    dms = []
    if acc and rep:
        dms = [m for m in cm.interactions(acc, rep)["messages"] if m["sender"] == acc and m["id"] != tid]
    return {"thread": [{"id": p["id"], "author": p["author"], "content": p["content"][:300], "deleted": p.get("deleted", 0)}
                       for p in items[:40]],
            "accused_other": [{"id": p["id"], "content": p["content"]} for p in mine] +
                             [{"id": m["id"], "content": m["content"]} for m in dms]}


def compute(case: dict, cfg: dict, hard_hits: list[dict] | None = None, injection: list | None = None,
            self_disclosed: list | None = None) -> dict:
    acc, rep, tid, kind = case["accused"], case["reporter"], case["target_id"], case["target_kind"]
    f: dict = {"target_kind": kind, "scenario": case["scenario"] or "",
               "high_risk": (case["scenario"] or "") in cfg.get("high_risk_scenarios", []),
               "reason_empty": not norm(case.get("reason") or "") or norm(case.get("reason") or "") in ("举报", "违规"),
               "self_report": bool(acc) and acc == rep, "has_new_evidence": bool(case.get("attachments"))}

    # ---- 受理：对象是否存在、是否已删除、正文是否留存 ----
    row = None
    if kind == "content":
        row = cm.get_content(tid)
    elif kind == "message":
        row = cm.get_message(tid)
    elif kind == "user":
        row = cm.get_user(acc) if acc else None
    f["target_exists"] = bool(row) and bool(acc)
    f["target_deleted"] = bool(row and row.get("deleted"))
    texts = target_texts(case) if row else []
    f["target_has_text"] = bool(texts)
    f["content_version"] = len(texts)
    cur = texts[-1] if texts else ""
    f["content_hash"] = content_hash(cur)
    f["text_len"] = max((len(norm(t)) for t in texts), default=0)
    created = (row or {}).get("created_at") or db.now()

    ctx = context(case) if f["target_exists"] and kind != "user" else {"thread": [], "accused_other": []}
    f["ctx_accused_len"] = sum(len(norm(x["content"])) for x in ctx["accused_other"])
    f["ctx_items"] = len(ctx["thread"])

    # ---- 举报人：限频、身份 ----
    since = _ago(24)
    f["reporter_reports_24h"] = db.one("SELECT COUNT(*) n FROM cases WHERE reporter=? AND kind='report' AND created_at>=? AND id!=?",
                                       (rep, since, case["id"]))["n"] if rep else 0
    ru = cm.get_user(rep) if rep else None
    f["reporter_verified"] = bool(ru)
    f["reporter_credibility"] = ru["credibility"] if ru else None

    # ---- 去重与历史结论 ----
    scen = case["scenario"] or ""
    rows = db.q("""SELECT id, no, status, scenario, content_hash, rules_version, decided_by, created_at, updated_at, verdict
                   FROM cases WHERE target_id=? AND kind='report' AND id!=? ORDER BY id""", (tid, case["id"])) if tid else []
    same = [r for r in rows if r["content_hash"] == f["content_hash"] and (not scen or not r["scenario"] or r["scenario"] == scen)]
    open_ = [r for r in same if r["status"] in OPEN]
    f["open_dup"] = open_[0]["no"] if open_ else ""
    f["open_dup_id"] = open_[0]["id"] if open_ else 0
    ex = [r for r in same if r["status"] in ("executed", "appealed", "upheld")]
    f["hist_executed"] = ex[-1]["no"] if ex else ""
    win = _ago(24 * cfg.get("reuse_window_days", 7))
    # 只有真正核实过的「不违规」才算（审核员驳回，或研判明确不违规后自动驳回）；不受理、转客服、复用的不算
    dis = [r for r in same if r["status"] == "dismissed" and r["updated_at"] >= win and
           ((r["decided_by"] or "").startswith("staff:") or '"no_violation"' in (r["verdict"] or ""))]
    f["hist_dismissed"] = dis[-1]["no"] if dis else ""
    f["hist_dismissed_same_rules"] = bool(dis) and dis[-1]["rules_version"] == case.get("rules_version")
    f["hist_revoked"] = any(r["status"] == "revoked" for r in rows)
    f["content_changed_since_hist"] = any(r["content_hash"] and r["content_hash"] != f["content_hash"] for r in rows)
    f["hist_any"] = bool(rows)

    # 举报聚集：24 小时内不同举报人数、其中低信用/新账号占比
    reps = db.q("SELECT DISTINCT reporter FROM cases WHERE target_id=? AND kind='report' AND created_at>=?", (tid, since)) if tid else []
    names = {r["reporter"] for r in reps} | ({rep} if rep else set())
    low = 0
    for n in names:
        u = cm.get_user(n)
        if not u or u["credibility"] < cfg.get("credibility_threshold", 30) or _is_new(u):
            low += 1
    f["distinct_reporters_24h"] = len(names)
    f["cluster_low_cred_ratio"] = round(low / len(names), 2) if names else 0

    # 已确认违规内容库：同样内容（哈希一致）别处被审核员确认处罚过、且没撤销
    f["confirmed_hash_hit"] = ""
    if f["content_hash"]:
        c = db.one("""SELECT no, final_rule FROM cases WHERE content_hash=? AND target_id!=? AND status IN ('executed','appealed','upheld')
                      AND decided_by LIKE 'staff:%' ORDER BY id DESC LIMIT 1""", (f["content_hash"], tid))
        if c:
            f["confirmed_hash_hit"], f["confirmed_hash_rule"] = c["no"], c["final_rule"]

    # ---- 内容特征 ----
    alltext = "\n".join(texts)
    urls = [m.group(1) for m in URL_RE.finditer(alltext)]
    f["n_phone"] = len(set(PHONE_RE.findall(alltext)))
    f["n_id"] = len(set(ID_RE.findall(alltext)))
    f["n_wx"] = len(set(WX_RE.findall(alltext))) + len(set(QQ_RE.findall(alltext)))
    f["n_url"] = len(urls)
    f["n_url_external"] = sum(not _domain_ok(cfg, u) for u in urls)
    f["has_contact"] = bool(f["n_phone"] or f["n_wx"] or f["n_url_external"])
    for k in ("marketing", "fraud", "insult", "porn", "rumor", "copyright", "impersonate", "address", "threat"):
        f["lex_" + k] = _lex(cfg, k, alltext)
    f["marketing"] = bool(f["lex_marketing"])
    hh = hard_hits or []
    known = next((h for h in cfg.get("hard_rules", []) if h["id"] == "HR-KNOWN-SCAM"), {"exact": []})
    f["known_scam_id"] = sorted(x for x in known.get("exact", []) if x and x in alltext)
    f["hit_ids"] = sorted(h["id"] for h in hh)
    f["hit_protect"] = any(h["tier"] == "protect" for h in hh)
    f["hit_flag"] = any(h["tier"] == "flag" for h in hh)
    f["hit_any"] = bool(hh)
    f["blocklist_hit"] = "HR-BLOCKLIST" in f["hit_ids"]
    f["self_disclosed"] = bool(self_disclosed)
    f["injection"] = bool(injection)

    # ---- 用户与行为 ----
    au = cm.get_user(acc) if acc else None
    f["accused_status"] = (au or {}).get("status", "")
    f["accused_new"] = _is_new(au) if au else False
    off = set(cfg.get("official_accounts", []))
    f["accused_official"] = acc in off
    f["whitelisted"] = f["accused_official"] or acc in set(cfg.get("ad_registered_accounts", [])) or \
        (bool(urls) and not f["n_url_external"] and not f["n_phone"] and not f["n_wx"])
    nick = (au or {}).get("nickname", "") + " " + (acc or "")
    f["impersonation_name"] = bool(re.search(cfg.get("official_name_pattern", "官方|管理员|客服|版主|运营"), nick)) and not f["accused_official"]
    rule = next((rid for rid, r in cfg["rules"].items() if r["scenario"] == scen), "")
    vio = cm.violations(acc) if acc else []
    f["prior_same_category"] = sum(v["rule"] == rule for v in vio)
    f["prior_total"] = len(vio)
    bans = [v for v in vio if v["penalty"] == "ban"]
    f["posted_after_ban"] = bool(bans) and f["accused_status"] == "banned" and created >= bans[-1]["created_at"]
    rep_posts = [p for p in cm.recent_posts_by(acc, created, cfg.get("batch_window_hours", 24)) if p["id"] != tid] if acc and cur else []
    sim = [p for p in rep_posts if cm.similarity(p["content"], cur) >= cfg.get("repeat_similarity", 0.8)]
    f["repeat_posts"] = len(sim)
    f["repeat_boards"] = len({p["board"] for p in sim} | ({row.get("board")} if row and row.get("board") else set()))
    f["_context"] = ctx
    return f


def _is_new(u: dict | None) -> bool:
    try:
        return bool(u) and (dt.datetime.now() - dt.datetime.strptime(u["joined"][:10], "%Y-%m-%d")).days < 7
    except (TypeError, ValueError):
        return False


PUBLIC_SKIP = ("_context",)


def public(f: dict) -> dict:
    return {k: v for k, v in f.items() if k not in PUBLIC_SKIP}
