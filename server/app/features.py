"""案件特征（V0.2）：规则注册表里的条件只读这里算出来的特征。

只读社区数据和历史案件，不写任何东西。每个特征都是确定的、可复现的；没有一个特征本身等于「违规」。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re

from . import community as cm
from . import db
from . import assets
from . import textnorm as tn

URL_RE = re.compile(r"(?:https?://)?((?:[\w-]+\.)+(?:com|cn|net|org|io|top|xyz|cc|me|info|vip|shop))(/[\w./?=&%#-]*)?", re.I)
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
WX_RE = re.compile(r"(?:微信|vx|VX|[Vv]信|加[Vv]|wx|WX)\s*[:：号]?\s*([A-Za-z][\w-]{5,19})")
QQ_RE = re.compile(r"(?:QQ|qq|扣扣|企鹅)\s*(?:群|号)?\s*[:：]?\s*(\d{5,11})")
OPEN = ("received", "screening", "investigating", "pending_review", "executing", "needs_evidence")


def norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", s or "").lower()


def content_hash(text: str) -> str:
    """去重用的内容哈希：只做保守归一化（NFKC、去零宽字符、合并空白、小写），保留标点和重复字，
    避免「你好？」「你好！」或「啊」「啊啊啊」这类语气不同的内容被当成同一版本合并。近似重复另用 simhash。"""
    import unicodedata
    t = unicodedata.normalize("NFKC", text or "")
    t = re.sub(r"[\u200b-\u200f\u2060-\u2064\ufeff]", "", t)
    t = re.sub(r"\s+", " ", t).strip().lower()
    return hashlib.sha1(t.encode()).hexdigest()[:16] if t else ""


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
    # V1.1 防时间穿越：举报人相关特征一律以「举报提交时间」为参照，只看之前发生的事（回放/训练时不会用到之后的定案结果）
    rref = case.get("created_at") or db.now()
    since = _ago(24, rref)
    f["reporter_reports_24h"] = db.one("""SELECT COUNT(*) n FROM cases WHERE reporter=? AND kind='report' AND created_at>=?
                                          AND created_at<=? AND id!=?""", (rep, since, rref, case["id"]))["n"] if rep else 0
    ru = cm.reporter_asof(rep, rref) if rep else None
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
    reps = db.q("SELECT DISTINCT reporter FROM cases WHERE target_id=? AND kind='report' AND created_at>=? AND created_at<=?",
                (tid, since, rref)) if tid else []
    names = {r["reporter"] for r in reps} | ({rep} if rep else set())
    low = 0
    for n in names:
        u = cm.reporter_asof(n, rref)
        if not u or u["credibility"] < cfg.get("credibility_threshold", 30) or _is_new(u):
            low += 1
    f["distinct_reporters_24h"] = len(names)
    f["cluster_low_cred_ratio"] = round(low / len(names), 2) if names else 0

    # 已确认违规内容库：同样内容（哈希一致）别处被审核员确认处罚过、且没撤销
    f["confirmed_hash_hit"] = ""
    if f["content_hash"]:
        c = db.one("""SELECT no, final_rule FROM cases WHERE content_hash=? AND target_id!=? AND status IN ('executed','appealed','upheld')
                      AND decided_by LIKE 'staff:%' AND platform_id=? ORDER BY id DESC LIMIT 1""",
                   (f["content_hash"], tid, case.get("platform_id") or "default"))
        if c:
            f["confirmed_hash_hit"], f["confirmed_hash_rule"] = c["no"], c["final_rule"]

    # ---- 内容特征 ----
    alltext = "\n".join(texts)
    normtext = tn.normalize(alltext)          # 只用于匹配；原文保留在快照里作证据
    ents = tn.extract_entities(alltext)
    urls = ents["domain"]
    f["entities"] = {k: v for k, v in ents.items() if v}
    f["n_phone"] = len(ents["phone"])
    f["n_id"] = len(ents["id_card"])
    f["n_wx"] = len(ents["wechat"]) + len(ents["qq"]) + len(ents["telegram"])
    f["n_url"] = len(urls)
    f["n_url_external"] = sum(not _domain_ok(cfg, u) for u in urls)
    f["has_contact"] = bool(f["n_phone"] or f["n_wx"] or f["n_url_external"])
    f["norm_text"] = normtext[:2000]
    f["simhash"] = format(tn.simhash(cur), "016x") if cur else ""
    ahits = assets.match(alltext, ents, acc or "", scen, f["content_hash"], f["simhash"], platform=case.get("platform_id") or "default")
    f["asset_hits"] = ahits
    f["asset_block"] = any(a["list"] == "block" and a["confidence"] >= 0.8 for a in ahits)
    f["asset_exempt"] = any(a["list"] in ("exempt", "normal") for a in ahits)
    qs = tn.quotes(cur)
    f["has_quote"] = bool(qs)
    for k in ("marketing", "fraud", "insult", "porn", "rumor", "copyright", "impersonate", "address", "threat"):
        f["lex_" + k] = sorted(set(_lex(cfg, k, alltext)) | set(_lex(cfg, k, normtext)) |
                               {a["value"] for a in ahits if a["type"] == "word" and a["category"] == k and a["list"] in ("block", "watch")})
        # 风险词只出现在引号/转述里：可能是引用别人的话，单列出来给研判和人工看（不豁免）
        f["quoted_" + k] = bool(f["lex_" + k]) and all(any(w in q for q in qs) for w in f["lex_" + k])
    f["marketing"] = bool(f["lex_marketing"])
    hh = hard_hits or []
    known = next((h for h in cfg.get("hard_rules", []) if h["id"] == "HR-KNOWN-SCAM"), {"exact": []})
    flat_ents = {x for v in ents.values() for x in v}
    f["known_scam_id"] = sorted({x for x in known.get("exact", []) if x and (x in alltext or x in normtext or x in flat_ents)} |
                                {a["value"] for a in ahits if a["list"] == "block" and a["type"] in ("phone", "wechat", "qq", "telegram", "domain", "url")})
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
    # 白名单只豁免「营销/广告」类判断；含诈骗、威胁、隐私信息或黑名单资产时不豁免（修复 6.4 白名单过度豁免）
    high_risk_signal = bool(f["lex_fraud"] or f["lex_threat"] or f["lex_address"] or f["n_id"] or f["known_scam_id"] or f["asset_block"])
    f["whitelisted"] = not high_risk_signal and (f["accused_official"] or acc in set(cfg.get("ad_registered_accounts", [])) or
                                                 (bool(urls) and not f["n_url_external"] and not f["n_phone"] and not f["n_wx"]))
    nick = (au or {}).get("nickname", "") + " " + (acc or "")
    f["impersonation_name"] = bool(re.search(cfg.get("official_name_pattern", "官方|管理员|客服|版主|运营"), nick)) and not f["accused_official"]
    rule = next((rid for rid, r in cfg["rules"].items() if r["scenario"] == scen), "")
    # 只算被举报内容发布之前、未撤销的违规（修复 6.4 历史归因错误：之后的处罚、撤销的处罚都不算）
    vio = [v for v in cm.violations(acc) if v["created_at"] <= created] if acc else []
    f["prior_same_category"] = sum(v["rule"] == rule for v in vio)
    f["prior_total"] = len(vio)
    bans = [v for v in vio if v["penalty"] == "ban"]
    f["posted_after_ban"] = bool(bans) and f["accused_status"] == "banned" and created >= bans[-1]["created_at"]
    rep_posts = [p for p in cm.recent_posts_by(acc, created, cfg.get("batch_window_hours", 24)) if p["id"] != tid] if acc and cur else []
    sim = [p for p in rep_posts if cm.similarity(p["content"], cur) >= cfg.get("repeat_similarity", 0.8)]
    f["repeat_posts"] = len(sim)
    f["repeat_boards"] = len({p["board"] for p in sim} | ({row.get("board")} if row and row.get("board") else set()))
    f.update(behavior(acc, created, cfg) if acc else {})
    f.update(reporter_quality(rep, cfg, rref, case["id"]) if rep else {})
    f["entity_shared_accounts"] = entity_spread(flat_ents, acc, created) if flat_ents else 0
    f["_context"] = ctx
    return f


WINDOWS = {"5m": 5 / 60, "1h": 1, "24h": 24, "7d": 24 * 7, "30d": 24 * 30}


def behavior(acc: str, ref: str, cfg: dict) -> dict:
    """被举报人行为特征（多时间窗口，以被举报内容的发布时间为参照，避免用「未来」数据）。
    这些特征只用于排序、分流和调查，不能单独作为当前内容违规的依据。"""
    out: dict = {}
    u = cm.get_user(acc)
    try:
        out["acct_age_days"] = (_ts(ref) - dt.datetime.strptime(u["joined"][:10], "%Y-%m-%d")).days if u else None
    except (TypeError, ValueError):
        out["acct_age_days"] = None
    hi = ref
    posts = db.q("SELECT id, board, content, created_at FROM c_posts WHERE author=? AND created_at<=? AND created_at>=?",
                 (acc, hi, _ago(24 * 30, ref)))
    for name, h in WINDOWS.items():
        lo = _ago(h, ref)
        out[f"posts_{name}"] = sum(p["created_at"] >= lo for p in posts)
    day = [p for p in posts if p["created_at"] >= _ago(24, ref)]
    out["boards_24h"] = len({p["board"] for p in day})
    out["dup_rate_24h"] = round(sum(any(tn.near_duplicate(p["content"], q["content"]) for q in day if q["id"] != p["id"])
                                    for p in day) / len(day), 2) if len(day) > 1 else 0.0
    out["ext_link_posts_7d"] = sum(bool(tn.extract_entities(p["content"])["domain"] or tn.extract_entities(p["content"])["wechat"]
                                        or tn.extract_entities(p["content"])["phone"]) for p in posts if p["created_at"] >= _ago(24 * 7, ref))
    avg_daily = out["posts_30d"] / 30
    out["burst_ratio_24h"] = round(out["posts_24h"] / avg_daily, 2) if avg_daily else (float(out["posts_24h"]) if out["posts_24h"] else 0.0)
    vio = [v for v in cm.violations(acc) if v["created_at"] <= ref]
    out["violations_30d"] = sum(v["created_at"] >= _ago(24 * 30, ref) for v in vio)
    dms = db.q("SELECT DISTINCT receiver FROM c_messages WHERE sender=? AND created_at>=? AND created_at<=?", (acc, _ago(24 * 7, ref), ref))
    out["dm_targets_7d"] = len(dms)
    return out


def reporter_quality(rep: str, cfg: dict, ref: str | None = None, exclude_case: int = 0) -> dict:
    """举报人质量：有效举报率、恶意举报记录、近 24 小时举报对象集中度。只调优先级，不拒绝高危举报。
    全部以 ref（举报提交时间）为参照：只用 ref 之前已经发生的定案和审计（V1.1 修复时间穿越）。"""
    ref = ref or db.now()
    u = cm.reporter_asof(rep, ref)
    out: dict = {}
    if u and u.get("reports_total"):
        out["reporter_valid_rate"] = round(u["reports_valid"] / u["reports_total"], 2)
    else:
        out["reporter_valid_rate"] = None
    out["reporter_malicious"] = db.one("""SELECT COUNT(*) n FROM audit a JOIN cases c ON c.id=a.case_id
                                          WHERE c.reporter=? AND a.action='不予处罚' AND a.detail LIKE '%"malicious": true%'
                                          AND a.created_at<=? AND c.id!=?""", (rep, ref, exclude_case))["n"]
    rows = db.q("SELECT accused FROM cases WHERE reporter=? AND kind='report' AND created_at>=? AND created_at<=? AND id!=?",
                (rep, _ago(24, ref), ref, exclude_case))
    out["reporter_target_concentration"] = round(max(Counter_(r["accused"] for r in rows).values()) / len(rows), 2) if rows else 0.0
    return out


def Counter_(it):
    from collections import Counter
    return Counter(it)


def entity_spread(ents: set, acc: str, ref: str) -> int:
    """同样的联系方式/链接 7 天内还被多少个其他账号发过（风险实体关联）。只看同一平台（V2.1）。"""
    from . import platforms
    rows = db.q("SELECT author, content FROM c_posts WHERE author!=? AND created_at>=? AND created_at<=? AND platform_id=?",
                (acc or "", _ago(24 * 7, ref), ref, platforms.platform_of_ns(acc or "")))
    authors = set()
    for r in rows:
        if any(e in r["content"] or e in tn.normalize(r["content"]) for e in ents):
            authors.add(r["author"])
    return len(authors)


def _is_new(u: dict | None) -> bool:
    try:
        return bool(u) and (dt.datetime.now() - dt.datetime.strptime(u["joined"][:10], "%Y-%m-%d")).days < 7
    except (TypeError, ValueError):
        return False


PUBLIC_SKIP = ("_context", "_hits", "_hits_enforce")


def public(f: dict) -> dict:
    return {k: v for k, v in f.items() if k not in PUBLIC_SKIP}
