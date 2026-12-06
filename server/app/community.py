"""社区数据接口（模拟）。

研判 Agent 和规则引擎只通过这里的函数读写论坛数据。正式接入时，把这些函数换成调用你论坛的真实接口即可，
上层的规则引擎和 Agent 不用改。
"""
from __future__ import annotations

import datetime as dt
import json
import re

from . import config, db

SCHEMA = """
CREATE TABLE IF NOT EXISTS c_users (
  username TEXT PRIMARY KEY, nickname TEXT, joined TEXT, level INTEGER,
  status TEXT DEFAULT 'normal',      -- normal | muted | banned
  mute_until TEXT DEFAULT '',
  credibility INTEGER DEFAULT 60,    -- 举报信用分 0-100
  reports_total INTEGER DEFAULT 0, reports_valid INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS c_posts (
  id TEXT PRIMARY KEY, kind TEXT, parent_id TEXT, author TEXT, board TEXT, title TEXT, content TEXT,
  created_at TEXT, hidden INTEGER DEFAULT 0, hidden_reason TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS c_post_edits (id INTEGER PRIMARY KEY AUTOINCREMENT, post_id TEXT, content TEXT, edited_at TEXT);
CREATE TABLE IF NOT EXISTS c_messages (id TEXT PRIMARY KEY, sender TEXT, receiver TEXT, content TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS c_violations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, rule TEXT, penalty TEXT, note TEXT,
  case_id INTEGER, created_at TEXT, revoked INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS c_notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, content TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS c_reporter_events (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, delta INTEGER, total_inc INTEGER,
  valid_inc INTEGER, case_id INTEGER, created_at TEXT);
CREATE INDEX IF NOT EXISTS idx_rep_ev ON c_reporter_events(user, created_at);
"""


def init():
    with db._lock:
        db._db.executescript(SCHEMA)
        db._db.commit()
    # V0.2：作者删除 ≠ 从未存在。deleted=1 表示作者/平台已删除，正文是否还留存看 content 是否为空
    db.add_columns("c_posts", {"deleted": "INTEGER DEFAULT 0", "deleted_at": "TEXT DEFAULT ''"})
    # V2.1：业务平台（租户）。其他平台的用户名、内容编号、私信编号都带「平台:」前缀（platforms.ns），按编号查询天然隔离；
    # platform_id 列用于按平台扫描（相似内容、实体扩散、巡检）和后台过滤。旧数据属于 default。
    for t in ("c_users", "c_posts", "c_messages", "c_violations", "c_notifications"):
        db.add_columns(t, {"platform_id": "TEXT DEFAULT 'default'"})
    db.x("CREATE INDEX IF NOT EXISTS idx_c_posts_platform ON c_posts(platform_id, created_at)")
    if db.one("SELECT COUNT(*) n FROM c_users")["n"]:
        return
    data = json.loads((config.SERVER_DIR / "mockdata" / "community.json").read_text(encoding="utf-8"))
    for u in data["users"]:
        db.x("INSERT INTO c_users(username,nickname,joined,level,credibility,reports_total,reports_valid) VALUES(?,?,?,?,?,?,?)",
             (u["username"], u["nickname"], u["joined"], u["level"], u["credibility"], u["reports_total"], u["reports_valid"]))
    for p in data["posts"]:
        db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
             (p["id"], p["kind"], p.get("parent_id", ""), p["author"], p["board"], p.get("title", ""), p["content"], p["created_at"]))
        for e in p.get("edits", []):
            db.x("INSERT INTO c_post_edits(post_id,content,edited_at) VALUES(?,?,?)", (p["id"], e["content"], e["edited_at"]))
    for m in data["messages"]:
        db.x("INSERT INTO c_messages(id,sender,receiver,content,created_at) VALUES(?,?,?,?,?)", (m["id"], m["sender"], m["receiver"], m["content"], m["created_at"]))
    for v in data["violations"]:
        db.x("INSERT INTO c_violations(user,rule,penalty,note,created_at) VALUES(?,?,?,?,?)",
             (v["user"], v["rule"], v["penalty"], v["note"], v["created_at"]))


# ---------------- 读 ----------------
def get_user(username: str) -> dict | None:
    u = db.one("SELECT * FROM c_users WHERE username=?", (username,))
    if u and u["status"] == "muted" and u["mute_until"] and u["mute_until"] < db.now():
        db.x("UPDATE c_users SET status='normal', mute_until='' WHERE username=?", (username,))
        u = db.one("SELECT * FROM c_users WHERE username=?", (username,))
    return u


def find_user(text: str, platform: str = "default") -> dict | None:
    """按用户名或昵称找人，只在本平台内找（V2.1）。"""
    from . import platforms
    text = (text or "").strip().lstrip("@")
    return db.one("SELECT * FROM c_users WHERE platform_id=? AND (username=? OR nickname=?)",
                  (platform, platforms.ns(platform, text), text))


