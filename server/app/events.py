"""V2 No.001：统一风险事件中心（主动治理 + 被动治理）。

所有风险线索都落成风险事件 risk_events：
- 被动（passive）：用户举报、申诉（来自 cases，sync_cases() 幂等同步，不改举报主流程）、人工提交的风险事件；
- 主动（active）：巡检 patrol() 发现的发帖量异常、跨账号近似重复内容簇、有效风险资产命中的新内容。

事件有统一字段：编号、来源模式、来源、涉及对象、事件时间、证据、风险标签、状态、关联案件、处理记录。
支持检索、合并（merge）、关联案件（link）、关闭（close）。

边界：主动发现只生成事件，不自动建案、不处罚。要处理时由人工「转为案件」或后续工作流决定，处罚仍走统一安全闸门。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json

from . import db

MODES = ("active", "passive")
STATUSES = ("open", "linked", "merged", "closed")
SOURCES = {"report": "用户举报", "appeal": "处罚申诉", "manual": "人工提交", "burst": "发帖量异常", "cluster": "跨账号近似重复",
           "asset_patrol": "风险资产巡检", "evidence": "举报补充证据", "execution": "执行结果异常", "plan_b_alert": "方案 B 异常预警"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, no TEXT UNIQUE, mode TEXT, source TEXT, fingerprint TEXT UNIQUE,
  subject_type TEXT, subject_id TEXT, occurred_at TEXT, evidence TEXT DEFAULT '{}', labels TEXT DEFAULT '[]',
  severity TEXT DEFAULT 'normal', status TEXT DEFAULT 'open', case_id INTEGER, merged_into INTEGER,
  created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_status ON risk_events(status, mode);
CREATE INDEX IF NOT EXISTS idx_events_subject ON risk_events(subject_type, subject_id);
CREATE INDEX IF NOT EXISTS idx_events_case ON risk_events(case_id);
CREATE TABLE IF NOT EXISTS risk_event_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER, actor TEXT, action TEXT, detail TEXT, created_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()
db.add_columns("risk_events", {"platform_id": "TEXT DEFAULT 'default'"})


def _log(eid: int, actor: str, action: str, detail=None):
    db.x("INSERT INTO risk_event_logs(event_id,actor,action,detail,created_at) VALUES(?,?,?,?,?)",
         (eid, actor, action, json.dumps(detail or {}, ensure_ascii=False, default=str), db.now()))


def _row(r):
    if r:
        r["evidence"], r["labels"] = json.loads(r["evidence"] or "{}"), json.loads(r["labels"] or "[]")
    return r


def add(mode: str, source: str, subject_type: str, subject_id: str, evidence: dict, actor: str, labels: list | None = None,
        severity: str = "normal", occurred_at: str = "", case_id: int | None = None, fingerprint: str = "",
        platform: str = "") -> dict | None:
    """新建事件。fingerprint 相同的事件只记一次（返回 None 表示已存在）。"""
    if mode not in MODES or source not in SOURCES:
        raise ValueError("事件来源不合法")
    if severity not in ("low", "normal", "high"):
        raise ValueError("严重程度只能是 low / normal / high")
    fp = fingerprint or hashlib.sha1(f"{source}|{subject_type}|{subject_id}|{json.dumps(evidence, sort_keys=True, default=str)}"
                                     .encode()).hexdigest()
    if db.one("SELECT 1 FROM risk_events WHERE fingerprint=?", (fp,)):
        return None
    if case_id:  # 事件平台以关联案件为准
        platform = (db.one("SELECT platform_id FROM cases WHERE id=?", (case_id,)) or {}).get("platform_id") or platform
    if not platform:
        from . import platforms
        platform = platforms.platform_of_ns(str(subject_id).split(",")[0])
    with db.transaction():
        n = db.one("SELECT COUNT(*) n FROM risk_events")["n"] + 1
        no = dt.datetime.now().strftime("EV%y%m%d") + f"{n:05d}"
        eid = db.x("""INSERT INTO risk_events(no,mode,source,fingerprint,subject_type,subject_id,occurred_at,evidence,labels,severity,
                      status,case_id,created_by,created_at,updated_at,platform_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (no, mode, source, fp, subject_type, str(subject_id)[:80], occurred_at or db.now(),
                    json.dumps(evidence, ensure_ascii=False, default=str), json.dumps(labels or [], ensure_ascii=False), severity,
                    "linked" if case_id else "open", case_id, actor, db.now(), db.now(), platform))
        _log(eid, actor, "创建", {"source": source})
    return get(eid)


def get(eid: int) -> dict | None:
    return _row(db.one("SELECT * FROM risk_events WHERE id=?", (eid,)))


def logs(eid: int) -> list[dict]:
    return db.q("SELECT * FROM risk_event_logs WHERE event_id=? ORDER BY id", (eid,))


def search(mode: str = "", source: str = "", status: str = "", subject: str = "", q: str = "", limit: int = 200,
           platform: str = "") -> list[dict]:
    conds, args = [], []
    for col, v in (("mode", mode), ("source", source), ("status", status), ("platform_id", platform)):
        if v:
            conds.append(f"{col}=?")
            args.append(v)
    if subject:
        conds.append("subject_id=?")
        args.append(subject)
    if q:
        conds.append("(no LIKE ? OR evidence LIKE ?)")
        args += [f"%{q}%", f"%{q}%"]
    sql = "SELECT * FROM risk_events" + (" WHERE " + " AND ".join(conds) if conds else "") + " ORDER BY id DESC LIMIT ?"
    return [_row(r) for r in db.q(sql, (*args, limit))]


