"""风险资产库 + 词库治理（V0.4）。

资产 = 一个可匹配的值（词、变体、域名、链接、手机号、微信、QQ、Telegram、内容指纹、账号），以及它的来源、证据、
类型、置信度、有效期、审核状态和变更历史。

原则：
- 命中资产 ≠ 违规。资产只产出特征（asset_hits / asset_block / asset_exempt），由规则和复核决定怎么用。
- 只有 status=approved 且未过期的资产参与匹配。LLM 建议的资产（source=llm）一律先进 pending，必须人工审核。
- 词条可以带「排除上下文」（正则）：命中词但上下文符合排除条件时不算命中（如「诈骗」出现在「防诈骗提醒」里）。
- 每次修改写 risk_asset_history；命中写 asset_hits，按案件最终结论算每个资产的精确率。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re

from . import db
from . import textnorm as tn

TYPES = ("word", "domain", "url", "phone", "wechat", "qq", "telegram", "fingerprint", "account", "id_card")
LISTS = ("block", "watch", "exempt", "normal")   # 黑名单 | 观察名单 | 豁免 | 正常实体（如官方域名、正常品牌词）
SOURCES = ("manual", "staff_case", "import", "llm", "system")
STATUSES = ("pending", "approved", "rejected", "expired", "disabled")
# V2 No.006 资产生命周期（展示口径）：候选 → 自动校验 → 人工审核 → 分级生效
#   pending = 候选 Candidate；approved + watch = 观察 Watch；approved + block/exempt/normal = 生效 Active；
#   expired = 过期 Expired；rejected / disabled = 停用 Disabled
STAGE_CN = {"candidate": "候选", "watch": "观察", "active": "生效", "expired": "过期", "disabled": "停用"}
APPEAL_REVIEW_AT = 2   # 同一资产命中的案件被申诉撤销达到这个次数 → 标记需要复核

SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_assets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT, value TEXT, norm_value TEXT, list TEXT DEFAULT 'watch',
  category TEXT DEFAULT '',          -- 风险类别：marketing/fraud/insult/porn/privacy/...（词条用来归入 lex_*）
  scenes TEXT DEFAULT '[]',          -- 适用场景，空 = 全部
  variants TEXT DEFAULT '[]',        -- 变体写法（词条）
  exclude_context TEXT DEFAULT '',   -- 排除上下文正则
  source TEXT DEFAULT 'manual', evidence TEXT DEFAULT '', confidence REAL DEFAULT 0.5,
  status TEXT DEFAULT 'pending', version INTEGER DEFAULT 1,
  created_by TEXT, reviewed_by TEXT DEFAULT '', created_at TEXT, updated_at TEXT, expires_at TEXT DEFAULT '',
  hits INTEGER DEFAULT 0, last_hit_at TEXT DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_asset ON risk_assets(type, norm_value, list);
CREATE TABLE IF NOT EXISTS risk_asset_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id INTEGER, version INTEGER, body TEXT, actor TEXT, note TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS asset_hits (
  id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id INTEGER, case_id INTEGER, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_asset_hits_asset ON asset_hits(asset_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()
db.add_columns("risk_assets", {"verify": "TEXT DEFAULT '{}'", "appeal_reversals": "INTEGER DEFAULT 0",
                               "needs_review": "INTEGER DEFAULT 0"})
# V2.1：platform_id='' 是公共风险资产（人工维护的通用词条/域名等，各平台共用）；其他值只对该平台生效。
# 旧数据里从案件学到的（staff_case）和指向具体账号/内容指纹的资产属于默认平台。
_had_platform = "platform_id" in {r["name"] for r in db.q("PRAGMA table_info(risk_assets)")}
db.add_columns("risk_assets", {"platform_id": "TEXT DEFAULT ''"})
if not _had_platform:
    db.x("UPDATE risk_assets SET platform_id='default' WHERE source='staff_case' OR type IN ('account','fingerprint')")
db.x("DROP INDEX IF EXISTS uq_asset")
db.x("CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_p ON risk_assets(type, norm_value, list, platform_id)")

JSON_COLS = ("scenes", "variants")
# 关键字段：改了必须重新审核（另一个人）。evidence / confidence 只是说明，可以直接改
KEY_FIELDS = ("value", "list", "category", "scenes", "variants", "exclude_context", "expires_at")


def norm_value(typ: str, v: str) -> str:
    v = (v or "").strip()
    if typ == "word":
        return tn.normalize(v).lower()
    if typ in ("domain", "url"):
        m = tn.URL_RE.search(v)
        return tn.normalize_url(m.group(1), (m.group(2) or "") if typ == "url" else "") if m else v.lower()
    if typ in ("phone", "id_card"):
        return re.sub(r"\D", "", tn.digits_view(v)) + ("X" if typ == "id_card" and v[-1:] in "xX" else "")
    if typ in ("wechat", "telegram", "account"):
        return v.lower()
    return v


def stage(a: dict) -> str:
    if a["status"] == "pending":
        return "candidate"
    if a["status"] == "approved":
        return "watch" if a["list"] == "watch" else "active"
    if a["status"] == "expired":
        return "expired"
    return "disabled"


def _row(r: dict | None) -> dict | None:
    if r:
        for k in JSON_COLS:
            r[k] = json.loads(r[k] or "[]")
        if "verify" in r:
            r["verify"] = json.loads(r["verify"] or "{}")
            if r["platform_id"] and r["verify"] and r["verify"].get("platform_id") != r["platform_id"]:
                r["verify"] = {"needs_recheck": True}
        r["stage"] = stage(r)
        r["stage_cn"] = STAGE_CN[r["stage"]]
    return r


def get(aid: int) -> dict | None:
    return _row(db.one("SELECT * FROM risk_assets WHERE id=?", (aid,)))


def _history(aid: int, actor: str, note: str):
    a = get(aid)
    db.x("INSERT INTO risk_asset_history(asset_id,version,body,actor,note,created_at) VALUES(?,?,?,?,?,?)",
         (aid, a["version"], json.dumps(a, ensure_ascii=False), actor, note, db.now()))


def history(aid: int) -> list[dict]:
    rows = db.q("SELECT * FROM risk_asset_history WHERE asset_id=? ORDER BY id DESC", (aid,))
    for r in rows:
        r["body"] = json.loads(r["body"])
    return rows


def _validate(d: dict):
    if d.get("type") not in TYPES:
        raise ValueError(f"type 只能是 {'/'.join(TYPES)}")
    if d.get("list", "watch") not in LISTS:
        raise ValueError(f"list 只能是 {'/'.join(LISTS)}")
    if d.get("source", "manual") not in SOURCES:
        raise ValueError("source 不合法")
    if not (d.get("value") or "").strip():
        raise ValueError("value 不能为空")
    c = d.get("confidence", 0.5)
    if not isinstance(c, (int, float)) or not 0 <= c <= 1:
        raise ValueError("confidence 必须在 0~1")
    if d.get("exclude_context"):
        re.compile(d["exclude_context"])
    if d["type"] == "word" and len(norm_value("word", d["value"])) < 2:
        raise ValueError("词条至少 2 个字（单字误伤太大）")


def add(d: dict, actor: str, note: str = "") -> dict:
    """新增资产。LLM 来源强制 pending；人工新增默认 pending，传 approve=True 且是 admin 才直接生效（由接口层控制）。"""
    _validate(d)
    nv = norm_value(d["type"], d["value"])
    lst = d.get("list", "watch")
    pid = d.get("platform_id") or ""
    if d.get("source") == "staff_case" and not pid:
        raise ValueError("从案件学到的资产必须属于案件所在平台")
    old = db.one("SELECT id FROM risk_assets WHERE type=? AND norm_value=? AND list=? AND platform_id=?", (d["type"], nv, lst, pid))
    if old:
        raise ValueError(f"已存在相同资产（#{old['id']}）")
    status = "pending" if d.get("source") == "llm" or not d.get("approve") else "approved"
    now = db.now()
    aid = db.x("""INSERT INTO risk_assets(type,value,norm_value,list,category,scenes,variants,exclude_context,source,evidence,
                  confidence,status,created_by,reviewed_by,created_at,updated_at,expires_at,platform_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (d["type"], d["value"].strip(), nv, lst, d.get("category", ""), json.dumps(d.get("scenes") or [], ensure_ascii=False),
                json.dumps(d.get("variants") or [], ensure_ascii=False), d.get("exclude_context", ""), d.get("source", "manual"),
                d.get("evidence", ""), float(d.get("confidence", 0.5)), status, actor, actor if status == "approved" else "",
                now, now, d.get("expires_at", ""), pid))
    _history(aid, actor, note or "新增")
    v = verify(aid)
    if status == "approved" and not v["ok"]:   # 管理员直接生效也要先过自动校验
        db.x("UPDATE risk_assets SET status='pending', reviewed_by='', updated_at=? WHERE id=?", (db.now(), aid))
        _history(aid, "system", "自动校验未通过，转为候选待审核：" + "；".join(v["blocking"]))
    return get(aid)