def _norm_id(x: str) -> str:
    x = (x or "").strip()
    return x if ":" in x else x.upper()  # 默认平台的 P/C/M 编号大小写不敏感；其他平台编号原样保留


def get_content(cid: str) -> dict | None:
    """帖子或评论（含已隐藏的）。"""
    return db.one("SELECT * FROM c_posts WHERE id=?", (_norm_id(cid),))


def get_message(mid: str) -> dict | None:
    return db.one("SELECT * FROM c_messages WHERE id=?", (_norm_id(mid),))


def edit_history(cid: str) -> list[dict]:
    return db.q("SELECT content, edited_at FROM c_post_edits WHERE post_id=? ORDER BY id", (cid,))


def all_versions(cid: str) -> list[str]:
    """内容的所有历史版本 + 当前版本，用于核对证据（防止被举报后改帖销毁证据）。"""
    c = get_content(cid)
    if not c:
        return []
    return [e["content"] for e in edit_history(cid)] + [c["content"]]


def violations(username: str, include_revoked: bool = False) -> list[dict]:
    sql = "SELECT * FROM c_violations WHERE user=?" + ("" if include_revoked else " AND revoked=0") + " ORDER BY id"
    return db.q(sql, (username,))


def interactions(a: str, b: str, limit: int = 50) -> dict:
    """a 和 b 之间的互动：a 在 b 的帖子下的评论、b 在 a 帖子下的评论、双方私信。"""
    comments = db.q("""SELECT c.id, c.author, c.parent_id, c.content, c.created_at FROM c_posts c
                       JOIN c_posts p ON p.id=c.parent_id
                       WHERE c.kind='comment' AND ((c.author=? AND p.author=?) OR (c.author=? AND p.author=?))
                       ORDER BY c.created_at LIMIT ?""", (a, b, b, a, limit))
    msgs = db.q("""SELECT * FROM c_messages WHERE (sender=? AND receiver=?) OR (sender=? AND receiver=?)
                   ORDER BY created_at LIMIT ?""", (a, b, b, a, limit))
    return {"comments": comments, "messages": msgs}


def user_contents(username: str, limit: int = 20) -> list[dict]:
    return db.q("SELECT id, kind, parent_id, board, title, content, created_at, hidden FROM c_posts WHERE author=? ORDER BY created_at DESC LIMIT ?",
                (username, limit))


def _bigrams(t: str) -> set[str]:
    t = re.sub(r"\W", "", t)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def similar_contents(cid: str, threshold: float = 0.5) -> list[dict]:
    """找和这条内容高度相似的其他内容（版权/搬运判断用），返回相似度和发布时间。"""
    c = get_content(cid)
    if not c:
        return []
    a = _bigrams(c["content"])
    out = []
    for p in db.q("SELECT id, author, title, content, created_at FROM c_posts WHERE id!=? AND platform_id=?",
                  (c["id"], c.get("platform_id") or "default")):
        b = _bigrams(p["content"])
        if a and b:
            sim = len(a & b) / len(a | b)
            if sim >= threshold:
                out.append({**p, "similarity": round(sim, 2)})
    return sorted(out, key=lambda x: -x["similarity"])


def thread_items(cid: str) -> list[dict]:
    """内容所在的整个帖子：主帖 + 全部评论（含已隐藏、已删除的），按时间排序。"""
    c = get_content(cid)
    if not c:
        return []
    root = c["id"] if c["kind"] == "post" else c["parent_id"]
    return db.q("SELECT * FROM c_posts WHERE id=? OR parent_id=? ORDER BY created_at, id", (root, root))