def link(eid: int, case_id: int, actor: str) -> dict:
    e = get(eid)
    if not e or e["status"] in ("merged", "closed"):
        raise ValueError("事件不存在或已合并/关闭")
    c = db.one("SELECT platform_id FROM cases WHERE id=?", (case_id,))
    if not c:
        raise ValueError("案件不存在")
    if c["platform_id"] != e.get("platform_id", "default"):
        raise ValueError("事件和案件属于不同业务平台，不能关联")
    db.x("UPDATE risk_events SET case_id=?, status='linked', updated_at=? WHERE id=?", (case_id, db.now(), eid))
    _log(eid, actor, "关联案件", {"case_id": case_id})
    return get(eid)


def merge(eid: int, into: int, actor: str) -> dict:
    """把重复事件并入另一个事件（证据保留，状态 merged）。"""
    e, t = get(eid), get(into)
    if not e or not t or eid == into:
        raise ValueError("事件不存在")
    if e["status"] == "merged" or t["status"] == "merged":
        raise ValueError("已合并的事件不能再合并")
    if e.get("platform_id", "default") != t.get("platform_id", "default"):
        raise ValueError("不同业务平台的事件不能合并")
    db.x("UPDATE risk_events SET status='merged', merged_into=?, updated_at=? WHERE id=?", (into, db.now(), eid))
    _log(eid, actor, "合并到", {"into": t["no"]})
    _log(into, actor, "并入事件", {"from": e["no"]})
    return get(eid)


def close(eid: int, actor: str, reason: str) -> dict:
    e = get(eid)
    if not e or e["status"] in ("merged", "closed"):
        raise ValueError("事件不存在或已合并/关闭")
    if not reason.strip():
        raise ValueError("关闭事件必须写明原因")
    db.x("UPDATE risk_events SET status='closed', updated_at=? WHERE id=?", (db.now(), eid))
    _log(eid, actor, "关闭", {"reason": reason[:300]})
    return get(eid)


def sync_cases(limit: int = 5000) -> int:
    """把还没有事件的举报 / 申诉同步成被动事件（幂等）。"""
    n = 0
    for c in db.q("""SELECT c.id, c.no, c.kind, c.target_kind, c.target_id, c.accused, c.scenario, c.created_at, c.parent_case
                     FROM cases c WHERE NOT EXISTS (SELECT 1 FROM risk_events e WHERE e.fingerprint = 'case:' || c.id)
                     ORDER BY c.id LIMIT ?""", (limit,)):
        src = "appeal" if c["kind"] == "appeal" else "report"
        subj_type = {"content": "content", "message": "message"}.get(c["target_kind"], "user")
        ev = add("passive", src, subj_type, c["target_id"] or c["accused"],
                 {"case_no": c["no"], "accused": c["accused"], "parent_case": c["parent_case"]}, "system:sync",
                 labels=[c["scenario"]] if c["scenario"] else [], occurred_at=c["created_at"], case_id=c["id"],
                 fingerprint=f"case:{c['id']}")
        n += bool(ev)
    return n


def patrol(actor: str = "system:patrol", hours: int = 24) -> dict:
    """主动巡检：发帖量异常、跨账号近似重复簇、新内容命中有效风险资产。只生成事件。"""
    from . import assets, ml
    out = {"burst": 0, "cluster": 0, "asset_patrol": 0}
    day = dt.datetime.now().strftime("%Y-%m-%d")
    # V2.1：逐个平台巡检，发帖量基线、近似重复簇、风险资产都只在同一平台内计算，不跨平台关联
    for pid in [r["platform_id"] for r in db.q("SELECT DISTINCT platform_id FROM c_posts")]:
        for a in ml.burst_anomalies(hours, platform=pid):
            if add("active", "burst", "user", a["user"], {"posts": a["posts"], "z": round(a["z"], 2), "window_h": hours}, actor,
                   labels=["spam"], fingerprint=f"burst:{a['user']}:{day}", platform=pid):
                out["burst"] += 1
        for c in ml.simhash_clusters(max(hours, 72), platform=pid):
            key = hashlib.sha1(",".join(sorted(c["posts"])).encode()).hexdigest()[:16]
            if add("active", "cluster", "cluster", ",".join(c["accounts"][:5]), c, actor, labels=["spam"],
                   severity="high" if len(c["accounts"]) >= 5 else "normal", fingerprint=f"cluster:{key}", platform=pid):
                out["cluster"] += 1
        since = (dt.datetime.now() - dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        for p in db.q("SELECT id, author, content, created_at FROM c_posts WHERE created_at>=? AND hidden=0 AND platform_id=? LIMIT 5000",
                      (since, pid)):
            hits = [h for h in assets.match(p["content"] or "", account=p["author"], platform=pid) if h["list"] == "block"]
            if hits:
                if add("active", "asset_patrol", "content", p["id"], {"author": p["author"], "hits": hits[:5]}, actor,
                       labels=sorted({h["category"] for h in hits if h.get("category")}), occurred_at=p["created_at"],
                       fingerprint=f"asset:{p['id']}:{','.join(str(h['id']) for h in hits)}", platform=pid):
                    out["asset_patrol"] += 1
    return out


def stats() -> dict:
    rows = db.q("SELECT mode, source, status, COUNT(*) n FROM risk_events GROUP BY mode, source, status")
    out: dict = {"by_mode": {}, "by_source": {}, "by_status": {}}
    for r in rows:
        for k, v in (("by_mode", r["mode"]), ("by_source", r["source"]), ("by_status", r["status"])):
            out[k][v] = out[k].get(v, 0) + r["n"]
    return out