def update(aid: int, changes: dict, actor: str, note: str = "") -> dict:
    with db.transaction():
        return _update(aid, changes, actor, note)


def _update(aid: int, changes: dict, actor: str, note: str) -> dict:
    a = get(aid)
    if not a:
        raise ValueError("资产不存在")
    allowed = ("value", "list", "category", "scenes", "variants", "exclude_context", "evidence", "confidence", "expires_at")
    new = {**a, **{k: v for k, v in changes.items() if k in allowed}}
    _validate(new)
    # V1.1：任何影响「匹配什么、算什么风险、在哪生效、生效多久」的字段改动都要重新审核
    need_review = a["status"] == "approved" and any(k in changes and changes[k] != a[k] for k in KEY_FIELDS)
    db.x("""UPDATE risk_assets SET value=?,norm_value=?,list=?,category=?,scenes=?,variants=?,exclude_context=?,evidence=?,confidence=?,
            expires_at=?,version=version+1,updated_at=?,status=? WHERE id=?""",
         (new["value"], norm_value(new["type"], new["value"]), new["list"], new["category"], json.dumps(new["scenes"], ensure_ascii=False),
          json.dumps(new["variants"], ensure_ascii=False), new["exclude_context"], new["evidence"], float(new["confidence"]),
          new["expires_at"], db.now(), "pending" if need_review else a["status"], aid))
    _history(aid, actor, note or ("修改，需重新审核" if need_review else "修改"))
    return get(aid)


