"""SQLite 存储：用户、会话消息、工单、知识库纠错。"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from contextlib import contextmanager

from . import config

_lock = threading.RLock()
_transaction = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,            -- openid 或开发模式下的设备 ID
  nickname TEXT DEFAULT '',
  forum_uid TEXT DEFAULT '',      -- 用户自报的论坛账号/UID
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT,
  mode TEXT DEFAULT 'ai',         -- ai | human（已转人工）| closed
  unresolved INTEGER DEFAULT 0,   -- 连续未解决轮数
  handoff_reason TEXT DEFAULT '',
  summary TEXT DEFAULT '',        -- 转人工时给客服看的摘要
  last_intent TEXT DEFAULT '',
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER,
  role TEXT,                      -- user | assistant | staff | system
  content TEXT,
  meta TEXT DEFAULT '{}',         -- 意图分类、引用的知识条目等
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  no TEXT UNIQUE,                 -- 对外工单号
  user_id TEXT,
  session_id INTEGER,
  category TEXT,
  title TEXT,
  detail TEXT,
  target TEXT DEFAULT '',         -- 涉及的帖子链接/对方用户名/被处理的账号等
  priority TEXT DEFAULT 'normal', -- low | normal | high | urgent
  status TEXT DEFAULT 'open',     -- open | processing | resolved | rejected | closed
  resolution TEXT DEFAULT '',
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS ticket_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER,
  actor TEXT,                     -- user | ai | staff
  action TEXT,
  note TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS corrections (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  question TEXT,                  -- 用户原问题
  wrong_answer TEXT,              -- AI 当时的回答
  answer TEXT,                    -- 客服给的正确答案，会进入知识库优先检索
  message_id INTEGER,
  enabled INTEGER DEFAULT 1,
  created_at TEXT
);
"""


def _v21_columns():
    have = {r[1] for r in _db.execute("PRAGMA table_info(users)").fetchall()}
    if "platform_id" not in have:
        _db.execute("ALTER TABLE users ADD COLUMN platform_id TEXT DEFAULT 'default'")
        _db.commit()