def recent_posts_by(username: str, around: str, hours: int = 24) -> list[dict]:
    """某用户在某时间点前后 hours 小时内发的内容（批量刷屏判断用）。"""
    t = dt.datetime.strptime(around[:19], "%Y-%m-%d %H:%M:%S") if around else dt.datetime.now()
    lo = (t - dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    hi = (t + dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    return db.q("SELECT id, board, content, created_at FROM c_posts WHERE author=? AND created_at BETWEEN ? AND ?",
                (username, lo, hi))


def similarity(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    return len(x & y) / len(x | y) if x and y else (1.0 if a and a == b else 0.0)


# ---------------- 写（只给规则引擎执行层用） ----------------
def delete_content(cid: str, keep_text: bool = True):
    """作者删除（模拟）。keep_text=False 表示平台没有留存正文（硬删除）。"""
    db.x("UPDATE c_posts SET deleted=1, deleted_at=?" + ("" if keep_text else ", content=''") + " WHERE id=?",
         (db.now(), cid))


def hide_content(cid: str, reason: str):
    db.x("UPDATE c_posts SET hidden=1, hidden_reason=? WHERE id=?", (reason, cid))


def unhide_content(cid: str):
    db.x("UPDATE c_posts SET hidden=0, hidden_reason='' WHERE id=?", (cid,))


def set_status(username: str, status: str, days: int = 0):
    until = (dt.datetime.now() + dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S") if days else ""
    db.x("UPDATE c_users SET status=?, mute_until=? WHERE username=?", (status, until, username))


def add_violation(username: str, rule: str, penalty: str, note: str, case_id: int) -> int:
    from . import platforms
    return db.x("INSERT INTO c_violations(user,rule,penalty,note,case_id,created_at,platform_id) VALUES(?,?,?,?,?,?,?)",
                (username, rule, penalty, note, case_id, db.now(), platforms.platform_of_ns(username)))


# ---------------- 业务平台推送的数据（V2.1 P3，只写本平台命名空间） ----------------
def upsert_user(pid: str, ext: str, nickname: str = "", joined: str = "", level: int = 0) -> str:
    from . import platforms
    un = platforms.ns(pid, ext)
    db.x("""INSERT INTO c_users(username,nickname,joined,level,platform_id) VALUES(?,?,?,?,?)
            ON CONFLICT(username) DO UPDATE SET nickname=excluded.nickname, level=excluded.level,
            joined=CASE WHEN excluded.joined!='' THEN excluded.joined ELSE c_users.joined END""",
         (un, nickname[:60], joined or db.now(), int(level or 0), pid))
    return un


def upsert_content(pid: str, ext: str, kind: str, author: str, content: str, created_at: str, parent: str = "",
                   board: str = "", title: str = "") -> str:
    """内容有变化时把旧版本记入编辑历史（证据核对用），不覆盖历史。"""
    from . import platforms
    cid, au = platforms.ns(pid, ext), platforms.ns(pid, author)
    if not get_user(au):
        upsert_user(pid, author)
    old = get_content(cid)
    if old and old["content"] != content:
        db.x("INSERT INTO c_post_edits(post_id,content,edited_at) VALUES(?,?,?)", (cid, old["content"], db.now()))
        db.x("UPDATE c_posts SET content=?, title=?, board=? WHERE id=?", (content, title, board, cid))
    elif not old:
        db.x("""INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at,platform_id) VALUES(?,?,?,?,?,?,?,?,?)""",
             (cid, kind, platforms.ns(pid, parent) if parent else "", au, board[:60], title[:200], content, created_at, pid))
    return cid


def upsert_message(pid: str, ext: str, sender: str, receiver: str, content: str, created_at: str) -> str:
    from . import platforms
    mid = platforms.ns(pid, ext)
    for u in (sender, receiver):
        if not get_user(platforms.ns(pid, u)):
            upsert_user(pid, u)
    if not get_message(mid):
        db.x("INSERT INTO c_messages(id,sender,receiver,content,created_at,platform_id) VALUES(?,?,?,?,?,?)",
             (mid, platforms.ns(pid, sender), platforms.ns(pid, receiver), content, created_at, pid))
    return mid


def revoke_violations(case_id: int):
    db.x("UPDATE c_violations SET revoked=1 WHERE case_id=?", (case_id,))


def notify(username: str, content: str):
    """站内信（模拟）。其他平台的通知同时进入该平台的回推队列（V2.1 P3），由平台自己投递。"""
    from . import platforms
    pid = platforms.platform_of_ns(username)
    db.x("INSERT INTO c_notifications(user,content,created_at,platform_id) VALUES(?,?,?,?)", (username, content, db.now(), pid))
    if pid != platforms.DEFAULT:
        from . import outbox
        outbox.enqueue(pid, "user.notify", {"user": platforms.strip_ns(pid, username), "content": content})


def adjust_credibility(username: str, delta: int, valid: bool | None = None, case_id: int | None = None):
    u = get_user(username)
    if not u:
        return
    score = max(0, min(100, u["credibility"] + delta))
    db.x("UPDATE c_users SET credibility=?, reports_total=reports_total+?, reports_valid=reports_valid+? WHERE username=?",
         (score, 1 if valid is not None else 0, 1 if valid else 0, username))
    # V1.1：记事件，特征可以还原「举报当时」的信用和有效率，避免用到之后的定案结果（时间穿越）
    db.x("INSERT INTO c_reporter_events(user, delta, total_inc, valid_inc, case_id, created_at) VALUES(?,?,?,?,?,?)",
         (username, score - u["credibility"], 1 if valid is not None else 0, 1 if valid else 0, case_id, db.now()))


def reporter_asof(username: str, ref: str) -> dict | None:
    """举报人在时间点 ref 时的信用分、举报总数、有效数（当前值减去 ref 之后发生的变化）。"""
    u = get_user(username)
    if not u:
        return None
    later = db.one("""SELECT COALESCE(SUM(delta),0) d, COALESCE(SUM(total_inc),0) t, COALESCE(SUM(valid_inc),0) v
                      FROM c_reporter_events WHERE user=? AND created_at>?""", (username, ref))
    return {**u, "credibility": u["credibility"] - later["d"], "reports_total": u["reports_total"] - later["t"],
            "reports_valid": u["reports_valid"] - later["v"]}


init()