def review(aid: int, approve: bool, actor: str, note: str = "", can=None) -> dict:
    """can(perm) 由接口层传入：黑名单资产生效要求 assets.activate（分级生效）。"""
    with db.transaction():
        return _review(aid, approve, actor, note, can)


def _review(aid: int, approve: bool, actor: str, note: str, can=None) -> dict:
    a = get(aid)
    if not a:
        raise ValueError("资产不存在")
    if a["status"] != "pending":
        raise ValueError("只有待审核的资产可以审核")
    if a["created_by"] == actor and a["source"] == "llm":
        raise ValueError("LLM 建议需要另一位人工审核")
    # V1.1：审核人不能是创建人，也不能是最近一次修改的人（数据层强制，接口之外也绕不过去）
    last = history(aid)
    key_editor = next((new["actor"] for new, old in zip(last, last[1:])
                       if any(new["body"].get(k) != old["body"].get(k) for k in KEY_FIELDS)), a["created_by"])
    if actor in {a["created_by"], key_editor} or (last and last[0]["actor"] == actor):
        raise ValueError("不能审核自己创建或最近修改的资产")
    if approve:
        v = verify(aid)
        if not v["ok"]:
            raise ValueError("自动校验未通过，不能生效：" + "；".join(v["blocking"]))
        if a["list"] == "block" and can is not None and not can("assets.activate"):
            raise PermissionError("黑名单资产生效需要权限 assets.activate（治理负责人 / 管理员）")
    db.x("UPDATE risk_assets SET status=?, reviewed_by=?, needs_review=0, updated_at=? WHERE id=?",
         ("approved" if approve else "rejected", actor, db.now(), aid))
    _history(aid, actor, ("通过" if approve else "驳回") + (f"：{note}" if note else ""))
    return get(aid)