def now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(config.DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def _upgrade_guard():
    """V2.1 P9：数据结构版本检查。升级前自动备份；拒绝用旧程序打开新数据。必须在任何建表 / 加列之前执行。"""
    import json as _json
    import shutil

    from .version import SCHEMA as CODE_SCHEMA, VERSION
    marker = config.DATA_DIR / "version.json"
    fresh = not config.DB_PATH.exists() or config.DB_PATH.stat().st_size == 0
    old = _json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else ({} if fresh else {"schema": 0, "version": "<2.1"})
    data_schema = int(old.get("schema", CODE_SCHEMA if fresh else 0))
    if data_schema > CODE_SCHEMA:
        raise RuntimeError(f"数据目录是更新版本（结构 {data_schema}，程序只支持到 {CODE_SCHEMA}）创建的，请安装新版本或从备份恢复，"
                           "不要用旧版本打开")
    if not fresh and data_schema < CODE_SCHEMA:
        bdir = config.DATA_DIR / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        dst = bdir / f"pre-upgrade-schema{data_schema}-to{CODE_SCHEMA}-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
        src = sqlite3.connect(config.DB_PATH)
        try:
            out = sqlite3.connect(dst)
            with out:
                src.backup(out)
            out.close()
        finally:
            src.close()
        for extra in ("secret.key", "config.local.json"):
            if (config.DATA_DIR / extra).exists():
                shutil.copy2(config.DATA_DIR / extra, bdir / f"{dst.stem}.{extra}")
    _pending_marker.update(old=old, write=fresh or data_schema < CODE_SCHEMA or old.get("version") != VERSION)


_pending_marker: dict = {}


def mark_schema_current():
    """全部模块导入（建表 / 加列）完成后调用：记录数据目录当前的结构版本。迁移中途失败则不记录，下次启动会重新备份和迁移。"""
    import json as _json

    from .version import SCHEMA as CODE_SCHEMA, VERSION
    if _pending_marker.pop("write", False):
        (config.DATA_DIR / "version.json").write_text(_json.dumps(
            {"schema": CODE_SCHEMA, "version": VERSION, "previous": _pending_marker.get("old") or None, "updated_at": now()},
            ensure_ascii=False), encoding="utf-8")


_upgrade_guard()
_db = _conn()
_db.executescript(SCHEMA)
_db.commit()
_v21_columns()


def q(sql: str, args: tuple = ()) -> list[dict]:
    with _lock:
        return [dict(r) for r in _db.execute(sql, args).fetchall()]


def one(sql: str, args: tuple = ()) -> dict | None:
    rows = q(sql, args)
    return rows[0] if rows else None


def xc(sql: str, args: tuple = ()) -> int:
    """执行并返回受影响行数（用于原子状态切换，防止重复执行）。"""
    with _lock:
        cur = _db.execute(sql, args)
        if not getattr(_transaction, "active", False):
            _db.commit()
        return cur.rowcount


@contextmanager
def transaction():
    """Atomic group of writes on the existing SQLite connection."""
    with _lock:
        if getattr(_transaction, "active", False):
            yield
            return
        _db.execute("BEGIN IMMEDIATE")
        _transaction.active = True
        try:
            yield
            _db.commit()
        except BaseException:
            _db.rollback()
            raise
        finally:
            _transaction.active = False


def add_columns(table: str, cols: dict[str, str]):
    """给旧数据库补新列。"""
    have = {r["name"] for r in q(f"PRAGMA table_info({table})")}
    for name, decl in cols.items():
        if name not in have:
            x(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def x(sql: str, args: tuple = ()) -> int:
    with _lock:
        cur = _db.execute(sql, args)
        if not getattr(_transaction, "active", False):
            _db.commit()
        return cur.lastrowid


# ---------- 用户与会话 ----------
def uid_platform(uid: str) -> str:
    """V2.1：业务平台用户的 uid 是 p:<平台>:<平台内用户编号>；其余（微信、开发模式）属于默认平台。"""
    return uid.split(":", 2)[1] if uid.startswith("p:") and uid.count(":") >= 2 else "default"


def ensure_user(uid: str) -> dict:
    u = one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        x("INSERT INTO users(id, created_at, platform_id) VALUES(?,?,?)", (uid, now(), uid_platform(uid)))
        u = one("SELECT * FROM users WHERE id=?", (uid,))
    return u


def current_session(uid: str) -> dict:
    s = one("SELECT * FROM sessions WHERE user_id=? AND mode!='closed' ORDER BY id DESC LIMIT 1", (uid,))
    if not s:
        sid = x("INSERT INTO sessions(user_id, created_at, updated_at) VALUES(?,?,?)", (uid, now(), now()))
        s = one("SELECT * FROM sessions WHERE id=?", (sid,))
    return s


def update_session(sid: int, **fields):
    fields["updated_at"] = now()
    keys = ", ".join(f"{k}=?" for k in fields)
    x(f"UPDATE sessions SET {keys} WHERE id=?", (*fields.values(), sid))


def add_message(sid: int, role: str, content: str, meta: dict | None = None) -> int:
    mid = x("INSERT INTO messages(session_id, role, content, meta, created_at) VALUES(?,?,?,?,?)",
            (sid, role, content, json.dumps(meta or {}, ensure_ascii=False), now()))
    update_session(sid)
    return mid


def messages(sid: int, after: int = 0, limit: int = 200) -> list[dict]:
    rows = q("SELECT * FROM messages WHERE session_id=? AND id>? ORDER BY id LIMIT ?", (sid, after, limit))
    for r in rows:
        r["meta"] = json.loads(r["meta"] or "{}")
    return rows


# ---------- 工单 ----------
def record_number(prefix: str, row_id: int, width: int = 4) -> str:
    return dt.datetime.now().strftime(f"{prefix}%y%m%d") + f"{row_id:0{width}d}"


def create_ticket(uid: str, sid: int, category: str, title: str, detail: str,
                  target: str = "", priority: str = "normal") -> dict:
    with transaction():
        tid = x("""INSERT INTO tickets(user_id,session_id,category,title,detail,target,priority,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (uid, sid, category, title, detail, target, priority, now(), now()))
        x("UPDATE tickets SET no=? WHERE id=?", (record_number("TS", tid), tid))
        log_ticket(tid, "ai", "创建工单", f"{category}｜{title}")
    return get_ticket(tid)


def get_ticket(tid: int) -> dict | None:
    return one("SELECT * FROM tickets WHERE id=?", (tid,))


def ticket_by_no(no: str) -> dict | None:
    return one("SELECT * FROM tickets WHERE no=?", (no,))


def log_ticket(tid: int, actor: str, action: str, note: str = ""):
    x("INSERT INTO ticket_logs(ticket_id,actor,action,note,created_at) VALUES(?,?,?,?,?)",
      (tid, actor, action, note, now()))


def ticket_logs(tid: int) -> list[dict]:
    return q("SELECT * FROM ticket_logs WHERE ticket_id=? ORDER BY id", (tid,))


def update_ticket(tid: int, actor: str, note: str = "", **fields):
    fields["updated_at"] = now()
    keys = ", ".join(f"{k}=?" for k in fields)
    x(f"UPDATE tickets SET {keys} WHERE id=?", (*fields.values(), tid))
    desc = "，".join(f"{k}→{v}" for k, v in fields.items() if k != "updated_at")
    log_ticket(tid, actor, "更新", (desc + ("；" + note if note else "")))