def rollback(aid: int, version: int, actor: str) -> dict:
    h = next((x for x in history(aid) if x["version"] == version), None)
    if not h:
        raise ValueError("没有这个版本")
    b = h["body"]
    return update(aid, {k: b[k] for k in ("value", "list", "category", "scenes", "variants", "exclude_context", "evidence",
                                          "confidence", "expires_at")}, actor, f"回滚到 v{version}")


def expire(now: str | None = None) -> int:
    now = now or db.now()
    rows = db.q("SELECT id FROM risk_assets WHERE status='approved' AND expires_at!='' AND expires_at<?", (now,))
    for r in rows:
        db.x("UPDATE risk_assets SET status='expired', updated_at=? WHERE id=?", (now, r["id"]))
        _history(r["id"], "system", "到期失效")
    return len(rows)


def listing(type_: str = "", list_: str = "", status: str = "", q: str = "", limit: int = 500, platform: str = "") -> list[dict]:
    sql, args = "SELECT * FROM risk_assets WHERE 1=1", []
    if platform:
        sql += " AND platform_id=?"
        args.append("" if platform == "public" else platform)
    for col, v in (("type", type_), ("list", list_), ("status", status)):
        if v:
            sql += f" AND {col}=?"
            args.append(v)
    if q:
        sql += " AND (value LIKE ? OR evidence LIKE ?)"
        args += [f"%{q}%", f"%{q}%"]
    return [_row(r) for r in db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))]


# ---------------- 匹配 ----------------
_cache: dict = {"key": None, "rows": []}


def _active(now: str) -> list[dict]:
    r = db.one("SELECT MAX(updated_at) m, COUNT(*) n, SUM(version) v, SUM(status='approved') a FROM risk_assets")
    key = (r["m"], r["n"], r["v"], r["a"], now[:13])
    if _cache["key"] != key:
        _cache["rows"] = [_row(r) for r in db.q("SELECT * FROM risk_assets WHERE status='approved' AND (expires_at='' OR expires_at>=?)", (now,))]
        _cache["key"] = key
    return _cache["rows"]


def match(text: str, entities: dict | None = None, account: str = "", scene: str = "", content_hash: str = "",
          simhash: str = "", now: str | None = None, platform: str = "default") -> list[dict]:
    """返回命中的资产（不写库）。entities = textnorm.extract_entities 的结果。只用公共资产和本平台资产（V2.1）。"""
    now = now or db.now()
    ents = entities if entities is not None else tn.extract_entities(text)
    norm = tn.normalize(text or "").lower()
    out = []
    for a in _active(now):
        if (a.get("platform_id") or "") not in ("", platform):
            continue
        if a["scenes"] and scene and scene not in a["scenes"]:
            continue
        hit = _hit(a, norm, ents, account, content_hash, simhash)
        if hit:
            out.append({"id": a["id"], "type": a["type"], "value": a["value"], "list": a["list"], "category": a["category"],
                        "confidence": a["confidence"], "source": a["source"]})
    return out


def _hit(a: dict, norm: str, ents: dict, account: str, content_hash: str, simhash: str):
    t, v = a["type"], a["norm_value"]
    hit = None
    if t == "word":
        for w in [v] + [tn.normalize(x).lower() for x in a["variants"]]:
            i = norm.find(w)
            if w and i >= 0:
                ctx = norm[max(0, i - 12): i + len(w) + 12]
                if a["exclude_context"] and re.search(a["exclude_context"], ctx):
                    continue
                hit = w
                break
    elif t in ("domain", "url"):
        vals = ents.get("domain" if t == "domain" else "url", [])
        hit = next((x for x in vals if x == v or x.endswith("." + v) or (t == "url" and x.startswith(v))), None)
    elif t in ("phone", "wechat", "qq", "telegram", "id_card"):
        key = {"id_card": "id_card"}.get(t, t)
        hit = next((x for x in ents.get(key, []) if x.lower() == v), None)
    elif t == "account":
        hit = account if account and account.lower() == v else None
    elif t == "fingerprint":
        if v == content_hash or (simhash and len(v) == 16 and _sim_close(v, simhash)):
            hit = v
    return hit


def _sim_close(a: str, b: str, d: int = 3) -> bool:
    try:
        return tn.hamming(int(a, 16), int(b, 16)) <= d
    except ValueError:
        return False


def record_hits(case_id: int, hits: list[dict]):
    now = db.now()
    for h in hits:
        db.x("INSERT INTO asset_hits(asset_id,case_id,created_at) VALUES(?,?,?)", (h["id"], case_id, now))
        db.xc("UPDATE risk_assets SET hits=hits+1, last_hit_at=? WHERE id=?", (now, h["id"]))


def stats(aid: int | None = None) -> list[dict]:
    """每个资产命中后，案件最终（人工定案）结论里违规的占比 = 精确率。"""
    sql = """SELECT h.asset_id, c.status, c.decided_by FROM asset_hits h JOIN cases c ON c.id=h.case_id"""
    agg: dict = {}
    for r in db.q(sql + (" WHERE h.asset_id=?" if aid else ""), (aid,) if aid else ()):
        s = agg.setdefault(r["asset_id"], {"asset_id": r["asset_id"], "hits": 0, "reviewed": 0, "violation": 0})
        s["hits"] += 1
        if (r["decided_by"] or "").startswith("staff:") and r["status"] in ("executed", "dismissed", "upheld", "revoked"):
            s["reviewed"] += 1
            s["violation"] += r["status"] in ("executed", "upheld")
    for s in agg.values():
        s["precision"] = round(s["violation"] / s["reviewed"], 3) if s["reviewed"] else None
    return sorted(agg.values(), key=lambda x: -x["hits"])


# ---------------- V2 No.006：自动校验、停用 / 启用、申诉反馈 ----------------
def verify(aid: int, sample: int = 3000) -> dict:
    """候选资产的自动校验（不改状态，结果写入 verify 列）：
    - 与相反名单冲突（黑名单值同时在豁免 / 正常实体里生效）→ 阻断；
    - 在近期帖子里的命中面（太广说明会误伤）；
    - 在审核员定案的历史案件上的表现：命中案件里人工判违规 / 不违规的数量。黑名单的人工误伤率过高 → 阻断。"""
    from . import community as cm  # noqa: F401  （确保社区表已建）
    a = get(aid)
    if not a:
        raise ValueError("资产不存在")
    blocking, warnings = [], []
    pid = a["platform_id"]
    opposite = ("exempt", "normal") if a["list"] in ("block", "watch") else ("block",)
    clash_scope, clash_args = (" AND platform_id IN ('', ?)", (pid,)) if pid else ("", ())
    clash = db.one(f"SELECT id, list FROM risk_assets WHERE type=? AND norm_value=? AND status='approved' AND list IN "
                   f"({','.join('?' * len(opposite))}) AND id!=?" + clash_scope,
                   (a["type"], a["norm_value"], *opposite, aid, *clash_args))
    if clash:
        (blocking if a["list"] == "block" else warnings).append(f"与已生效的{clash['list']}名单资产 #{clash['id']} 冲突")
    post_scope, scope_args = (" WHERE platform_id=?", (pid,)) if pid else ("", ())
    posts = db.q("SELECT id, author, content FROM c_posts" + post_scope + " ORDER BY created_at DESC LIMIT ?",
                 (*scope_args, sample))
    n_hit = 0
    for p in posts:
        text = p["content"] or ""
        if _hit(a, tn.normalize(text).lower(), tn.extract_entities(text), p["author"], "", ""):
            n_hit += 1
    rate = round(n_hit / len(posts), 4) if posts else 0.0
    if posts and rate > 0.05:
        (blocking if a["list"] == "block" else warnings).append(f"命中面过广：近期 {len(posts)} 条帖子里命中 {n_hit} 条（{rate:.1%}）")
    tp = fp = 0
    case_scope = " AND c.platform_id=?" if pid else ""
    for c in db.q("""SELECT c.status, c.decided_by, p.content, p.author FROM cases c
                     JOIN c_posts p ON p.id=c.target_id AND p.platform_id=c.platform_id
                     WHERE c.decided_by LIKE 'staff:%' AND c.status IN ('executed','upheld','dismissed','revoked')
                     """ + case_scope + " ORDER BY c.id DESC LIMIT ?", (*scope_args, sample)):
        text = c["content"] or ""
        if _hit(a, tn.normalize(text).lower(), tn.extract_entities(text), c["author"], "", ""):
            if c["status"] in ("executed", "upheld"):
                tp += 1
            else:
                fp += 1
    if a["list"] == "block" and tp + fp >= 3 and fp / (tp + fp) > 0.3:
        blocking.append(f"历史人工定案里命中 {tp + fp} 案，其中 {fp} 案不违规（误伤率 {fp / (tp + fp):.0%}）")
    if a["list"] == "block" and float(a["confidence"]) < 0.6:
        warnings.append("黑名单资产置信度低于 0.6，建议先放观察名单")
    res = {"platform_id": pid, "ok": not blocking, "blocking": blocking, "warnings": warnings,
           "posts_scanned": len(posts), "posts_hit": n_hit,
           "hit_rate": rate, "staff_cases": {"violation": tp, "no_violation": fp}, "at": db.now()}
    db.x("UPDATE risk_assets SET verify=? WHERE id=?", (json.dumps(res, ensure_ascii=False), aid))
    return res


def disable(aid: int, actor: str, reason: str) -> dict:
    """停用（可恢复）：立即不参与匹配。"""
    a = get(aid)
    if not a or a["status"] not in ("approved", "pending", "expired"):
        raise ValueError("只有候选、生效或过期的资产可以停用")
    if not (reason or "").strip():
        raise ValueError("停用必须写明原因")
    db.x("UPDATE risk_assets SET status='disabled', updated_at=? WHERE id=?", (db.now(), aid))
    _history(aid, actor, f"停用：{reason[:200]}")
    return get(aid)


def enable(aid: int, actor: str, reason: str = "") -> dict:
    """重新启用：回到候选，需要另一人审核才能再次生效。"""
    a = get(aid)
    if not a or a["status"] not in ("disabled", "rejected", "expired"):
        raise ValueError("只有停用、驳回或过期的资产可以重新启用")
    db.x("UPDATE risk_assets SET status='pending', reviewed_by='', updated_at=? WHERE id=?", (db.now(), aid))
    _history(aid, actor, "重新启用，转为候选待审核" + (f"：{reason[:200]}" if reason else ""))
    verify(aid)
    return get(aid)


def appeal_feedback(case_id: int, actor: str) -> list[int]:
    """申诉成立撤销处罚后调用：给该案命中过的资产记一次「申诉撤销」，达到 APPEAL_REVIEW_AT 次标记需要复核。
    只做标记与提醒，不自动改名单（停用需要人工决定）。"""
    flagged = []
    for r in db.q("SELECT DISTINCT asset_id FROM asset_hits WHERE case_id=?", (case_id,)):
        db.x("UPDATE risk_assets SET appeal_reversals=appeal_reversals+1, updated_at=? WHERE id=?", (db.now(), r["asset_id"]))
        a = get(r["asset_id"])
        if not a:
            continue
        note = f"命中的案件 #{case_id} 申诉成立被撤销（累计 {a['appeal_reversals']} 次）"
        if a["appeal_reversals"] >= APPEAL_REVIEW_AT and not a["needs_review"]:
            db.x("UPDATE risk_assets SET needs_review=1 WHERE id=?", (a["id"],))
            note += "，已标记需要复核"
            flagged.append(a["id"])
        _history(a["id"], actor, note)
    return flagged


# ---------------- 导入导出 ----------------
FIELDS = ("type", "value", "list", "category", "scenes", "variants", "exclude_context", "source", "evidence", "confidence", "expires_at")
_CSV_ESCAPED_FIELDS = "_escaped_text"
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "＝", "＋", "－", "＠")


def _csv_row(row: dict) -> dict:
    fields = {**row, "scenes": "|".join(row["scenes"]), "variants": "|".join(row["variants"])}
    escaped = []
    for key, value in fields.items():
        if isinstance(value, str) and (value.startswith(_CSV_FORMULA_PREFIXES)
                                      or value.lstrip().startswith(_CSV_FORMULA_PREFIXES)):
            fields[key] = "'" + value
            escaped.append(key)
    fields[_CSV_ESCAPED_FIELDS] = "|".join(escaped)
    return fields


def export(fmt: str = "json", platform: str = "") -> str:
    rows = [{k: a[k] for k in FIELDS + ("status", "version")} for a in listing(limit=100000, platform=platform)]
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=[*FIELDS, "status", "version", _CSV_ESCAPED_FIELDS])
        w.writeheader()
        for r in rows:
            w.writerow(_csv_row(r))
        return buf.getvalue()
    return json.dumps(rows, ensure_ascii=False, indent=1)


def import_(data: str, fmt: str, actor: str) -> dict:
    """导入一律进 pending（source=import），逐条校验；重复的跳过。"""
    if fmt == "csv":
        rows = list(csv.DictReader(io.StringIO(data)))
        for r in rows:
            for key in (r.get(_CSV_ESCAPED_FIELDS) or "").split("|"):
                if key in FIELDS and (r.get(key) or "").startswith("'"):
                    r[key] = r[key][1:]
            r["scenes"] = [x for x in (r.get("scenes") or "").split("|") if x]
            r["variants"] = [x for x in (r.get("variants") or "").split("|") if x]
            r["confidence"] = float(r.get("confidence") or 0.5)
    else:
        rows = json.loads(data)
    ok, skipped, errors = 0, 0, []
    for i, r in enumerate(rows):
        try:
            add({**{k: r.get(k) for k in FIELDS if r.get(k) not in (None, "")}, "source": "import", "approve": False}, actor, "批量导入")
            ok += 1
        except ValueError as e:
            if "已存在" in str(e):
                skipped += 1
            else:
                errors.append(f"第 {i + 1} 条：{e}")
    return {"imported": ok, "skipped": skipped, "errors": errors[:50]}


def suggest_from_llm(items: list[dict], actor: str = "llm") -> list[dict]:
    """LLM 建议的新词/新变体：只进待审核队列，绝不直接生效。"""
    out = []
    for it in items:
        try:
            out.append(add({**it, "source": "llm", "approve": False, "confidence": min(float(it.get("confidence", 0.3)), 0.5)},
                           actor, "LLM 建议，待人工审核"))
        except ValueError:
            continue
    return out


def lexicon_by_category(now: str | None = None) -> dict[str, list[dict]]:
    out: dict = {}
    for a in _active(now or db.now()):
        if a["type"] == "word" and a["list"] in ("block", "watch") and a["category"]:
            out.setdefault(a["category"], []).append(a)
    return out


def days_from_now(d: int) -> str:
    return (dt.datetime.now() + dt.timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")
